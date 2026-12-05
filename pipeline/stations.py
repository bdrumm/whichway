"""The nightly all-stations job: a station report and a propagation model for every platform, one route group at a time.

    python -m pipeline.stations run --data-dir mirror --gtfs data/gtfs_subway.zip --shard bdfm --out out [--jobs 4] [--bootstrap 500] [--days 45] [--limit N]
    python -m pipeline.stations catalog --summaries out/summary_*.json --gtfs data/gtfs_subway.zip --out stations.json

A shard is a route group (``SHARDS``); a platform belongs to the group of its primary route, the route with the most
scheduled stop events there over the coming week (routes with fewer than ``MIN_EVENTS_PER_DAY`` are ignored). Per shard
the job builds a store on a temporary file from the ``arrivals_all/`` and ``dwells_all/`` day files of the data
directory (the branch layout, or the R2 mirror), restricted to the shard's platforms, their upstream stops and
terminals, then runs ``analysis/engine.py::analyze_station`` and ``realtime/propagation.py::fit_model`` per platform in
a process pool. Each platform gets ``reports/<stop_id>.json`` (the report with the stop's dwell profile and hold
summary embedded) and ``models/<stop_id>.json``; the shard writes ``summary_<shard>.json``, and ``catalog`` folds the
summaries into ``stations.json`` for the site. docs/stations.md has the knobs and the budget.
"""
from __future__ import annotations

import argparse
import json
import logging
import multiprocessing as mp
import shutil
import sys
import tempfile
import time
import traceback
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from mta_delay_insights import config
from mta_delay_insights.analysis.dwell import dwell_profile
from mta_delay_insights.analysis.engine import AnalysisRequest, analyze_station
from mta_delay_insights.analysis.holds import hold_summary
from mta_delay_insights.analysis.metrics import merge_intervals
from mta_delay_insights.analysis.significance import benjamini_hochberg, severity_label
from mta_delay_insights.collect.dwells import HOLD_SEC
from mta_delay_insights.realtime.propagation import fit_model
from mta_delay_insights.sources.alerts import alert_kind
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS
from mta_delay_insights.storage.db import Store

from . import lib

log = logging.getLogger(__name__)

# Route groups: the matrix of the nightly workflow. A platform is analysed by the group of its primary route.
SHARDS: dict[str, list[str]] = {
    "123": ["1", "2", "3"],
    "456": ["4", "5", "6", "6X"],
    "7S": ["7", "7X", "GS"],
    "ace": ["A", "C", "E", "H", "FS"],
    "bdfm": ["B", "D", "F", "FX", "M"],
    "g": ["G"],
    "jz": ["J", "Z"],
    "l": ["L"],
    "nqrw": ["N", "Q", "R", "W"],
    "si": ["SI"],
}
ROUTE_GROUP: dict[str, str] = {r: g for g, rs in SHARDS.items() for r in rs}

MIN_EVENTS_PER_DAY = 10     # a route with fewer scheduled stop events per day at the platform is not "serving" it
SHARD_DAYS = 7              # service dates (from the service date on) the primary route is decided over: weekday and weekend patterns both count
UPSTREAM_STOPS = 6          # stops before the platform whose arrivals the lenses and the model need
MIN_BASELINE_HOURS = 36     # as pipeline/build_site.py: below this the report describes the window only
HOLD_DAYS = 30              # the hold summary's window (the mirror keeps holds for 30 days)
FULL_DAY_ROWS = 50_000      # an arrivals_all day file with at least this many rows counts as a fully covered day
MODEL_LOOKBACK_DAYS = 21
SHARE_MIN, SHARE_MAX = 0.2, 1.0
INSERT_CHUNK = 200_000


class _ExactStations:
    """``StaticGTFS`` whose ``find_stations`` answers an exact parent id with that station only.

    ``StaticGTFS.find_stations`` also matches names containing the query, and ``engine.resolve_target`` takes the
    first match: ``AnalysisRequest(station="125")`` (59 St-Columbus Circle) would resolve to "125 St" (stop 116),
    which sorts first. Twenty parent ids of the current schedule collide like this. Every other call goes through."""

    def __init__(self, static: StaticGTFS):
        self._static = static

    def find_stations(self, query: str) -> pd.DataFrame:
        hit = self._static.find_stations(query)
        exact = hit[hit["stop_id"] == query]
        return exact.reset_index(drop=True) if not exact.empty else hit

    def __getattr__(self, name: str):
        return getattr(self._static, name)


def service_date_at(now: datetime) -> date:
    """The service date in force at ``now`` (the realtime exports use the same 3-hour rule)."""
    return (now.astimezone(NY_TZ) - timedelta(hours=3)).date()


def platform_ids(static: StaticGTFS) -> list[str]:
    """Every directional platform (a child stop whose id ends in N or S)."""
    s = static.stops
    kids = s[s["parent_station"].notna() & (s["parent_station"].astype(str) != "")]
    return sorted(k for k in kids["stop_id"].astype(str) if k[-1:] in ("N", "S"))


def platform_routes(static: StaticGTFS, service_date: date, days: int = SHARD_DAYS,
                    min_events_per_day: float = MIN_EVENTS_PER_DAY) -> dict[str, list[str]]:
    """Platform -> its routes, the primary (most scheduled stop events) first.

    Counted over ``days`` service dates from ``service_date`` that have any service, so a weekday-only route (the B,
    the W) still serves its platforms when the job runs on a Saturday; routes under ``min_events_per_day`` on average
    are dropped. Platforms without a qualifying route (the unused 7 express stops, the Rockaway Park loop end) are
    left out."""
    ids = platform_ids(static)
    counts: dict[tuple[str, str], int] = {}
    n_days = 0
    for i in range(days):
        d = service_date + timedelta(days=i)
        if not static.active_services(d):
            continue
        ev = static.scheduled_stop_events(ids, d)
        if ev.empty:
            continue
        n_days += 1
        for (sid, r), n in ev.groupby(["stop_id", "route_id"]).size().items():
            counts[(str(sid), str(r))] = counts.get((str(sid), str(r)), 0) + int(n)
    if not n_days:
        return {}
    per: dict[str, list[tuple[int, str]]] = {}
    for (sid, r), n in counts.items():
        if n / n_days >= min_events_per_day:
            per.setdefault(sid, []).append((n, r))
    return {sid: [r for _, r in sorted(v, key=lambda x: (-x[0], x[1]))] for sid, v in sorted(per.items())}


def _platform(static: StaticGTFS, stop_id: str, routes: list[str]) -> dict:
    parent = static.parent_of(stop_id)
    direction = stop_id[-1]
    name = static.stop_name(parent)
    return {"stop_id": stop_id, "parent": parent, "direction": direction, "routes": list(routes), "primary": routes[0],
            "station_name": name, "label": f"{name}, {'northbound' if direction == 'N' else 'southbound'} {'/'.join(routes)}"}


def shard_platforms(static: StaticGTFS, shard: str, service_date: date | None = None, days: int = SHARD_DAYS,
                    routes_by_platform: dict[str, list[str]] | None = None) -> list[dict]:
    """The platforms whose primary route belongs to ``shard``, with their routes (all routes at the platform, not
    only the group's: the report is about the platform)."""
    if shard not in SHARDS:
        raise KeyError(f"unknown shard {shard!r}; one of {', '.join(SHARDS)}")
    pr = routes_by_platform if routes_by_platform is not None else platform_routes(static, service_date or service_date_at(datetime.now(NY_TZ)), days)
    return [_platform(static, sid, routes) for sid, routes in pr.items() if ROUTE_GROUP.get(routes[0]) == shard]


def shard_stops(static: StaticGTFS, platforms: list[dict], upstream: int = UPSTREAM_STOPS) -> set[str]:
    """The stops the shard store needs: the platforms, ``upstream`` stops before each on every route (where the other
    routes merge in), and each route's origin terminal in that direction."""
    stops: set[str] = set()
    for p in platforms:
        stops.add(p["stop_id"])
        for r in p["routes"]:
            stops |= set(static.upstream_stops(r, p["direction"], p["stop_id"], upstream))
            t = static.terminal_stop(r, p["direction"])
            if t:
                stops.add(t)
    return stops


def complex_map(stations: pd.DataFrame | None) -> dict[str, str]:
    """GTFS parent id -> station complex id from the Open Data stations table (``context/stations.csv.gz``)."""
    if stations is None or stations.empty or "gtfs_stop_id" not in stations or "complex_id" not in stations:
        return {}
    s = stations.dropna(subset=["gtfs_stop_id", "complex_id"])
    return {str(a): str(b).split(".")[0] for a, b in zip(s["gtfs_stop_id"], s["complex_id"])}


def rider_share(platform: dict, routes_by_platform: dict[str, list[str]], complex_of: dict[str, str], static: StaticGTFS) -> float:
    """Share of the complex's entries boarding at this platform: one over the platforms serving the direction at the
    complex, clamped to [SHARE_MIN, SHARE_MAX]. Without a complex table the GTFS parent stands in (one platform per
    direction, share 1.0); the featured targets keep their configured 0.5 in the hourly build."""
    cid = complex_of.get(platform["parent"], platform["parent"])
    n = sum(1 for sid in routes_by_platform
            if sid[-1] == platform["direction"] and complex_of.get(static.parent_of(sid), static.parent_of(sid)) == cid)
    return max(SHARE_MIN, min(SHARE_MAX, 1.0 / max(1, n)))


# ---- the shard store ---------------------------------------------------------- #
def _day_files(data_dir: Path, sub: str, days: int | None) -> list[Path]:
    d = Path(data_dir) / sub
    if not d.exists():
        return []
    files = sorted(f for f in d.glob("*.csv.gz") if f.name[:4].isdigit())
    return files[-days:] if days else files


def _insert_daily(store: Store, data_dir: Path, sub: str, days: int | None, stops: set[str], insert) -> tuple[int, dict[str, int]]:
    """Read the day files of ``sub`` one at a time (as ``lib._load_daily`` does, but never holding more than one day),
    keep the rows at ``stops`` and insert them. Returns (rows kept, rows per day before filtering: the coverage)."""
    kept, per_day = 0, {}
    for f in _day_files(data_dir, sub, days):
        x = pd.read_csv(f, dtype={"start_date": str, "train_id": str, "sched_track": str, "actual_track": str}) if sub.startswith("arrivals") else pd.read_csv(f)
        per_day[f.name.split(".")[0]] = int(len(x))
        if "stop_id" in x.columns:
            x = x[x["stop_id"].isin(stops)]
        for i in range(0, len(x), INSERT_CHUNK):
            insert(x.iloc[i:i + INSERT_CHUNK])
        kept += int(len(x))
    return kept, per_day


def load_shard_store(data_dir: str | Path, stops: set[str], days: int = 45, path: str | Path | None = None,
                     seen_ts: float | None = None) -> tuple[Store, dict]:
    """A ``Store`` on a file (``path``, else a temporary one) holding the arrivals, dwells and alerts the shard needs.

    ``arrivals_all/`` and ``dwells_all/`` are read day file by day file and filtered to ``stops``; when ``dwells_all/``
    is absent the hourly build's ``dwells/`` subset stands in. Returns the store and a dict with the row counts and the
    per-day arrival counts (every stop) that decide coverage."""
    data_dir = Path(data_dir)
    if path is None:
        path = Path(tempfile.mkdtemp(prefix="stations_")) / "shard.sqlite"
    store = Store(path)
    n_arr, arr_days = _insert_daily(store, data_dir, "arrivals_all", days, stops, store.insert_arrivals)
    sub = "dwells_all" if (data_dir / "dwells_all").exists() else "dwells"
    n_dw, _ = _insert_daily(store, data_dir, sub, days, stops, store.insert_dwells)
    alerts = lib.load_alerts(data_dir, days=days)
    n_al = store.upsert_alerts(alerts, seen_ts=seen_ts or time.time()) if not alerts.empty else 0
    info = {"arrivals": n_arr, "dwells": n_dw, "dwell_source": sub, "alerts": int(n_al), "arrivals_per_day": arr_days, "path": str(path)}
    log.info("shard store %s: %s arrivals, %s dwells (%s), %s alerts at %d stops", path, n_arr, n_dw, sub, n_al, len(stops))
    return store, info


def coverage_intervals(data_dir: str | Path, arrivals_per_day: dict[str, int] | None = None,
                       full_day_rows: int = FULL_DAY_ROWS) -> list[tuple[float, float]]:
    """Polling intervals for ``analyze_station``: whole days whose ``arrivals_all`` file is full, the collect runs'
    per-feed first/last polls from ``runs.json`` (the engine's hourly compactions log the same), the backfilled days,
    and ``pipeline.mirror``'s intervals when that module is available. Empty means a continuous collector."""
    data_dir = Path(data_dir)
    out: list[tuple[float, float]] = []
    days = set()
    for day, n in (arrivals_per_day or {}).items():
        if n >= full_day_rows:
            days.add(day)
    mpath = data_dir / "arrivals_all" / "backfill_manifest.json"
    if mpath.exists():
        try:
            days |= {d for d, v in json.loads(mpath.read_text()).get("days", {}).items() if v.get("rows")}
        except Exception:
            pass
    for day in sorted(days):
        try:
            d0 = datetime.fromisoformat(day).replace(tzinfo=NY_TZ)
        except ValueError:
            continue
        out.append((d0.timestamp(), (d0 + timedelta(days=1)).timestamp()))
    for r in lib.load_runs(data_dir):
        if r.get("kind") != "collect":
            continue
        for f in r.get("per_feed", []) or []:
            try:
                a, b = float(f["first_ts"]), float(f["last_ts"])
            except (KeyError, TypeError, ValueError):
                continue
            if b > a:
                out.append((a, b))
    try:
        from . import mirror  # another part of the batch; optional here
        fn = getattr(mirror, "coverage_intervals", None)
        if fn is not None:
            out.extend((float(a), float(b)) for a, b in fn(data_dir) if b > a)
    except Exception:
        pass
    return merge_intervals(out)


def _windows(arrivals: pd.DataFrame, now: datetime) -> tuple[datetime, datetime, datetime, datetime, dict]:
    """Window = the most recent half of the coverage (at least a day), baseline = the rest (pipeline/build_site.py's rule)."""
    first = datetime.fromtimestamp(float(arrivals["arrival_ts"].min()), NY_TZ)
    span_h = (now - first).total_seconds() / 3600
    if span_h < MIN_BASELINE_HOURS:
        return first, now, first, first, {"span_hours": round(span_h, 1), "mode": "window_only"}
    half = timedelta(hours=max(24.0, span_h / 2))
    ws = now - half
    return ws, now, first, ws, {"span_hours": round(span_h, 1), "mode": "split"}


def _dwells_at(store: Store, stop_ids: list[str]) -> pd.DataFrame:
    frames = [store.dwells(stop_ids=stop_ids[i:i + 400]) for i in range(0, len(stop_ids), 400)]
    frames = [f for f in frames if f is not None and not f.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def platform_extras(store: Store, static: StaticGTFS, platforms: list[dict], now_ts: float) -> tuple[dict, dict]:
    """Per platform: its entry in the dwell profile and in the hold summary (holds of the last HOLD_DAYS days, each
    platform summarised on its own so the summary's top-25 cap cannot drop it)."""
    ids = [p["stop_id"] for p in platforms]
    dw = _dwells_at(store, ids)
    if dw.empty:
        return {}, {}
    prof = dwell_profile(dw, static)
    dwell_by_stop = {s["stop_id"]: s for s in prof["stops"]}
    holds = dw[(dw["dwell_sec"] >= HOLD_SEC) & (dw["stopped_from_ts"] >= now_ts - HOLD_DAYS * 86400)]
    alerts = store.alerts(now_ts - HOLD_DAYS * 86400, now_ts) if not holds.empty else None
    if alerts is not None and not alerts.empty:
        # only unplanned delay alerts take part in the latency match; hold_summary's own filter selects no columns
        # (``a[[]]``) when none is left, so hand it None instead of an empty frame
        keep = [alert_kind(t, hd) == "delay" and not p for t, hd, p in zip(alerts["alert_type"], alerts["header"], alerts["planned"].astype(bool))]
        alerts = alerts[keep] if any(keep) else None
    hold_by_stop = {}
    for sid, g in holds.groupby("stop_id"):
        try:
            hs = hold_summary(g, alerts, static)
        except Exception as exc:
            log.warning("hold summary %s: %s", sid, exc)
            continue
        if hs.get("by_stop"):
            hold_by_stop[sid] = {**hs["by_stop"][0], "days": hs["days"], "n_terminal": hs.get("n_terminal", 0),
                                 "long": hs.get("long"), "longest": hs.get("longest", [])[:5]}
    return dwell_by_stop, hold_by_stop


# ---- the per-platform worker ----------------------------------------------------- #
_W: dict = {}


def _open_store(path: str) -> Store:
    """The shard store for a worker: read-only when the Store supports it (no schema writes, no WAL switch across
    processes), else a plain connection."""
    try:
        return Store(path, read_only=True)
    except TypeError:
        return Store(path)


def _init_worker(store_path: str, gtfs_path: str, bootstrap: int, now_iso: str, out_dir: str, shard: str,
                 incidents: pd.DataFrame | None, weather: pd.DataFrame | None, coverage: list[tuple[float, float]]) -> None:
    _W.update(store=_open_store(store_path), static=_ExactStations(StaticGTFS.load(gtfs_path)), bootstrap=bootstrap,
              now=datetime.fromisoformat(now_iso), out=Path(out_dir), shard=shard, incidents=incidents, weather=weather,
              coverage=coverage)


def _stub(job: dict, status: str, message: str, now: datetime) -> dict:
    return {"id": job["stop_id"], "label": job["label"], "station_name": job["station_name"], "station": job["parent"],
            "direction": job["direction"], "routes": job["routes"], "status": status, "message": message[:300],
            "generated_at": now.isoformat(), "source": "nightly"}


def analyze_platform(job: dict) -> dict:
    """One platform: report + model to the out dir; returns the summary entry. Runs in a pool worker (``_W``)."""
    store, static, now, out = _W["store"], _W["static"], _W["now"], _W["out"]
    t0 = time.time()
    sid, routes = job["stop_id"], job["routes"]
    entry = {"id": sid, "name": job["station_name"], "parent": job["parent"], "direction": job["direction"], "routes": routes,
             "primary": job["primary"], "complex": job.get("complex"), "share": job["share"], "status": "ok"}
    try:
        arr = store.arrivals(sid, None, now.timestamp(), routes)
        if arr.empty:
            raise ValueError("no arrivals collected for this platform")
        ws, we, bs, be, cov = _windows(arr, now)
        rp = pd.DataFrame(job["ridership"]) if job.get("ridership") else None
        req = AnalysisRequest(station=job["parent"], direction=job["direction"], routes=list(routes),
                              window_start=ws, window_end=we, baseline_start=bs, baseline_end=be,
                              route_share_of_entries=job["share"],
                              defaults=replace(config.DEFAULTS, bootstrap_iterations=_W["bootstrap"]))
        report = analyze_station(store, static, req, ridership_profile=rp, incidents=_W["incidents"],
                                 weather_daily=_W["weather"], coverage_intervals=_W["coverage"])
        d = report.to_dict()
        if d["target"]["stop_id"] != sid:
            raise ValueError(f"resolved {d['target']['stop_id']} for {sid}")
        model_info = None
        try:
            resolved = {"id": sid, "label": job["label"], "station_id": job["parent"], "station_name": job["station_name"],
                        "stop_id": sid, "direction": job["direction"], "routes": list(routes),
                        "upstream": {r: static.upstream_stops(r, job["direction"], sid, UPSTREAM_STOPS) for r in routes},
                        "terminals": {r: static.terminal_stop(r, job["direction"]) for r in routes}}
            m = fit_model(store, static, resolved, now.timestamp(), lookback_days=MODEL_LOOKBACK_DAYS)
            (out / "models" / f"{sid}.json").write_text(json.dumps(m.to_dict(), default=str))
            model_info = {"n_arrivals": m.n_arrivals, "n_days": m.n_days, "calibrated_routes": sorted(m.eta_bias), "carry_routes": sorted(m.lateness_carry)}
        except Exception as exc:
            log.warning("model %s: %s", sid, exc)
            model_info = {"error": str(exc)[:200]}
        d.update({"id": sid, "label": job["label"], "station_name": job["station_name"], "station": job["parent"],
                  "direction": job["direction"], "routes": list(routes), "primary": job["primary"], "complex": job.get("complex"),
                  "status": "ok", "arrival_count": int(len(arr)),
                  "first_arrival": datetime.fromtimestamp(float(arr["arrival_ts"].min()), NY_TZ).isoformat(),
                  "last_arrival": datetime.fromtimestamp(float(arr["arrival_ts"].max()), NY_TZ).isoformat(),
                  "coverage_windows": cov, "generated_at": now.isoformat(), "source": "nightly", "shard": _W["shard"],
                  "bootstrap_iterations": _W["bootstrap"], "route_share_of_entries": job["share"],
                  "dwell": job.get("dwell"), "holds": job.get("holds"), "model": model_info})
        (out / "reports" / f"{sid}.json").write_text(json.dumps(d, default=str))
        # Simes omnibus p-value across the platform's comparisons (exact min of within-platform BH q-values)
        # so catalog() can apply Benjamini-Hochberg FDR across all ~950 platforms simultaneously.
        comp_qs = [c.q_value for c in report.comparisons if c.q_value is not None and pd.notna(c.q_value)]
        comp_ps = [c.p_value for c in report.comparisons if c.p_value is not None and pd.notna(c.p_value)]
        platform_p = float(min(comp_qs)) if comp_qs else (float(min(comp_ps)) if comp_ps else None)
        has_worse = any(c.direction == "worse" for c in report.comparisons)
        entry.update({"severity": {"score": d["severity"]["score"], "label": d["severity"]["label"]}, "verdict": d["verdict"],
                      "focus_hours": d["focus_hours"], "arrival_count": int(len(arr)), "coverage_windows": cov,
                      "impact": d["impact"], "model": model_info,
                      "min_p_value": platform_p, "has_worse": bool(has_worse)})
    except Exception as exc:
        status = "insufficient_data" if isinstance(exc, ValueError) else "error"
        msg = str(exc) if isinstance(exc, ValueError) else f"{exc.__class__.__name__}: {exc} | {traceback.format_exc().strip().splitlines()[-2][:160]}"
        log.warning("platform %s: %s", sid, msg)
        (out / "reports" / f"{sid}.json").write_text(json.dumps(_stub(job, status, msg, now), default=str))
        entry.update({"status": status, "message": msg[:300], "severity": None, "verdict": None})
    entry["seconds"] = round(time.time() - t0, 1)
    log.info("platform %s: %s in %.1f s", sid, entry["status"], entry["seconds"])
    return entry


# ---- the shard ------------------------------------------------------------------ #
def run_shard(data_dir: str | Path, gtfs: str | Path, shard: str, out: str | Path, jobs: int = 4, bootstrap: int = 500,
              days: int = 45, limit: int | None = None, now: datetime | None = None, store_path: str | Path | None = None,
              keep_store: bool = False) -> dict:
    """Analyse every platform of ``shard``; returns the summary (also written to ``out/summary_<shard>.json``)."""
    t0 = time.time()
    data_dir, out = Path(data_dir), Path(out)
    (out / "reports").mkdir(parents=True, exist_ok=True)
    (out / "models").mkdir(parents=True, exist_ok=True)
    now = (now or datetime.now(NY_TZ)).astimezone(NY_TZ)
    static = StaticGTFS.load(gtfs)
    sd = service_date_at(now)
    routes_by_platform = platform_routes(static, sd)
    platforms = shard_platforms(static, shard, sd, routes_by_platform=routes_by_platform)
    if limit:
        platforms = platforms[:limit]
    stops = shard_stops(static, platforms)
    log.info("shard %s: %d platforms, %d stops, service date %s", shard, len(platforms), len(stops), sd)
    store, info = load_shard_store(data_dir, stops, days, store_path, seen_ts=now.timestamp())
    coverage = coverage_intervals(data_dir, info["arrivals_per_day"])
    complex_of = complex_map(lib.load_context(data_dir, "stations"))
    rp_all = lib.load_context(data_dir, "ridership_profile_complex")
    incidents = lib.load_context(data_dir, "trains_delayed")
    weather = lib.load_context(data_dir, "weather_daily")
    dwell_by_stop, hold_by_stop = platform_extras(store, static, platforms, now.timestamp())
    work = []
    for p in platforms:
        cid = complex_of.get(p["parent"])
        rp = None
        if rp_all is not None and not rp_all.empty and cid is not None:
            sub = rp_all[rp_all["station_complex_id"].astype(str) == cid]
            rp = sub[["day_type", "hour", "riders_per_hour"]].to_dict(orient="records") if not sub.empty else None
        work.append({**p, "complex": cid, "share": rider_share(p, routes_by_platform, complex_of, static), "ridership": rp,
                     "dwell": dwell_by_stop.get(p["stop_id"]), "holds": hold_by_stop.get(p["stop_id"])})
    store.close()
    init = (str(store.path), str(gtfs), int(bootstrap), now.isoformat(), str(out), shard, incidents, weather, coverage)
    if jobs <= 1 or len(work) <= 1:
        _init_worker(*init)
        results = [analyze_platform(j) for j in work]
    else:
        with mp.get_context("spawn").Pool(jobs, initializer=_init_worker, initargs=init) as pool:
            results = pool.map(analyze_platform, work, chunksize=1)
    seconds = round(time.time() - t0, 1)
    summary = {"shard": shard, "generated_at": now.isoformat(), "service_date": sd.isoformat(), "days": days, "bootstrap": bootstrap,
               "jobs": jobs, "n_platforms": len(results), "n_ok": sum(1 for r in results if r["status"] == "ok"),
               "seconds": seconds, "seconds_per_platform": round(sum(r["seconds"] for r in results) / max(1, len(results)), 1),
               "store": {k: info[k] for k in ("arrivals", "dwells", "dwell_source", "alerts")}, "coverage_intervals": len(coverage),
               "stops": len(stops), "platforms": results}
    (out / f"summary_{shard}.json").write_text(json.dumps(summary, default=str))
    if not keep_store and store_path is None:
        shutil.rmtree(Path(info["path"]).parent, ignore_errors=True)
    log.info("shard %s: %d/%d ok in %.0f s (%.1f s per platform)", shard, summary["n_ok"], len(results), seconds, summary["seconds_per_platform"])
    return summary


# ---- the catalog ----------------------------------------------------------------- #
def featured_platforms(static: StaticGTFS, targets: dict | None) -> dict[str, str]:
    """stop_id -> target id for the featured (hourly) targets."""
    out = {}
    for t in (targets or {}).get("targets", []):
        try:
            r = lib.resolve_target(_ExactStations(static), {**t, "upstream_stops": 1})
            out[r["stop_id"]] = t["id"]
        except Exception as exc:
            log.warning("featured target %s: %s", t.get("id"), exc)
    return out


def apply_catalog_fdr(stations: list[dict], alpha: float = 0.05) -> dict:
    """Apply Benjamini-Hochberg FDR across all reported platforms in ``stations`` in place.

    Prevents thousands of expected nightly false positives across the ~950-platform catalog.
    Returns catalog-level FDR summary metadata.
    """
    tested_idx: list[int] = []
    p_vals: list[float] = []
    for i, st in enumerate(stations):
        if st.get("status") != "ok":
            st["q_value"] = None
            st["fdr_significant"] = None
            continue
        p = st.get("min_p_value")
        if p is not None and pd.notna(p):
            tested_idx.append(i)
            p_vals.append(float(p))
        else:
            st["q_value"] = None
            st["fdr_significant"] = None
    if not tested_idx:
        return {"method": "benjamini_hochberg", "alpha": float(alpha), "n_tested": 0, "n_significant": 0}
    q_vals = benjamini_hochberg(p_vals)
    n_sig = 0
    for idx, q in zip(tested_idx, q_vals):
        st = stations[idx]
        q_clean = float(q) if pd.notna(q) else None
        has_worse = st.get("has_worse")
        fdr_sig = bool(q_clean is not None and q_clean < alpha and (has_worse is not False))
        st["q_value"] = q_clean
        st["fdr_significant"] = fdr_sig
        if fdr_sig:
            n_sig += 1
        sev = st.get("severity")
        if isinstance(sev, dict):
            sev = dict(sev)
            sev["q_value"] = q_clean
            sev["fdr_significant"] = fdr_sig
            if not fdr_sig and (sev.get("score") or 0) > 0:
                sev.setdefault("raw_score", sev["score"])
                sev["score"] = 0.0
                sev["label"] = severity_label(0.0)
            st["severity"] = sev
    return {"method": "benjamini_hochberg", "alpha": float(alpha), "n_tested": len(tested_idx), "n_significant": n_sig}


def catalog(summaries: list[dict], static: StaticGTFS, targets: dict | None = None, now: datetime | None = None,
            service_date: date | None = None, existing: dict | None = None, fdr_alpha: float = 0.05) -> dict:
    """``stations.json``: every platform of the schedule with its routes, complex, featured id and the latest
    summary's status, severity and verdict (``missing`` when no shard reported it), with catalog-wide
    Benjamini-Hochberg FDR applied across all reported platforms.

    When ``existing`` is provided (the previously published ``stations.json``), shards not present in
    ``summaries`` keep their prior entries and shard metadata instead of being overwritten as ``missing``
    (e.g. during a single-shard ``workflow_dispatch`` run)."""
    now = (now or datetime.now(NY_TZ)).astimezone(NY_TZ)
    if service_date is None:
        # the platforms the shards analysed: their service date, else the one in force now
        dates = [s.get("service_date") for s in summaries if s.get("service_date")]
        service_date = date.fromisoformat(max(dates)) if dates else service_date_at(now)
    pr = platform_routes(static, service_date)
    updated_shards = {s["shard"] for s in summaries if s.get("shard")}
    by_id: dict[str, dict] = {}
    shards: dict[str, dict] = {}
    if isinstance(existing, dict):
        for sh, meta in (existing.get("shards") or {}).items():
            if sh not in updated_shards and isinstance(meta, dict):
                shards[sh] = dict(meta)
        for p in existing.get("stations") or []:
            if not isinstance(p, dict):
                continue
            sid = p.get("stop_id") or p.get("id")
            if sid and p.get("shard") not in updated_shards:
                rec = dict(p)
                # Restore raw_score before re-applying catalog-wide FDR across merged shards
                sev = rec.get("severity")
                if isinstance(sev, dict) and "raw_score" in sev:
                    sev = dict(sev)
                    sev["score"] = sev["raw_score"]
                    sev["label"] = severity_label(sev["score"])
                    rec["severity"] = sev
                by_id[sid] = rec
    for s in summaries:
        shards[s["shard"]] = {k: s.get(k) for k in ("generated_at", "n_platforms", "n_ok", "seconds", "seconds_per_platform")}
        for p in s.get("platforms", []):
            by_id[p["id"]] = {**p, "shard": s["shard"], "generated_at": s.get("generated_at")}
    featured = featured_platforms(static, targets)
    stations = []
    for sid, routes in pr.items():
        shard = ROUTE_GROUP.get(routes[0])
        if shard is None:
            continue
        e = by_id.get(sid, {})
        parent = static.parent_of(sid)
        stations.append({"stop_id": sid, "name": static.stop_name(parent), "parent": parent, "direction": sid[-1], "routes": routes,
                         "primary": routes[0], "shard": shard, "complex": e.get("complex"), "featured": featured.get(sid),
                         "status": e.get("status", "missing"), "severity": e.get("severity"), "verdict": e.get("verdict"),
                         "focus_hours": e.get("focus_hours"), "arrival_count": e.get("arrival_count"), "generated_at": e.get("generated_at"),
                         "min_p_value": e.get("min_p_value"), "has_worse": e.get("has_worse")})
    fdr_meta = apply_catalog_fdr(stations, alpha=fdr_alpha)
    return {"generated_at": now.isoformat(), "n": len(stations), "n_reported": sum(1 for s in stations if s["status"] == "ok"),
            "fdr": fdr_meta, "shards": shards, "stations": stations}


# ---- CLI ---------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="analyse one shard: reports/, models/ and summary_<shard>.json under --out")
    r.add_argument("--data-dir", default=str(lib.DEFAULT_DATA_DIR))
    r.add_argument("--gtfs", default="data/gtfs_subway.zip")
    r.add_argument("--shard", required=True, choices=sorted(SHARDS))
    r.add_argument("--out", required=True)
    r.add_argument("--jobs", type=int, default=4)
    r.add_argument("--bootstrap", type=int, default=500)
    r.add_argument("--days", type=int, default=45)
    r.add_argument("--limit", type=int, default=None, help="only the first N platforms of the shard (local runs)")
    r.add_argument("--now", default=None, help="ISO datetime to analyse as of (default: now)")
    r.add_argument("--store", default=None, help="keep the shard store at this path instead of a temporary file")
    c = sub.add_parser("catalog", help="fold shard summaries into stations.json")
    c.add_argument("--summaries", nargs="+", required=True)
    c.add_argument("--gtfs", default="data/gtfs_subway.zip")
    c.add_argument("--targets", default=None)
    c.add_argument("--existing", default=None, help="existing stations.json to preserve shards absent from --summaries")
    c.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if args.cmd == "run":
        now = datetime.fromisoformat(args.now) if args.now else None
        if now is not None and now.tzinfo is None:
            now = now.replace(tzinfo=NY_TZ)
        s = run_shard(args.data_dir, args.gtfs, args.shard, args.out, jobs=args.jobs, bootstrap=args.bootstrap, days=args.days,
                      limit=args.limit, now=now, store_path=args.store)
        print(json.dumps({k: s[k] for k in ("shard", "n_platforms", "n_ok", "seconds", "seconds_per_platform")}))
        return 0
    summaries = []
    for p in args.summaries:
        try:
            summaries.append(json.loads(Path(p).read_text()))
        except Exception as exc:
            log.warning("summary %s unreadable: %s", p, exc)
    existing = None
    if args.existing and Path(args.existing).is_file():
        try:
            existing = json.loads(Path(args.existing).read_text())
        except Exception as exc:
            log.warning("existing catalog %s unreadable: %s", args.existing, exc)
    cat = catalog(summaries, StaticGTFS.load(args.gtfs), lib.load_targets(args.targets), existing=existing)
    Path(args.out).write_text(json.dumps(cat, separators=(",", ":"), default=str))
    print(json.dumps({"n": cat["n"], "n_reported": cat["n_reported"], "shards": sorted(cat["shards"]), "out": args.out}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
