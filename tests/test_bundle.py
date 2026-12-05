"""The model bundle: built from the lake, free of the rider's data, installed by the site build, published to a branch."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

from mta_delay_insights.sources.gtfs_static import NY_TZ  # noqa: E402
from pipeline import bundle as bd  # noqa: E402
from tests.test_lake import make_lake  # noqa: E402


def _build(static, tmp_path, monkeypatch, when: datetime | None = None):
    lake, sim, _, _, days, _ = make_lake(static, tmp_path, monkeypatch)
    card = {"status": "ok", "trained_at": "2026-10-08", "n_train": 10, "evaluation": {"mae_model": 60.0, "mae_schedule": 80.0, "coverage_p10_p90": 0.8},
            "legs": [{"from": "A", "to": "B", "from_name": "the rider's stop"}], "legs_collector": [], "data": {"k_set": [1, 2]}}
    (tmp_path / "card.json").write_text(json.dumps(card))
    (tmp_path / "delay.json").write_text(json.dumps({"generated": "2026-10-12", "lifetime": {"all": [1.0, 0.5]}}))
    out = tmp_path / "bundle"
    when = when or datetime(2026, 10, 31, 12, 0, tzinfo=NY_TZ)
    m = bd.build(lake, static, out, days=10, carry_rows=50_000, now=when, delay_model=tmp_path / "delay.json", arrival_card=tmp_path / "card.json")
    return out, m, lake


def test_build_fits_the_client_tables_and_strips_the_rider(static, tmp_path, monkeypatch):
    out, m, lake = _build(static, tmp_path, monkeypatch)
    for f in ("client_model.json", "delay_model.json", "arrival.card.json", "model_manifest.json", "README.md"):
        assert (out / f).exists(), f
    client = json.loads((out / "client_model.json").read_text())
    assert client["eta_calibration"]["n"] == 600 and client["hold_survival"]["n_holds"] > 0 and client["lateness_carry"]["n"] > 0
    assert "segment_excess" in client and client["blend_rho"] == pytest.approx(0.85)
    assert client["fitted_on"]["source"] == "lake" and client["fitted_on"]["arrivals"] > 1000
    card = json.loads((out / "arrival.card.json").read_text())
    assert "legs" not in card and "legs_collector" not in card and card["evaluation"]["mae_model"] == 60.0
    assert set(m["files"]) == {"client_model.json", "delay_model.json", "arrival.card.json"}
    assert m["models"]["arrival_model"]["mae_model"] == 60.0 and m["models"]["client_model"]["eta_samples"] == 600 and m["lake"]["archive_days"] == 3
    assert bd.private_findings(out) == [] and bd.verify(out)["version"] == m["version"]


def test_private_findings_catch_trip_derived_content(tmp_path):
    d = tmp_path / "b"; d.mkdir()
    (d / "x.json").write_text(json.dumps({"ok": 1, "nested": {"legs": [{"from": "A"}]}, "note": "from the rider"}))
    found = bd.private_findings(d)
    assert any("key /nested/legs" in f for f in found) and any("text at /note" in f for f in found)
    (d / "y.pkl").write_bytes(b"x")
    assert any("not a JSON table" in f for f in bd.private_findings(d))


def test_install_copies_a_fresh_bundle_and_skips_a_stale_one(static, tmp_path, monkeypatch):
    out, m, _ = _build(static, tmp_path, monkeypatch)
    site = tmp_path / "site" / "data"; site.mkdir(parents=True)
    (site / "client_model.json").write_text("{}")
    (out / ".git").write_text("gitdir: /somewhere/.git/worktrees/models-branch\n")     # what `git worktree add` leaves in the Action's checkout
    rep = bd.install(out, site, max_age_days=30, now=m["built_ts"] + 86400, min_routes=1, require_weekend_bands=False)
    assert rep["installed"] and rep["age_status"] == "ok" and (site / "models" / "arrival.card.json").exists() and (site / "model_manifest.json").exists()
    assert json.loads((site / "client_model.json").read_text())["fitted_on"]["source"] == "lake"
    rep_warn = bd.install(out, site, max_age_days=30, now=m["built_ts"] + 10 * 86400, min_routes=1, require_weekend_bands=False)
    assert rep_warn["installed"] and rep_warn["age_status"] == "warn" and rep_warn["warning"]
    rep_crit = bd.install(out, site, max_age_days=30, now=m["built_ts"] + 24 * 86400, min_routes=1, require_weekend_bands=False)
    assert rep_crit["installed"] and rep_crit["age_status"] == "critical" and rep_crit["warning"]
    rep = bd.install(out, site, max_age_days=30, now=m["built_ts"] + 40 * 86400, min_routes=1, require_weekend_bands=False)
    assert rep["installed"] is False and rep["reason"] == "stale"
    (out / "delay_model.json").write_text("{}")
    with pytest.raises(SystemExit):
        bd.install(out, site, max_age_days=30, now=m["built_ts"] + 1, min_routes=1, require_weekend_bands=False)


def test_publish_to_a_models_branch(static, tmp_path, monkeypatch):
    out, m, _ = _build(static, tmp_path, monkeypatch)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    work = tmp_path / "work"; work.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(work), *a], check=True, capture_output=True, text=True)  # noqa: E731
    g("init", "-q", "-b", "main"); g("config", "user.email", "t@example.com"); g("config", "user.name", "t")
    (work / "README.md").write_text("code\n"); g("add", "-A"); g("commit", "-qm", "code"); g("remote", "add", "origin", str(bare)); g("push", "-q", "origin", "main")
    rep = bd.publish(out, repo=work, remote="origin", branch="models", worktree="models-branch", push=True, min_routes=1, require_weekend_bands=False)
    assert rep["committed"] and rep["pushed"] and rep["version"] == m["version"]
    names = subprocess.run(["git", "-C", str(bare), "ls-tree", "--name-only", "models"], check=True, capture_output=True, text=True).stdout.split()
    assert {"client_model.json", "model_manifest.json", "README.md"} <= set(names) and "README.md" in names
    assert "models-branch" in subprocess.run(["git", "-C", str(work), "worktree", "list"], check=True, capture_output=True, text=True).stdout
    # the same bundle again: nothing to commit; a newer one: a second commit on the branch
    assert bd.publish(out, repo=work, remote="origin", branch="models", worktree="models-branch", push=True, min_routes=1, require_weekend_bands=False)["committed"] is False
    (tmp_path / "again").mkdir()
    out2, m2, _ = _build(static, tmp_path / "again", monkeypatch, when=datetime(2026, 11, 1, 12, 0, tzinfo=NY_TZ))
    rep = bd.publish(out2, repo=work, remote="origin", branch="models", worktree="models-branch", push=True, min_routes=1, require_weekend_bands=False)
    assert rep["committed"] and rep["version"] == m2["version"]
    n = subprocess.run(["git", "-C", str(bare), "rev-list", "--count", "models"], check=True, capture_output=True, text=True).stdout.strip()
    assert n == "2"
    # the main branch is untouched
    assert subprocess.run(["git", "-C", str(bare), "ls-tree", "--name-only", "main"], check=True, capture_output=True, text=True).stdout.split() == ["README.md"]


def _write_synthetic_bundle(d: Path, *, routes: int = 22, include_weekend: bool = True, p90_hold: float = 900.0,
                            mae: float = 55.0, cov: float = 0.80, built_ts: float = 1_790_000_000.0,
                            extra_files: dict[str, bytes] | None = None) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    carry_tbl = {"slope": [0.95] * 20, "intercept": [2.0] * 20, "resid_std": [40.0] * 20, "p10_off": [-45.0] * 20, "p90_off": [60.0] * 20, "n": [500] * 20}
    by_route = {f"R{i}": carry_tbl for i in range(routes)}
    by_band = {"am_peak": carry_tbl, "midday": carry_tbl}
    if include_weekend:
        by_band["weekend_day"] = carry_tbl
    client = {
        "version": 4,
        "generated_at": "2026-10-31T12:00:00-04:00",
        "eta_calibration": {"horizons": [0, 120, 300, 600, 1200, 2400, 3600], "n": 5000, "all": [{"n": 500, "bias": 5.0, "p10": -30.0, "p90": 45.0}] * 6, "by_route": {}},
        "hold_survival": {"elapsed": [150, 240, 360, 600, 900, 1800], "n": [100] * 6, "expected": [250.0] * 6, "p50": [180.0] * 6, "p90": [p90_hold] * 6, "clears_2min": [0.4] * 6, "n_holds": 100},
        "lateness_carry": {"max_k": 20, "all": carry_tbl, "by_route": by_route, "by_band": by_band, "by_route_band": {}, "n": 50000},
        "segment_excess": {"n": 1000, "by_route": {"R0": {"S1>S2": 12.0}}, "by_route_band": {}},
        "blend_rho": 0.85,
    }
    card = {"status": "ok", "trained_at": built_ts, "n_train": 100000, "evaluation": {"mae_model": mae, "mae_schedule": 90.0, "coverage_p10_p90": cov}}
    (d / "client_model.json").write_text(json.dumps(client))
    (d / "arrival.card.json").write_text(json.dumps(card))
    for name, raw in (extra_files or {}).items():
        (d / name).write_bytes(raw)
    files = {}
    for p in sorted(d.iterdir()):
        if p.is_file() and (p.suffix == ".json" or p.name.endswith(".json.gz")):
            files[p.name] = {"sha256": bd.sha256(p), "bytes": p.stat().st_size}
    manifest = {"version": "20261031-1200", "built_at": "2026-10-31T12:00:00-04:00", "built_ts": built_ts, "files": files, "models": {}}
    (d / bd.MANIFEST).write_text(json.dumps(manifest))
    return d


def test_private_findings_scans_full_arrays_and_gzipped_json(tmp_path):
    import gzip
    d = tmp_path / "b"; d.mkdir()
    # Put private key at index 75 (past the old [:50] truncation)
    items = [{"ok": i} for i in range(80)]
    items[75] = {"note": "from rider trace"}
    (d / "arr.json").write_text(json.dumps({"items": items}))
    found = bd.private_findings(d)
    assert any("text at /items[75]/note" in f for f in found)
    (d / "arr.json").unlink()
    # Also scan .json.gz files
    (d / "gbdt.json.gz").write_bytes(gzip.compress(json.dumps({"trees": [{"ok": 1}] * 60 + [{"legs": []}]}).encode()))
    found_gz = bd.private_findings(d)
    assert any("gbdt.json.gz: key /trees[60]/legs" in f for f in found_gz)
    # Clean .json.gz passes
    (d / "gbdt.json.gz").write_bytes(gzip.compress(json.dumps({"version": 1, "trees": []}).encode()))
    assert bd.private_findings(d) == []


def test_gate_enforces_routes_bands_hold_bounds_regression_and_protects_install(tmp_path):
    good = _write_synthetic_bundle(tmp_path / "good")
    ok, fails = bd.gate(good)
    assert ok and fails == []

    # Degraded routes (< 20)
    few = _write_synthetic_bundle(tmp_path / "few", routes=5)
    ok_f, fails_f = bd.gate(few)
    assert not ok_f and any("routes_carry" in x for x in fails_f)
    # install() refuses to overwrite a healthy client_model.json with a degraded bundle
    site = tmp_path / "site_data"; site.mkdir()
    healthy_cm = json.dumps({"healthy": True, "lateness_carry": {"by_route": {f"R{i}": {} for i in range(25)}}})
    (site / "client_model.json").write_text(healthy_cm)
    rep = bd.install(few, site, now=1_790_000_100.0)
    assert rep["installed"] is False and rep["reason"] == "gate_failed"
    assert (site / "client_model.json").read_text() == healthy_cm
    # publish() also refuses degraded bundle
    with pytest.raises(SystemExit, match="release gate"):
        bd.publish(few, repo=tmp_path, push=False)

    # Missing weekend bands
    no_wknd = _write_synthetic_bundle(tmp_path / "no_wknd", include_weekend=False)
    ok_w, fails_w = bd.gate(no_wknd)
    assert not ok_w and any("weekend" in x for x in fails_w)

    # Unbounded hold_survival p90 >= 3600
    bad_hold = _write_synthetic_bundle(tmp_path / "bad_hold", p90_hold=4200.0)
    ok_h, fails_h = bd.gate(bad_hold)
    assert not ok_h and any("hold_survival" in x for x in fails_h)

    # Held-out MAE regression > 5% vs prev_bundle_dir
    reg_mae = _write_synthetic_bundle(tmp_path / "reg_mae", mae=62.0)
    ok_r, fails_r = bd.gate(reg_mae, prev_bundle_dir=good)
    assert not ok_r and any("mae_model regressed" in x for x in fails_r)
    # Within 5% passes
    ok_small, fails_small = bd.gate(_write_synthetic_bundle(tmp_path / "small_delta", mae=56.5), prev_bundle_dir=good)
    assert ok_small and fails_small == []

    # Coverage out of bounds
    bad_cov = _write_synthetic_bundle(tmp_path / "bad_cov", cov=0.55)
    ok_c, fails_c = bd.gate(bad_cov)
    assert not ok_c and any("coverage_p10_p90" in x for x in fails_c)


def test_multipick_gtfs_cloud_source_no_row_mixing_and_optional_gbdt(static, tmp_path, monkeypatch):
    import os
    from mta_delay_insights import lake as lk, synthetic
    from mta_delay_insights.lake import ARCHIVE, CLOUD, MAC, Lake
    from pipeline.gtfs import GTFSCache

    lake, sim, _, _, days, _ = make_lake(static, tmp_path, monkeypatch)
    # Build two non-overlapping GTFS picks in a cache dir: pick1 covers days[0..2], pick2 covers days[3..4]
    gtfs_cache_dir = tmp_path / "gtfs_cache"; gtfs_cache_dir.mkdir()
    import zipfile
    def _make_pick_zip(name: str, s, e):
        d = tmp_path / f"gtfs_{name}"
        synthetic.build_mini_gtfs(d, s, e)
        zp = gtfs_cache_dir / f"{name}.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            for p in d.glob("*.txt"):
                zf.write(p, p.name)
        return zp
    _make_pick_zip("pick1", days[0], days[2])
    _make_pick_zip("pick2", days[3], days[-1] + timedelta(days=1))
    cache = GTFSCache(gtfs_cache_dir)

    # Inject overlapping MAC rows on archive day[0] with synthetic overnight trip keys AND CLOUD rows on collector day[3]
    arch0 = lake.read("arrivals", days[0], ARCHIVE)
    dup_mac = arch0.head(15).copy()
    dup_mac["trip_key"] = "mac_overnight|" + dup_mac["trip_key"].astype(str)
    dup_mac["source"] = "rt_dropoff"
    lake.write("arrivals", days[0], MAC, dup_mac, merge=False)

    coll3 = lake.read("arrivals", days[3], MAC)
    cloud3 = coll3.head(10).copy()
    cloud3["trip_key"] = "cloud_only|" + cloud3["trip_key"].astype(str)
    cloud3["source"] = "rt_dropoff"
    lake.write("arrivals", days[3], CLOUD, cloud3, merge=False)

    # Verify day-level selection: day[0] uses ONLY archive (no mac_overnight mixed in), day[3] includes CLOUD
    carry_df, eta_df, stats = bd._load_day_level_arrivals(lake, days[0], days[-1])
    assert not carry_df["trip_key"].str.startswith("mac_overnight|").any(), "never mix collector rows into an archive day"
    assert carry_df["trip_key"].str.startswith("cloud_only|").any(), "CLOUD source must be included on collector days"
    assert eta_df["trip_key"].str.startswith("cloud_only|").any()
    assert stats["archive_days"] == 3 and stats["collector_days"] >= 2

    # Optional Tier 2 compact GBDT + smart defaults preferring data/models_lake
    gbdt_payload = {"version": 1, "format": "vector_leaf_gbdt_q16", "features": ["k"], "quantiles": [0.1, 0.5, 0.9],
                    "base_score": [0.0, 0.0, 0.0], "leaf_scale": 0.05, "cqr_by_k": {}, "cqr_global": [0.0, 0.0],
                    "trees": [{"f": [-1], "t": [0.0], "l": [0], "r": [-1], "d": [0], "w": [0, 0, 0]}]}
    (tmp_path / "client_gbdt.json").write_text(json.dumps(gbdt_payload))
    (tmp_path / "card.json").write_text(json.dumps({"status": "ok", "n_train": 100, "evaluation": {"mae_model": 50.0, "coverage_p10_p90": 0.8}}))
    (tmp_path / "delay.json").write_text(json.dumps({"generated_at": 1.0, "lifetime": {"all": {"survival": [1.0]}}}))

    out = tmp_path / "bundle_mp"
    m = bd.build(lake, cache, out, days=10, carry_rows=50_000, now=datetime(2026, 10, 31, 12, 0, tzinfo=NY_TZ),
                 delay_model=tmp_path / "delay.json", arrival_card=tmp_path / "card.json")
    assert cache.loaded_count == 2, "both GTFS picks must have been loaded across the pick boundary"
    cm_out = json.loads((out / "client_model.json").read_text())
    assert cm_out["fitted_on"]["multi_pick_gtfs"] is True
    assert cm_out["lateness_carry"]["n"] > 0 and "segment_excess" in cm_out
    assert {"client_gbdt.json", "client_gbdt.json.gz"} <= set(m["files"])
    assert (out / "client_gbdt.json").exists() and (out / "client_gbdt.json.gz").exists()
    assert bd.gate(out, min_routes=1, require_weekend_bands=False) == (True, [])

    # Default resolvers prefer data/models_lake when newer than data/
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "models_lake").mkdir(parents=True)
    p_root = tmp_path / "data" / "arrival.card.json"
    p_lake = tmp_path / "data" / "models_lake" / "arrival.card.json"
    p_root.write_text("{}")
    p_lake.write_text("{}")
    os.utime(p_root, (1000, 1000))
    os.utime(p_lake, (2000, 2000))
    assert bd.default_arrival_card() == Path("data/models_lake/arrival.card.json")
    os.utime(p_root, (3000, 3000))
    assert bd.default_arrival_card() == Path("data/arrival.card.json")
    (tmp_path / "data" / "models_lake" / "delay_model.json").write_text("{}")
    assert bd.default_delay_model() == Path("data/models_lake/delay_model.json")
