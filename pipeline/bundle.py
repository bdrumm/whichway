"""The model bundle: what this Mac publishes for the site and the app to use.

    python -m pipeline.bundle build   --lake data/lake --out data/bundle [--gtfs-cache data/gtfs] [--days 45] [--carry-rows 1500000]
    python -m pipeline.bundle check   --bundle data/bundle
    python -m pipeline.bundle gate    --bundle data/bundle [--prev prev-bundle] [--min-routes 20]
    python -m pipeline.bundle publish --bundle data/bundle [--branch models] [--no-push]
    python -m pipeline.bundle install --bundle models-branch --site _site/data [--max-age-days 30]

``build`` fits the client prediction engine's tables (``client_model.json``: feed ETA calibration, hold survival,
lateness carry, Tier 1 ``segment_excess``) from the lake using multi-pick GTFS schedules (``GTFSCache``) and whole-day
source selection (never mixing collector & archive rows on the same day), takes the delay-alert model, the arrival
model's card (preferring ``data/models_lake/arrival.card.json`` when newer), and optional Tier 2 compact GBDT
(``client_gbdt.json`` / ``client_gbdt.json.gz``), and writes ``model_manifest.json`` with a version, provenance, and
SHA-256 digests. ``check`` refuses anything trip-derived across full JSON arrays; ``gate`` enforces privacy, route
coverage, weekday + weekend bands, bounded hold survival, and optional held-out MAE/coverage regression checks against
a previous bundle. ``publish`` and ``install`` both enforce ``gate()`` before committing or overwriting live tables.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import math
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from mta_delay_insights import lake as lk
from mta_delay_insights.lake import ACTION, ARCHIVE, CLOUD, COLLECTOR_SOURCES, MAC, Lake
from mta_delay_insights.models.track_graph import verify_fp16_binary
from mta_delay_insights.realtime import client_model as cm
from mta_delay_insights.sources.gtfs_static import NY_TZ

from . import lib
from .gtfs import GTFSCache

log = logging.getLogger("bundle")

MODEL_FILES = (
    "client_model.json",
    "delay_model.json",
    "arrival.card.json",
    "client_gbdt.json",
    "client_gbdt.json.gz",
    "track_graph.card.json",
    "track_graph.meta.json",
    "track_graph_fp16.bin",
)
TRACK_GRAPH_BIN = "track_graph_fp16.bin"
MANIFEST = "model_manifest.json"
# a key or a text that marks something trip-derived; none may be in a published file
PRIVATE_KEYS = {"legs", "legs_collector", "rider", "rider_notes", "install_id", "installid", "trips", "observations", "traces"}
PRIVATE_TEXT = ("rider", "installId", "install_id")

WEEKDAY_BANDS = frozenset({"night", "am_peak", "midday", "pm_peak", "evening"})
WEEKEND_BANDS = frozenset({"weekend_day", "weekend_night"})
AGE_WARN_DAYS = 7.0
AGE_CRITICAL_DAYS = 21.0
AGE_MAX_DAYS = 30.0


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def strip_private(obj):
    """The same JSON without the keys that carry the rider's own data."""
    if isinstance(obj, dict):
        return {k: strip_private(v) for k, v in obj.items() if str(k).lower() not in PRIVATE_KEYS}
    if isinstance(obj, list):
        return [strip_private(v) for v in obj]
    return obj


def _load_json_file(p: Path):
    if p.name.endswith(".json.gz"):
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(p.read_text(encoding="utf-8"))


def private_findings(bundle: Path) -> list[str]:
    """Where a bundle still carries trip-derived content (empty when it is fit to publish).

    Scans every ``*.json`` and ``*.json.gz`` file recursively, walking full arrays (never truncated).
    """
    out: list[str] = []
    bundle = Path(bundle)
    json_files = sorted(
        p for p in bundle.iterdir()
        if p.is_file() and not p.name.startswith(".") and (p.suffix == ".json" or p.name.endswith(".json.gz"))
    )
    for p in json_files:
        try:
            obj = _load_json_file(p)
        except Exception as exc:
            out.append(f"{p.name}: unreadable ({exc})")
            continue

        def walk(o, path):
            if isinstance(o, dict):
                for k, v in o.items():
                    if str(k).lower() in PRIVATE_KEYS:
                        out.append(f"{p.name}: key {path}/{k}")
                    walk(v, f"{path}/{k}")
            elif isinstance(o, list):
                for i, v in enumerate(o):
                    walk(v, f"{path}[{i}]")
            elif isinstance(o, str) and any(t in o for t in PRIVATE_TEXT):
                out.append(f"{p.name}: text at {path}")

        walk(obj, "")
    for p in sorted(bundle.iterdir()):
        if p.name.startswith("."):      # git's own files: the Action checks the models branch out as a worktree, which leaves a .git file
            continue
        if not p.is_file():
            continue
        if p.suffix in (".json", ".md") or p.name.endswith(".json.gz"):
            continue
        if p.name == TRACK_GRAPH_BIN:
            meta_p = bundle / "track_graph.meta.json"
            ok_bin, reason = verify_fp16_binary(p, meta_p if meta_p.exists() else None)
            if not ok_bin:
                out.append(f"{p.name}: invalid track_graph_fp16 binary ({reason})")
            continue
        out.append(f"{p.name}: not a JSON table")
    return out


def bundle_age_status(age_days: float, warn_days: float = AGE_WARN_DAYS, critical_days: float = AGE_CRITICAL_DAYS,
                      max_age_days: float = AGE_MAX_DAYS) -> tuple[str, str | None]:
    """Classify bundle age: ``ok`` (<=7d), ``warn`` (>7d), ``critical`` (>21d), or ``stale`` (>max_age_days)."""
    if age_days > max_age_days:
        return "stale", f"model bundle is {age_days:.1f} days old (expired; limit {max_age_days:.0f}d)"
    if age_days > critical_days:
        return "critical", f"model bundle is {age_days:.1f} days old (critical >{critical_days:.0f}d; expires at {max_age_days:.0f}d)"
    if age_days > warn_days:
        return "warn", f"model bundle is {age_days:.1f} days old (warn >{warn_days:.0f}d)"
    return "ok", None


def default_arrival_card(explicit: Path | str | None = None) -> Path:
    """Prefer ``data/models_lake/arrival.card.json`` when present and newer than ``data/arrival.card.json``."""
    if explicit is not None:
        return Path(explicit)
    lake_p = Path("data/models_lake/arrival.card.json")
    root_p = Path("data/arrival.card.json")
    if lake_p.exists() and (not root_p.exists() or lake_p.stat().st_mtime >= root_p.stat().st_mtime):
        return lake_p
    return root_p


def default_delay_model(explicit: Path | str | None = None) -> Path:
    """Prefer ``data/models_lake/delay_model.json`` when present and newer than ``data/delay_model.json``."""
    if explicit is not None:
        return Path(explicit)
    lake_p = Path("data/models_lake/delay_model.json")
    root_p = Path("data/delay_model.json")
    if lake_p.exists() and (not root_p.exists() or lake_p.stat().st_mtime >= root_p.stat().st_mtime):
        return lake_p
    return root_p


def default_client_gbdt(explicit: Path | str | None = None, search_dir: Path | None = None) -> Path | None:
    """Locate optional Tier 2 compact GBDT (``client_gbdt.json.gz`` or ``client_gbdt.json``)."""
    if explicit is not None:
        return Path(explicit)
    base = Path(search_dir) if search_dir is not None else Path("data/models_lake")
    cands = [p for p in (base / "client_gbdt.json.gz", base / "client_gbdt.json") if p.exists()]
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


def default_track_graph_dir(explicit: Path | str | None = None, search_dir: Path | None = None) -> Path | None:
    """Locate optional TrackGraphNet export directory containing ``track_graph.card.json`` / ``track_graph_fp16.bin``."""
    if explicit is not None:
        p = Path(explicit)
        return p.parent if p.is_file() else p
    base = Path(search_dir) if search_dir is not None else Path("data/models_lake")
    for cand in (base / "track_graph", base):
        if cand.exists() and cand.is_dir():
            if any((cand / fn).exists() for fn in ("track_graph.card.json", "track_graph.meta.json", TRACK_GRAPH_BIN)):
                return cand
    return None


def _sample_trips(df: pd.DataFrame, cap: int, seed: int = 1) -> pd.DataFrame:
    """At most ``cap`` rows, whole trips kept together (the carry tables need consecutive stops of a trip)."""
    if len(df) <= cap:
        return df
    share = cap / len(df)
    h = pd.util.hash_pandas_object(df["trip_key"], index=False).values % 10_000
    return df[h < int(share * 10_000)]


def _load_day_level_arrivals(lake: Lake, start: date, last: date) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Load arrivals over ``[start, last]`` using whole-day source selection (``seed_merge.py`` convention).

    Never mixes archive and collector rows on the same local day (they key overnight trips differently and differ by
    ~40 s). Returns ``(carry_arrivals, eta_arrivals, stats)``:
    - ``carry_arrivals`` (for lateness carry & segment excess): whole-day ``ARCHIVE`` when full, else whole-day
      collectors ``(MAC, CLOUD, ACTION)``, else partial ``ARCHIVE``;
    - ``eta_arrivals`` (for feed ETA calibration): whole-day collectors ``(MAC, CLOUD, ACTION)`` whenever present on
      that day so timestamps match collector ``eta_samples``, else whole-day ``ARCHIVE``.
    """
    carry_frames: list[pd.DataFrame] = []
    eta_frames: list[pd.DataFrame] = []
    n_archive_days = 0
    n_collector_days = 0
    n_coll_rows = 0
    n_arch_rows = 0
    sources_used: dict[str, int] = {}

    for d in lake.days("arrivals"):
        if d < start or d > last:
            continue
        coll_parts: list[pd.DataFrame] = []
        for s in COLLECTOR_SOURCES:
            f = lake.read("arrivals", d, s)
            if f is not None and len(f):
                coll_parts.append(f)
                sources_used[s] = sources_used.get(s, 0) + int(len(f))
        coll_d = (pd.concat(coll_parts, ignore_index=True).drop_duplicates(["trip_key", "stop_id"], keep="first")
                  if coll_parts else None)
        arch_d = lake.read("arrivals", d, ARCHIVE)
        if arch_d is not None and len(arch_d):
            arch_d = arch_d.drop_duplicates(["trip_key", "stop_id"], keep="first")
        arch_full = arch_d is not None and len(arch_d) > lk.ARCHIVE_FULL_DAY

        # Carry & segment fitting: one convention per whole day (full archive wins, else collector, else partial archive)
        if arch_full:
            carry_frames.append(arch_d)
            n_archive_days += 1
            n_arch_rows += int(len(arch_d))
            sources_used[ARCHIVE] = sources_used.get(ARCHIVE, 0) + int(len(arch_d))
        elif coll_d is not None and len(coll_d):
            carry_frames.append(coll_d)
            n_collector_days += 1
            n_coll_rows += int(len(coll_d))
        elif arch_d is not None and len(arch_d):
            carry_frames.append(arch_d)
            n_archive_days += 1
            n_arch_rows += int(len(arch_d))
            sources_used[ARCHIVE] = sources_used.get(ARCHIVE, 0) + int(len(arch_d))

        # ETA calibration: collector convention per whole day whenever present, else archive
        if coll_d is not None and len(coll_d):
            eta_frames.append(coll_d)
        elif arch_d is not None and len(arch_d):
            eta_frames.append(arch_d)

    empty = pd.DataFrame(columns=lk.ARRIVAL_COLUMNS)
    carry_df = pd.concat(carry_frames, ignore_index=True) if carry_frames else empty
    eta_df = pd.concat(eta_frames, ignore_index=True) if eta_frames else empty
    stats = {
        "n_days": n_archive_days + n_collector_days,
        "archive_days": n_archive_days,
        "collector_days": n_collector_days,
        "collector_rows": n_coll_rows,
        "archive_rows": n_arch_rows,
        "sources": sources_used,
    }
    return carry_df, eta_df, stats


def build(lake: Lake, static, out: Path, days: int = 45, carry_rows: int = 1_500_000, now: datetime | None = None,
          delay_model: Path | str | None = None, arrival_card: Path | str | None = None,
          client_gbdt: Path | str | None = None, track_graph_dir: Path | str | None = None) -> dict:
    now = now or datetime.now(NY_TZ)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    for p in out.glob("*"):
        if p.is_file():
            p.unlink()
    lake_days = lake.days("arrivals")
    if not lake_days:
        raise SystemExit(f"the lake at {lake.root} has no arrivals: run `make lake` first")
    last = lake_days[-1]
    start = last - timedelta(days=days - 1)
    t0 = time.time()
    arrivals, eta_arrivals, arr_stats = _load_day_level_arrivals(lake, start, last)
    eta = lake.eta_samples(start, last)
    holds = lake.holds(start, last)
    log.info("bundle span %s..%s: %d arrivals (%d collector days, %d archive days), %d eta samples, %d holds, loaded in %.0fs",
             start, last, len(arrivals), arr_stats["collector_days"], arr_stats["archive_days"], len(eta), len(holds), time.time() - t0)
    t0 = time.time()
    carry_arr = _sample_trips(arrivals, carry_rows)
    matched = cm._match_for_model(carry_arr, static, max_rows=carry_rows)
    lateness_carry = cm.fit_lateness_carry(carry_arr, static, max_rows=carry_rows, _matched=matched)
    segment_excess = cm.fit_segment_profiles(carry_arr, static, max_rows=carry_rows, _matched=matched)
    hold_hazard = cm.fit_hold_hazard(holds, static, stations=lake.root)
    client = {
        "version": cm.VERSION,
        "generated_at": now.isoformat(),
        "eta_calibration": cm.fit_eta_calibration(eta, eta_arrivals),
        "hold_survival": cm.fit_hold_survival(holds, static),
        "lateness_carry": lateness_carry,
        "segment_excess": segment_excess,
        "blend_rho": cm.DEFAULT_BLEND_RHO,
        "constants": {
            "min_headway_sec": cm.MIN_HEADWAY_SEC,
            "min_stop_gap_sec": cm.MIN_STOP_GAP_SEC,
            "hold_sec": cm.HOLD_SEC,
            "max_k": cm.MAX_K,
            "blend_rho": cm.DEFAULT_BLEND_RHO,
        },
        "fitted_on": {
            "first_day": start.isoformat(),
            "last_day": last.isoformat(),
            "arrivals": int(len(arrivals)),
            "carry_arrivals": int(len(carry_arr)),
            "eta_samples": int(len(eta)),
            "holds": int(len(holds)),
            "archive_days": arr_stats["archive_days"],
            "collector_days": arr_stats["collector_days"],
            "multi_pick_gtfs": bool(callable(static)),
            "source": "lake",
        },
    }
    if hold_hazard is not None:
        client["hold_hazard"] = hold_hazard
    (out / "client_model.json").write_text(json.dumps(client, default=str))
    log.info("client model fitted in %.0fs: eta n=%d routes=%d, holds=%d, carry n=%d routes=%d, seg_excess n=%d routes=%d",
             time.time() - t0, client["eta_calibration"]["n"], len(client["eta_calibration"]["by_route"]),
             client["hold_survival"]["n_holds"], client["lateness_carry"]["n"], len(client["lateness_carry"]["by_route"]),
             segment_excess["n"], len(segment_excess["by_route"]))
    summary: dict = {
        "client_model": {
            "generated_at": client["generated_at"],
            "eta_samples": client["eta_calibration"]["n"],
            "routes_calibrated": len(client["eta_calibration"]["by_route"]),
            "holds": client["hold_survival"]["n_holds"],
            "has_hold_hazard": hold_hazard is not None,
            "carry_pairs": client["lateness_carry"]["n"],
            "routes_carry": len(client["lateness_carry"]["by_route"]),
            "segment_excess_obs": segment_excess["n"],
            "segment_excess_routes": len(segment_excess["by_route"]),
            "fitted_on": client["fitted_on"],
        }
    }
    dm_path = default_delay_model(delay_model)
    if dm_path.exists():
        dm = json.loads(dm_path.read_text())
        (out / "delay_model.json").write_text(json.dumps(strip_private(dm), default=str))
        summary["delay_model"] = {k: dm.get(k) for k in ("generated", "generated_at", "n_alerts", "n_events", "version") if k in dm}
        summary["delay_model"]["source_path"] = dm_path.name
        hm = dm.get("hazard_model")
        if isinstance(hm, dict) and hm.get("type") == "discrete_logistic_hazard":
            hm_summary = {
                "type": hm.get("type"),
                "n_train": hm.get("n_train"),
                "n_events": hm.get("n_events"),
                "n_bins": hm.get("n_bins"),
                "bin_sec": hm.get("bin_sec"),
                "n_covariates": len(hm.get("covariates") or []),
                "bytes": len(json.dumps(hm).encode("utf-8")),
            }
            ho_hm = (dm.get("holdout") or {}).get("hazard_model")
            if isinstance(ho_hm, dict):
                hm_summary["holdout_c_index"] = ho_hm.get("c_index")
                h30 = (ho_hm.get("by_horizon") or {}).get("30") or {}
                hm_summary["holdout_brier_30m"] = h30.get("brier")
                hm_summary["holdout_ece_30m"] = h30.get("ece")
            summary["delay_model"]["hazard_model"] = hm_summary
            summary["hazard_model"] = hm_summary
    card_path = default_arrival_card(arrival_card)
    if card_path.exists():
        card = strip_private(json.loads(card_path.read_text()))
        (out / "arrival.card.json").write_text(json.dumps(card, default=str))
        ev = card.get("evaluation") or {}
        summary["arrival_model"] = {
            "status": card.get("status"),
            "trained_at": card.get("trained_at"),
            "n_train": card.get("n_train"),
            "mae_model": ev.get("mae_model"),
            "mae_schedule": ev.get("mae_schedule"),
            "coverage_p10_p90": ev.get("coverage_p10_p90"),
        }
    # Optional Tier 2 compact GBDT: look beside explicit arrival_card in isolated calls, else data/models_lake
    gbdt_search_dir = Path(arrival_card).parent if arrival_card is not None else None
    gbdt_path = default_client_gbdt(client_gbdt, search_dir=gbdt_search_dir)
    if gbdt_path is not None and gbdt_path.exists():
        gbdt_obj = strip_private(_load_json_file(gbdt_path))
        raw_bytes = json.dumps(gbdt_obj, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_bytes, compresslevel=9)
        (out / "client_gbdt.json").write_bytes(raw_bytes)
        (out / "client_gbdt.json.gz").write_bytes(gz_bytes)
        summary["client_gbdt"] = {
            "version": gbdt_obj.get("version"),
            "format": gbdt_obj.get("format"),
            "n_trees": len(gbdt_obj.get("trees") or []),
            "n_features": len(gbdt_obj.get("features") or []),
            "bytes": len(raw_bytes),
            "gzip_bytes": len(gz_bytes),
        }
    # Optional TrackGraphNet artifacts (track_graph.card.json, track_graph.meta.json, verified track_graph_fp16.bin)
    tg_dir = default_track_graph_dir(track_graph_dir, search_dir=gbdt_search_dir)
    if tg_dir is not None and tg_dir.exists():
        tg_summary: dict = {}
        tg_card_src = tg_dir / "track_graph.card.json"
        if tg_card_src.exists():
            tg_card = strip_private(json.loads(tg_card_src.read_text(encoding="utf-8")))
            (out / "track_graph.card.json").write_text(json.dumps(tg_card, default=str), encoding="utf-8")
            tg_ev = tg_card.get("evaluation") or {}
            tg_summary.update({
                "status": tg_card.get("status"),
                "trained_at": tg_card.get("trained_at"),
                "n_train": tg_card.get("n_train"),
                "n_params": tg_card.get("n_params"),
                "mae_model": tg_ev.get("mae_model"),
                "mae_schedule": tg_ev.get("mae_schedule"),
                "coverage_p10_p90": tg_ev.get("coverage_p10_p90"),
                "crossing_rate": tg_ev.get("crossing_rate"),
            })
        tg_meta_src = tg_dir / "track_graph.meta.json"
        if tg_meta_src.exists():
            tg_meta = strip_private(json.loads(tg_meta_src.read_text(encoding="utf-8")))
            (out / "track_graph.meta.json").write_text(json.dumps(tg_meta, default=str), encoding="utf-8")
            tg_summary["has_meta"] = True
            tg_summary.setdefault("n_params", tg_meta.get("n_params"))
        tg_bin_src = tg_dir / TRACK_GRAPH_BIN
        if tg_bin_src.exists():
            ok_bin, reason = verify_fp16_binary(tg_bin_src, tg_meta_src if tg_meta_src.exists() else None)
            if not ok_bin:
                raise SystemExit(f"refusing invalid {TRACK_GRAPH_BIN} ({reason})")
            shutil.copyfile(tg_bin_src, out / TRACK_GRAPH_BIN)
            tg_summary["has_fp16"] = True
            tg_summary["fp16_bytes"] = (out / TRACK_GRAPH_BIN).stat().st_size
        if tg_summary:
            summary["track_graph"] = tg_summary
    cov = lake.coverage()
    manifest = {
        "version": now.strftime("%Y%m%dT%H%M%SZ") if now.tzinfo is None else now.astimezone(NY_TZ).strftime("%Y%m%d-%H%M"),
        "built_at": now.isoformat(),
        "built_ts": now.timestamp(),
        "lake": {"span": cov.get("span"), "archive_days": cov.get("archive_days")},
        "models": summary,
        "files": {},
    }
    for p in sorted(out.iterdir()):
        if not p.is_file() or p.name == MANIFEST:
            continue
        if p.suffix == ".json" or p.name.endswith(".json.gz") or p.name == TRACK_GRAPH_BIN:
            manifest["files"][p.name] = {"sha256": sha256(p), "bytes": p.stat().st_size}
    (out / MANIFEST).write_text(json.dumps(manifest, indent=1, default=str))
    bad = private_findings(out)
    if bad:
        for b in bad:
            log.error("private content: %s", b)
        raise SystemExit("the bundle carries trip-derived content; not written for publishing")
    (out / "README.md").write_text(
        "# models\n\nThe model bundle built on the Mac by `make bundle` (`pipeline/bundle.py`): the client prediction engine's\n"
        "tables fitted from the lake, the delay-alert model, the arrival model's card, and optional compact GBDT.\n"
        "The hourly site build installs it when it passes release gates and is fresh; the app reads the same files from the published site.\n"
    )
    return manifest


def verify(bundle: Path) -> dict:
    bundle = Path(bundle)
    m = json.loads((bundle / MANIFEST).read_text())
    for name, meta in m.get("files", {}).items():
        p = bundle / name
        if not p.exists():
            raise SystemExit(f"{name} listed in the manifest is missing")
        if sha256(p) != meta["sha256"]:
            raise SystemExit(f"{name} does not match its digest")
    return m


def _finite(v) -> bool:
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    except Exception:
        return False


def gate(bundle_dir: Path | str, prev_bundle_dir: Path | str | None = None, *,
         min_routes: int = 20, max_mae_regression: float = 0.05,
         min_coverage: float = 0.70, max_coverage: float = 0.92,
         require_weekend_bands: bool = True) -> tuple[bool, list[str]]:
    """Release gate for a model bundle. Returns ``(ok, failures)``.

    Enforces:
    1. Manifest presence and SHA-256 integrity of every listed file.
    2. Privacy clean (full-array recursive scan via :func:`private_findings`).
    3. ``client_model.json`` health: ``routes_carry >= min_routes``, weekday + weekend time bands present,
       and ``hold_survival`` bounded with ``0 <= p50 <= p90 < 3600`` and ``0 <= clears_2min <= 1``.
    4. Optional ``arrival.card.json`` sanity + regression guard against ``prev_bundle_dir`` (MAE regression
       <= ``max_mae_regression``, coverage within ``[min_coverage, max_coverage]`` and not drifting sharply).
    """
    bundle = Path(bundle_dir)
    failures: list[str] = []
    if not (bundle / MANIFEST).exists():
        return False, ["missing model_manifest.json"]
    try:
        manifest = verify(bundle)
    except BaseException as exc:
        return False, [f"manifest verify failed: {exc}"]

    # 1. Privacy (full array scan)
    bad = private_findings(bundle)
    if bad:
        failures.extend(f"privacy: {b}" for b in bad)

    # 2. client_model.json structural & statistical checks
    cm_path = bundle / "client_model.json"
    if not cm_path.exists():
        failures.append("missing client_model.json")
        client = None
    else:
        try:
            client = json.loads(cm_path.read_text())
        except Exception as exc:
            failures.append(f"client_model.json unreadable: {exc}")
            client = None

    if isinstance(client, dict):
        lc = client.get("lateness_carry") or {}
        by_route = lc.get("by_route") or {}
        routes_carry = len(by_route)
        if routes_carry < min_routes:
            failures.append(f"routes_carry={routes_carry} < min_routes={min_routes}")

        # Weekday + weekend bands present (across by_band and by_route_band)
        bands_present = set((lc.get("by_band") or {}).keys())
        for rb in (lc.get("by_route_band") or {}).values():
            if isinstance(rb, dict):
                bands_present.update(rb.keys())
        if not (bands_present & WEEKDAY_BANDS):
            failures.append("lateness_carry missing weekday time bands")
        if require_weekend_bands and not (bands_present & WEEKEND_BANDS):
            failures.append("lateness_carry missing weekend time bands")

        # hold_survival p90 < 3600 and bounded
        hs = client.get("hold_survival") or {}
        elapsed = hs.get("elapsed") or []
        expected = hs.get("expected") or []
        p50 = hs.get("p50") or []
        p90 = hs.get("p90") or []
        clears = hs.get("clears_2min") or []
        if not elapsed or not (len(elapsed) == len(expected) == len(p50) == len(p90) == len(clears)):
            failures.append("hold_survival arrays missing or mismatched length")
        else:
            for i in range(len(elapsed)):
                if not all(_finite(x) for x in (elapsed[i], expected[i], p50[i], p90[i], clears[i])):
                    failures.append(f"hold_survival non-finite value at grid index {i}")
                    break
                if not (0.0 <= float(expected[i]) <= 3600.0):
                    failures.append(f"hold_survival expected[{i}]={expected[i]} out of [0, 3600]")
                    break
                if not (0.0 <= float(p50[i]) <= float(p90[i]) < 3600.0):
                    failures.append(f"hold_survival p50/p90 at [{i}] ({p50[i]}/{p90[i]}) violates 0 <= p50 <= p90 < 3600")
                    break
                if not (0.0 <= float(clears[i]) <= 1.0):
                    failures.append(f"hold_survival clears_2min[{i}]={clears[i]} out of [0, 1]")
                    break

    # 3. Optional compact GBDT structural check
    for gname in ("client_gbdt.json", "client_gbdt.json.gz"):
        if gname in (manifest.get("files") or {}):
            try:
                gobj = _load_json_file(bundle / gname)
                if not gobj.get("trees") or not gobj.get("features") or len(gobj.get("base_score") or []) != 3:
                    failures.append(f"{gname} invalid compact GBDT structure")
            except Exception as exc:
                failures.append(f"{gname} unreadable: {exc}")

    # 3b. Optional TrackGraphNet FP16 binary + card sanity checks (backward-compatible when absent)
    if TRACK_GRAPH_BIN in (manifest.get("files") or {}):
        meta_p = bundle / "track_graph.meta.json"
        ok_bin, reason = verify_fp16_binary(bundle / TRACK_GRAPH_BIN, meta_p if meta_p.exists() else None)
        if not ok_bin:
            failures.append(f"{TRACK_GRAPH_BIN} invalid ({reason})")
    tg_card_path = bundle / "track_graph.card.json"
    if tg_card_path.exists():
        try:
            tg_card = json.loads(tg_card_path.read_text(encoding="utf-8"))
            if isinstance(tg_card, dict) and tg_card.get("status") == "ok":
                tg_ev = tg_card.get("evaluation") or {}
                tmae = tg_ev.get("mae_model")
                tcov = tg_ev.get("coverage_p10_p90")
                tcross = tg_ev.get("crossing_rate")
                if tmae is not None and (not _finite(tmae) or float(tmae) <= 0.0):
                    failures.append(f"track_graph invalid mae_model={tmae}")
                if tcov is not None and (not _finite(tcov) or not (min_coverage <= float(tcov) <= max_coverage)):
                    failures.append(f"track_graph coverage_p10_p90={tcov} outside [{min_coverage}, {max_coverage}]")
                if tcross is not None and (not _finite(tcross) or float(tcross) > 0.0):
                    failures.append(f"track_graph crossing_rate={tcross} > 0")
        except Exception as exc:
            failures.append(f"track_graph.card.json unreadable: {exc}")

    # 4. Optional arrival.card.json sanity & held-out regression gate vs previous bundle
    card_path = bundle / "arrival.card.json"
    card = None
    if card_path.exists():
        try:
            card = json.loads(card_path.read_text())
        except Exception as exc:
            failures.append(f"arrival.card.json unreadable: {exc}")
    if isinstance(card, dict) and card.get("status") == "ok":
        ev = card.get("evaluation") or {}
        mae = ev.get("mae_model")
        cov = ev.get("coverage_p10_p90")
        if mae is not None and (not _finite(mae) or float(mae) <= 0.0):
            failures.append(f"arrival_model invalid mae_model={mae}")
        if cov is not None and (not _finite(cov) or not (min_coverage <= float(cov) <= max_coverage)):
            failures.append(f"arrival_model coverage_p10_p90={cov} outside [{min_coverage}, {max_coverage}]")

    if prev_bundle_dir is not None:
        prev = Path(prev_bundle_dir)
        prev_cm_path = prev / "client_model.json"
        if isinstance(client, dict) and prev_cm_path.exists():
            try:
                prev_cm = json.loads(prev_cm_path.read_text())
                prev_routes = len(((prev_cm.get("lateness_carry") or {}).get("by_route")) or {})
                cur_routes = len(((client.get("lateness_carry") or {}).get("by_route")) or {})
                if prev_routes >= min_routes and cur_routes < int(math.ceil(prev_routes * 0.5)):
                    failures.append(f"routes_carry regressed sharply: {cur_routes} vs previous {prev_routes}")
            except Exception:
                pass
        prev_card_path = prev / "arrival.card.json"
        if isinstance(card, dict) and card.get("status") == "ok" and prev_card_path.exists():
            try:
                prev_card = json.loads(prev_card_path.read_text())
                if prev_card.get("status") == "ok":
                    ev = card.get("evaluation") or {}
                    pev = prev_card.get("evaluation") or {}
                    mae, pmae = ev.get("mae_model"), pev.get("mae_model")
                    if _finite(mae) and _finite(pmae) and float(pmae) > 0:
                        if float(mae) > float(pmae) * (1.0 + max_mae_regression):
                            failures.append(
                                f"arrival_model mae_model regressed: {float(mae):.2f}s vs prev {float(pmae):.2f}s "
                                f"(limit +{max_mae_regression:.0%})"
                            )
                    cov, pcov = ev.get("coverage_p10_p90"), pev.get("coverage_p10_p90")
                    if _finite(cov) and _finite(pcov):
                        drift = abs(float(cov) - 0.80) - abs(float(pcov) - 0.80)
                        if drift > 0.05 and abs(float(cov) - 0.80) > 0.05:
                            failures.append(
                                f"arrival_model coverage regressed: {float(cov):.3f} vs prev {float(pcov):.3f}"
                            )
            except Exception:
                pass

    return (len(failures) == 0), failures


def install(bundle: Path, site_data: Path, max_age_days: float = AGE_MAX_DAYS, now: float | None = None, *,
            prev_bundle: Path | None = None, min_routes: int = 20, require_weekend_bands: bool = True,
            max_mae_regression: float = 0.05) -> dict:
    """Copy a fresh, verified, gate-passing bundle over the site build's tables."""
    now = now or time.time()
    bundle, site_data = Path(bundle), Path(site_data)
    if not (bundle / MANIFEST).exists():
        return {"installed": False, "reason": "no manifest", "age_status": "missing"}
    m = verify(bundle)
    age_days = (now - float(m.get("built_ts", 0))) / 86400.0
    age_status, age_warning = bundle_age_status(age_days, max_age_days=max_age_days)
    bad = private_findings(bundle)
    if bad:
        return {"installed": False, "reason": "private content", "findings": bad, "age_status": "rejected", "version": m.get("version")}
    ok, failures = gate(
        bundle, prev_bundle_dir=prev_bundle, min_routes=min_routes,
        require_weekend_bands=require_weekend_bands, max_mae_regression=max_mae_regression,
    )
    if not ok:
        log.warning("bundle %s failed release gate (%s): existing tables stay", m.get("version"), "; ".join(failures))
        return {
            "installed": False, "reason": "gate_failed", "failures": failures,
            "age_days": round(age_days, 1), "age_status": "rejected", "version": m.get("version"),
        }
    if age_days > max_age_days:
        log.warning("bundle %s is %.1f days old (limit %.0f): the build's own tables stay", m.get("version"), age_days, max_age_days)
        return {
            "installed": False, "reason": "stale", "age_days": round(age_days, 1),
            "age_status": age_status, "warning": age_warning, "version": m.get("version"),
        }
    if age_warning:
        log.warning("bundle %s: %s", m.get("version"), age_warning)
    site_data.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in m["files"]:
        src = bundle / name
        if name in ("arrival.card.json", "track_graph.card.json", "track_graph.meta.json", TRACK_GRAPH_BIN):
            dst = site_data / "models" / name
        else:
            dst = site_data / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        copied.append(dst.as_posix())
    shutil.copyfile(bundle / MANIFEST, site_data / MANIFEST)
    result = {
        "installed": True,
        "version": m.get("version"),
        "built_at": m.get("built_at"),
        "age_days": round(age_days, 1),
        "age_status": age_status,
        "warn_days": AGE_WARN_DAYS,
        "critical_days": AGE_CRITICAL_DAYS,
        "max_age_days": max_age_days,
        "warning": age_warning,
        "files": copied,
    }
    # Backward compatibility: if run post-build after status.json was written, record bundle freshness there too
    status_path = site_data / "status.json"
    if status_path.exists():
        try:
            st = json.loads(status_path.read_text())
            st["bundle"] = {k: result[k] for k in ("installed", "version", "built_at", "age_days", "age_status", "warn_days", "critical_days", "max_age_days", "warning")}
            status_path.write_text(json.dumps(st, default=str))
        except Exception as exc:
            log.warning("status.json bundle metadata update failed: %s", exc)
    log.info("installed bundle %s (%.1f days old, status=%s): %s", m.get("version"), age_days, age_status, ", ".join(m["files"]))
    return result


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True)


def publish(bundle: Path, repo: Path = lib.ROOT, remote: str = "origin", branch: str = "models", worktree: str = "models-branch",
            push: bool = True, *, prev_bundle: Path | None = None, min_routes: int = 20,
            require_weekend_bands: bool = True, max_mae_regression: float = 0.05) -> dict:
    """Commit a gate-passing bundle to the models branch in its own worktree and push it."""
    bundle = Path(bundle)
    m = verify(bundle)
    bad = private_findings(bundle)
    if bad:
        raise SystemExit("private content in the bundle: " + "; ".join(bad))
    ok, failures = gate(
        bundle, prev_bundle_dir=prev_bundle, min_routes=min_routes,
        require_weekend_bands=require_weekend_bands, max_mae_regression=max_mae_regression,
    )
    if not ok:
        raise SystemExit("bundle failed release gate: " + "; ".join(failures))
    ident = _git(repo, "config", "user.email", check=False).stdout.strip()
    if not ident:       # git would sign a public commit as <user>@<this machine's hostname>; the first publish did (2026-10-31)
        raise SystemExit("no git identity: set `git config --global user.email` (and user.name) before publishing to a public branch")
    repo = Path(repo).resolve()
    wt = repo / worktree
    remote_has = _git(repo, "ls-remote", "--exit-code", "--heads", remote, branch, check=False).returncode == 0
    if not (wt / ".git").exists():
        if remote_has:
            _git(repo, "fetch", "-q", remote, branch)
            _git(repo, "worktree", "add", str(wt), f"{remote}/{branch}")
            _git(wt, "checkout", "-q", "-B", branch)
        else:
            r = _git(repo, "worktree", "add", "--orphan", "-b", branch, str(wt), check=False)
            if r.returncode != 0:       # older git: detach, then orphan
                _git(repo, "worktree", "add", "--detach", str(wt))
                _git(wt, "checkout", "-q", "--orphan", branch)
                _git(wt, "rm", "-rfq", "--cached", ".", check=False)
    elif remote_has:
        _git(repo, "fetch", "-q", remote, branch)
        _git(wt, "checkout", "-q", "-B", branch, f"{remote}/{branch}")
    for p in wt.iterdir():
        if p.name == ".git":
            continue
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    for p in bundle.iterdir():
        if p.is_file():
            shutil.copyfile(p, wt / p.name)
    _git(wt, "add", "-A")
    if _git(wt, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return {"committed": False, "reason": "unchanged", "version": m.get("version")}
    span = (m.get("lake") or {}).get("span") or {}
    _git(wt, "commit", "-q", "-m", f"models: {m.get('version')} (lake {span.get('first')}..{span.get('last')})")
    sha = _git(wt, "rev-parse", "--short", "HEAD").stdout.strip()
    out = {"committed": True, "version": m.get("version"), "commit": sha, "pushed": False}
    if push:
        _git(wt, "push", "-q", remote, f"HEAD:{branch}")
        out["pushed"] = True
    return out


def doctor_report(root: Path | str = ".") -> str:
    """Quick operational health summary: lake span/gaps, bundle age, SQLite size/indexes, GTFS picks, model card MAE.

    Strictly reads public operational metadata only (never touches ``data/trips/``).
    """
    import sqlite3
    from . import gtfs as gt

    root = Path(root)
    lines = ["=== WhichWay Doctor ==="]
    lake_dir = root / "data" / "lake"
    if lake_dir.exists():
        try:
            cov = Lake(lake_dir).coverage()
            sp = cov.get("span") or {}
            gaps = cov.get("arrival_gaps") or []
            gap_txt = f" ({', '.join(gaps[:5])}{'…' if len(gaps) > 5 else ''})" if gaps else ""
            lines.append(f"Lake:   {sp.get('first', '-')} .. {sp.get('last', '-')} ({sp.get('days', 0)}d, "
                         f"{cov.get('archive_days', 0)} archive, {len(gaps)} gaps{gap_txt})")
        except Exception as exc:
            lines.append(f"Lake:   error ({exc})")
    else:
        lines.append("Lake:   absent (data/lake)")

    for label, mp in (("Bundle", root / "data" / "bundle" / MANIFEST), ("Models", root / "models-branch" / MANIFEST)):
        if mp.exists():
            try:
                m = json.loads(mp.read_text())
                age = max(0.0, (time.time() - float(m.get("built_ts", 0))) / 86400.0)
                st, warn = bundle_age_status(age)
                cm_info = (m.get("models") or {}).get("client_model") or {}
                lines.append(f"{label:<7} {m.get('version')} age={age:.1f}d [{st}] "
                             f"routes={cm_info.get('routes_carry', '?')} holds={cm_info.get('holds', '?')}"
                             + (f" ({warn})" if warn else ""))
            except Exception as exc:
                lines.append(f"{label:<7} unreadable ({exc})")
        else:
            lines.append(f"{label:<7} absent ({mp.relative_to(root)})")

    db = root / "data" / "mta.sqlite"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)
            try:
                idxs = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY 1")]
            finally:
                con.close()
            idx_preview = ", ".join(idxs[:6]) + ("…" if len(idxs) > 6 else "")
            lines.append(f"SQLite: {db.stat().st_size / 1e6:.1f} MB, {len(idxs)} indexes ({idx_preview})")
        except Exception as exc:
            lines.append(f"SQLite: unreadable ({exc})")
    else:
        lines.append("SQLite: absent (data/mta.sqlite)")

    gc = root / "data" / "gtfs"
    if gc.exists():
        try:
            vs = gt.list_versions(gc)
            sel = next((v["version"] for v in vs if v.get("selected")), "-")
            lines.append(f"GTFS:   {len(vs)} cached pick(s), selected={sel}")
        except Exception as exc:
            lines.append(f"GTFS:   error ({exc})")
    else:
        lines.append("GTFS:   absent (data/gtfs)")

    lake_card = root / "data" / "models_lake" / "arrival.card.json"
    root_card = root / "data" / "arrival.card.json"
    if lake_card.exists() and (not root_card.exists() or lake_card.stat().st_mtime >= root_card.stat().st_mtime):
        cp = lake_card
    else:
        cp = root_card
    if cp.exists():
        try:
            c = json.loads(cp.read_text())
            ev = c.get("evaluation") or {}
            lines.append(f"Card:   {cp.relative_to(root)} status={c.get('status')} mae={ev.get('mae_model')} "
                         f"sched={ev.get('mae_schedule')} cov={ev.get('coverage_p10_p90')}")
        except Exception as exc:
            lines.append(f"Card:   unreadable ({exc})")
    else:
        lines.append(f"Card:   absent ({cp.relative_to(root)})")

    gp = default_client_gbdt(search_dir=root / "data" / "models_lake")
    if gp is not None and gp.exists():
        lines.append(f"GBDT:   {gp.relative_to(root)} ({gp.stat().st_size / 1024:.1f} KB)")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--lake", default="data/lake")
    b.add_argument("--out", default="data/bundle")
    b.add_argument("--gtfs", default="data/gtfs_subway.zip", help="fallback single-pick GTFS zip")
    b.add_argument("--gtfs-cache", default="data/gtfs", help="multi-pick GTFS cache directory (pipeline/gtfs.py)")
    b.add_argument("--days", type=int, default=45, help="days of the lake the client tables are fitted on")
    b.add_argument("--carry-rows", type=int, default=1_500_000, help="arrivals the lateness-carry tables are fitted on (whole trips)")
    b.add_argument("--delay-model", default=None, help="delay lifecycle model JSON (default: data/models_lake/delay_model.json if newer, else data/delay_model.json)")
    b.add_argument("--arrival-card", default=None, help="arrival model card JSON (default: data/models_lake/arrival.card.json if newer, else data/arrival.card.json)")
    b.add_argument("--client-gbdt", default=None, help="optional Tier 2 compact client GBDT JSON(.gz) (default: data/models_lake/client_gbdt.json[.gz])")
    b.add_argument("--track-graph", default=None, help="optional TrackGraphNet export dir (default: data/models_lake/track_graph)")
    c = sub.add_parser("check")
    c.add_argument("--bundle", default="data/bundle")
    g = sub.add_parser("gate")
    g.add_argument("--bundle", default="data/bundle")
    g.add_argument("--prev", default=None, help="optional previous bundle directory for held-out regression checks")
    g.add_argument("--min-routes", type=int, default=20)
    g.add_argument("--max-mae-regression", type=float, default=0.05)
    g.add_argument("--no-require-weekend", action="store_true")
    p = sub.add_parser("publish")
    p.add_argument("--bundle", default="data/bundle")
    p.add_argument("--repo", default=str(lib.ROOT))
    p.add_argument("--remote", default="origin")
    p.add_argument("--branch", default="models")
    p.add_argument("--no-push", action="store_true")
    p.add_argument("--prev", default=None)
    p.add_argument("--min-routes", type=int, default=20)
    p.add_argument("--max-mae-regression", type=float, default=0.05)
    p.add_argument("--no-require-weekend", action="store_true")
    i = sub.add_parser("install")
    i.add_argument("--bundle", required=True)
    i.add_argument("--site", required=True, help="the built site's data directory (_site/data)")
    i.add_argument("--max-age-days", type=float, default=AGE_MAX_DAYS)
    i.add_argument("--prev", default=None)
    i.add_argument("--min-routes", type=int, default=20)
    i.add_argument("--max-mae-regression", type=float, default=0.05)
    i.add_argument("--no-require-weekend", action="store_true")
    d = sub.add_parser("doctor")
    d.add_argument("--root", default=".")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if args.cmd == "build":
        cache_dir = Path(args.gtfs_cache) if args.gtfs_cache else None
        fb = Path(args.gtfs) if args.gtfs else None
        if cache_dir is not None and cache_dir.exists():
            static = GTFSCache(cache_dir, fallback_zip=fb if (fb and fb.exists()) else None)
        else:
            static = lib.load_static(args.gtfs)
        m = build(
            Lake(args.lake), static, Path(args.out), days=args.days, carry_rows=args.carry_rows,
            delay_model=args.delay_model, arrival_card=args.arrival_card, client_gbdt=args.client_gbdt,
            track_graph_dir=args.track_graph,
        )
        print(json.dumps({k: m[k] for k in ("version", "built_at", "lake", "models")}, indent=1, default=str))
        return 0
    if args.cmd == "check":
        bad = private_findings(Path(args.bundle))
        print("\n".join(bad) if bad else "clean")
        return 1 if bad else 0
    if args.cmd == "gate":
        ok, failures = gate(
            Path(args.bundle),
            prev_bundle_dir=Path(args.prev) if args.prev else None,
            min_routes=args.min_routes,
            max_mae_regression=args.max_mae_regression,
            require_weekend_bands=not args.no_require_weekend,
        )
        print(json.dumps({"ok": ok, "failures": failures}, indent=1))
        return 0 if ok else 1
    if args.cmd == "publish":
        print(json.dumps(publish(
            Path(args.bundle), Path(args.repo), args.remote, args.branch, push=not args.no_push,
            prev_bundle=Path(args.prev) if args.prev else None, min_routes=args.min_routes,
            require_weekend_bands=not args.no_require_weekend, max_mae_regression=args.max_mae_regression,
        ), indent=1))
        return 0
    if args.cmd == "install":
        print(json.dumps(install(
            Path(args.bundle), Path(args.site), args.max_age_days,
            prev_bundle=Path(args.prev) if args.prev else None, min_routes=args.min_routes,
            require_weekend_bands=not args.no_require_weekend, max_mae_regression=args.max_mae_regression,
        ), indent=1))
        return 0
    if args.cmd == "doctor":
        print(doctor_report(Path(args.root)))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
