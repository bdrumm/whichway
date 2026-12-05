"""The nightly all-stations job (pipeline/stations.py) on the synthetic 28-platform corridor as one shard: sharding,
the shard store, reports and models per platform, the catalog, and the site's station resolver (site/stations.js)."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from mta_delay_insights import config, synthetic
from mta_delay_insights.analysis.engine import AnalysisRequest, analyze_station
from mta_delay_insights.collect.dwells import HOLD_SEC
from mta_delay_insights.sources.gtfs_static import NY_TZ
from mta_delay_insights.storage.db import DWELL_COLUMNS, Store
from pipeline import lib, stations
from tests.conftest import START

ROOT = Path(__file__).resolve().parents[1]
DAYS = 9
CORRIDOR = [c[0] for c in synthetic.CORRIDOR]
PLATFORMS = sorted(f"{p}{d}" for p in CORRIDOR for d in ("N", "S"))
# 68 St-Hunter College sits among the first six platforms by id, so a limited run still covers the featured one
TARGETS = {"targets": [{"id": "hunter-n", "station": "68 St-Hunter College", "direction": "N", "routes": ["6"], "label": "Hunter, uptown 6"}],
           "upstream_stops": 6, "route_share_of_entries": 0.5}
COMPLEX = {p: ("610" if p in ("631", "630") else p) for p in CORRIDOR}   # Grand Central and 51 St share a complex


def _synthetic_dwells(arr: pd.DataFrame, seed: int = 3) -> pd.DataFrame:
    """A dwell per arrival (30-ish seconds), with morning holds at 68 St and 28 St northbound."""
    rng = np.random.default_rng(seed)
    d = arr[["trip_key", "route_id", "direction", "stop_id", "arrival_ts"]].copy()
    dwell = rng.normal(35, 8, len(d)).clip(10, 120)
    hour = pd.to_datetime(d["arrival_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.hour
    hold = d["stop_id"].isin(["628N", "633N"]) & hour.isin([8, 9]) & (rng.random(len(d)) < 0.3)
    dwell = np.where(hold, rng.uniform(HOLD_SEC + 10, 420, len(d)), dwell)
    d["stopped_from_ts"] = d["arrival_ts"]
    d["stopped_to_ts"] = d["arrival_ts"] + dwell
    d["dwell_sec"] = dwell
    d["polls"] = np.ceil(dwell / 30).astype(int)
    return d.reindex(columns=DWELL_COLUMNS)


@pytest.fixture(scope="module")
def corridor(static, mini_gtfs_dir, tmp_path_factory):
    """A data directory in the branch layout: arrivals_all/ and dwells_all/ at every corridor stop, alerts, context."""
    sc = synthetic.Scenario("t", START, START + timedelta(days=4), START + timedelta(days=DAYS),
                            issues=list(synthetic.SCENARIOS["mixed"]), directions=("N", "S"))
    sim = synthetic.simulate(static, sc)
    data_dir = tmp_path_factory.mktemp("stations") / "mirror"
    data_dir.mkdir()
    lib.save_network_arrivals(data_dir, sim.arrivals)
    lib._save_daily(data_dir, "dwells_all", _synthetic_dwells(sim.arrivals), DWELL_COLUMNS, "stopped_from_ts", ["trip_key", "stop_id"])
    lib.save_alerts(data_dir, sim.alerts, time.time())
    lib.save_context(data_dir, "weather_daily", sim.weather_daily)
    lib.save_context(data_dir, "stations", pd.DataFrame([{"gtfs_stop_id": p, "complex_id": c, "stop_name": static.stop_name(p)} for p, c in COMPLEX.items()]))
    rp = sim.ridership_profile
    lib.save_context(data_dir, "ridership_profile_complex", pd.concat([rp.assign(station_complex_id=c) for c in sorted(set(COMPLEX.values()))], ignore_index=True))
    now = datetime.combine(START + timedelta(days=DAYS), datetime.min.time(), NY_TZ)
    return {"data_dir": data_dir, "sim": sim, "now": now, "service_date": stations.service_date_at(now)}


@pytest.fixture(scope="module")
def shard_run(corridor, mini_gtfs_dir, tmp_path_factory):
    out = tmp_path_factory.mktemp("stations") / "out"
    summary = stations.run_shard(corridor["data_dir"], mini_gtfs_dir, "456", out, jobs=2, bootstrap=200, limit=6, now=corridor["now"])
    return {"out": out, "summary": summary}


def test_shard_platforms_are_the_corridor(static, corridor):
    sd = corridor["service_date"]
    plats = stations.shard_platforms(static, "456", sd)
    assert [p["stop_id"] for p in plats] == PLATFORMS
    by_id = {p["stop_id"]: p for p in plats}
    assert set(by_id["631N"]["routes"]) == {"6", "4"} and by_id["631N"]["primary"] in ("6", "4") and by_id["628N"]["routes"] == ["6"]
    assert by_id["631N"]["parent"] == "631" and by_id["631N"]["direction"] == "N" and by_id["631N"]["station_name"] == "Grand Central-42 St"
    assert by_id["631S"]["label"].endswith("southbound 6/4") or by_id["631S"]["label"].endswith("southbound 4/6")
    assert stations.shard_platforms(static, "123", sd) == [] and stations.shard_platforms(static, "nqrw", sd) == []
    with pytest.raises(KeyError):
        stations.shard_platforms(static, "xyz", sd)
    stops = stations.shard_stops(static, [by_id["631N"]])
    assert "631N" in stops and "632N" in stops and "635N" in stops and "640N" in stops, "upstream locals, the express's previous stop and the terminal"
    assert stations.shard_stops(static, plats) == set(PLATFORMS)


def test_platform_routes_drop_rare_routes(static, corridor):
    pr = stations.platform_routes(static, corridor["service_date"], min_events_per_day=10)
    assert set(pr) == set(PLATFORMS) and pr["629N"][0] in ("6", "4")
    assert stations.platform_routes(static, corridor["service_date"], min_events_per_day=10 ** 6) == {}


def test_rider_share_counts_platforms_per_direction_at_the_complex(static, corridor):
    pr = stations.platform_routes(static, corridor["service_date"])
    plats = {p["stop_id"]: p for p in stations.shard_platforms(static, "456", routes_by_platform=pr)}
    cm = stations.complex_map(lib.load_context(corridor["data_dir"], "stations"))
    assert cm["631"] == "610" and cm["630"] == "610" and cm["635"] == "635"
    assert stations.rider_share(plats["631N"], pr, cm, static) == 0.5 and stations.rider_share(plats["630S"], pr, cm, static) == 0.5
    assert stations.rider_share(plats["635N"], pr, cm, static) == 1.0
    assert stations.rider_share(plats["635N"], pr, {}, static) == 1.0, "no complex table: the GTFS parent stands in"
    big = {p: "one" for p in CORRIDOR}
    assert stations.rider_share(plats["635N"], pr, big, static) == 0.2, "clamped"


def test_exact_station_lookup(static):
    ex = stations._ExactStations(static)
    assert ex.find_stations("631")["stop_id"].tolist() == ["631"]
    assert ex.find_stations("Grand Central")["stop_id"].tolist() == static.find_stations("Grand Central")["stop_id"].tolist()
    assert ex.platform_for("631", "N") == "631N" and ex.stop_name("631N") == static.stop_name("631N")


def test_shard_store_and_coverage(static, corridor, tmp_path):
    store, info = stations.load_shard_store(corridor["data_dir"], {"631N", "632N", "640N"}, days=45, path=tmp_path / "s.sqlite")
    arr = store.arrivals()
    assert set(arr["stop_id"]) == {"631N", "632N", "640N"} and info["arrivals"] == len(arr) > 1000
    assert info["dwell_source"] == "dwells_all" and info["dwells"] > 1000 and set(store.dwells()["stop_id"]) == {"631N", "632N", "640N"}
    assert info["alerts"] > 0 and len(info["arrivals_per_day"]) in (DAYS, DAYS + 1), "late trips spill past midnight into a tenth file"
    assert all(n < stations.FULL_DAY_ROWS for n in info["arrivals_per_day"].values())
    assert stations.coverage_intervals(corridor["data_dir"], info["arrivals_per_day"]) == [], "no full day, no runs: a continuous collector"
    merged_days = stations.coverage_intervals(corridor["data_dir"], info["arrivals_per_day"], full_day_rows=1)
    assert len(merged_days) == 1 and merged_days[0][1] - merged_days[0][0] == len(info["arrivals_per_day"]) * 86400
    one_day = stations.coverage_intervals(corridor["data_dir"], {next(iter(info["arrivals_per_day"])): 1}, full_day_rows=1)
    assert len(one_day) == 1 and one_day[0][1] - one_day[0][0] == 86400
    # overlapping per-feed intervals in runs.json merge into one disjoint span
    runs_dir = tmp_path / "runs_overlap"
    runs_dir.mkdir()
    base_ts = 1_757_400_000.0
    (runs_dir / "runs.json").write_text(json.dumps([
        {"kind": "collect", "per_feed": [{"feed": f"f{i}", "first_ts": base_ts + i, "last_ts": base_ts + 600.0} for i in range(8)]}
    ]))
    assert stations.coverage_intervals(runs_dir, {}) == [(base_ts, base_ts + 600.0)]
    store.close()


def test_run_shard_writes_reports_models_and_summary(static, corridor, shard_run):
    out, s = shard_run["out"], shard_run["summary"]
    assert s["shard"] == "456" and s["n_platforms"] == 6 and s["n_ok"] >= 5 and s["jobs"] == 2 and s["bootstrap"] == 200
    assert json.loads((out / "summary_456.json").read_text())["n_ok"] == s["n_ok"]
    ids = [p["id"] for p in s["platforms"]]
    assert ids == PLATFORMS[:6] and all(p["seconds"] > 0 for p in s["platforms"])
    for p in s["platforms"]:
        rep = json.loads((out / "reports" / f"{p['id']}.json").read_text())
        assert rep["id"] == p["id"] and rep["source"] == "nightly" and rep["generated_at"] == s["generated_at"]
        if p["status"] != "ok":
            continue
        assert rep["status"] == "ok" and rep["target"]["stop_id"] == p["id"] and rep["direction"] == p["id"][-1]
        assert rep["severity"]["label"] == p["severity"]["label"] and rep["verdict"] == p["verdict"]
        assert rep["dwell"] and rep["dwell"]["stop_id"] == p["id"] and rep["dwell"]["median_sec"] > 10 and len(rep["dwell"]["by_hour"]) == 24
        assert rep["route_share_of_entries"] == 1.0 and rep["bootstrap_iterations"] == 200 and rep["coverage_windows"]["mode"] == "split"
        assert rep["arrival_count"] == p["arrival_count"] > 500
        m = json.loads((out / "models" / f"{p['id']}.json").read_text())
        assert m["target_id"] == p["id"] and m["stop_id"] == p["id"] and m["n_arrivals"] > 0 and rep["model"]["n_arrivals"] == m["n_arrivals"]
    hunter = json.loads((out / "reports" / "628N.json").read_text())
    assert hunter["holds"] and hunter["holds"]["stop_id"] == "628N" and hunter["holds"]["n"] > 5 and 8 in hunter["holds"]["worst_hours"] + [9]
    assert hunter["holds"]["median_sec"] >= HOLD_SEC
    assert json.loads((out / "reports" / "627N.json").read_text())["holds"] is None, "no holds injected there"
    assert "NY Open Data: hourly ridership" in hunter["sources_used"] and hunter["impact"]["ridership_source"] != "placeholder_1000_per_hour"


def test_featured_platform_matches_a_direct_analysis(static, corridor, shard_run):
    rep = json.loads((shard_run["out"] / "reports" / "628N.json").read_text())
    store = Store(":memory:")
    store.insert_arrivals(corridor["sim"].arrivals)
    now = corridor["now"]
    arr = store.arrivals("628N", None, now.timestamp(), ["6"])
    assert rep["arrival_count"] == len(arr)
    ws, we, bs, be, cov = stations._windows(arr, now)
    assert cov == rep["coverage_windows"]
    req = AnalysisRequest(station="68 St-Hunter College", direction="N", routes=["6"], window_start=ws, window_end=we, baseline_start=bs, baseline_end=be,
                          defaults=replace(config.DEFAULTS, bootstrap_iterations=200))
    direct = analyze_station(store, static, req, coverage_intervals=[])
    assert direct.target["stop_id"] == "628N"
    assert rep["coverage"]["arrivals_in_window"] == direct.coverage["arrivals_in_window"]
    assert rep["coverage"]["arrivals_in_baseline"] == direct.coverage["arrivals_in_baseline"]
    assert rep["window"] == {"start": ws.isoformat(), "end": we.isoformat()}


def test_catalog_lists_every_platform(static, corridor, shard_run, tmp_path):
    cat = stations.catalog([shard_run["summary"]], static, TARGETS, now=corridor["now"], service_date=corridor["service_date"])
    assert cat["n"] == 28 and cat["n_reported"] == shard_run["summary"]["n_ok"] and set(cat["shards"]) == {"456"}
    by_id = {s["stop_id"]: s for s in cat["stations"]}
    assert list(by_id) == PLATFORMS
    for sid in PLATFORMS[:6]:
        e = by_id[sid]
        if e["status"] == "ok":
            assert e["severity"]["label"] and isinstance(e["severity"]["score"], (int, float)) and e["verdict"]
    assert all(by_id[sid]["status"] == "missing" and by_id[sid]["severity"] is None for sid in PLATFORMS[6:])
    assert by_id["628N"]["featured"] == "hunter-n" and by_id["628S"]["featured"] is None
    assert by_id["631N"]["routes"] and by_id["631N"]["primary"] == by_id["631N"]["routes"][0] and by_id["631N"]["shard"] == "456"
    assert by_id["631N"]["name"] == "Grand Central-42 St" and by_id["631N"]["direction"] == "N"


def test_catalog_cli(static, mini_gtfs_dir, corridor, shard_run, tmp_path):
    (tmp_path / "targets.json").write_text(json.dumps(TARGETS))
    rc = stations.main(["catalog", "--summaries", str(shard_run["out"] / "summary_456.json"), "--gtfs", str(mini_gtfs_dir),
                        "--targets", str(tmp_path / "targets.json"), "--out", str(tmp_path / "stations.json")])
    assert rc == 0
    cat = json.loads((tmp_path / "stations.json").read_text())
    assert cat["n"] == 28 and len(cat["stations"]) == 28 and any(s["featured"] == "hunter-n" for s in cat["stations"])


def test_catalog_merges_existing_on_single_shard_dispatch(static, mini_gtfs_dir, corridor, shard_run, tmp_path):
    """Folding a single-shard summary preserves other shards from --existing instead of wiping them to 'missing'."""
    prev = stations.catalog([shard_run["summary"]], static, TARGETS, now=corridor["now"], service_date=corridor["service_date"])
    prev_path = tmp_path / "prev_stations.json"
    prev_path.write_text(json.dumps(prev))
    # Simulate a single-shard workflow_dispatch for shard 'bdfm' (which does not include the '456' platforms)
    bdfm_summary = {"shard": "bdfm", "generated_at": (corridor["now"] + timedelta(hours=1)).isoformat(),
                    "service_date": corridor["service_date"].isoformat(), "n_platforms": 0, "n_ok": 0,
                    "seconds": 1.0, "seconds_per_platform": 0.0, "platforms": []}
    bdfm_path = tmp_path / "summary_bdfm.json"
    bdfm_path.write_text(json.dumps(bdfm_summary))
    out_path = tmp_path / "merged_stations.json"
    rc = stations.main(["catalog", "--summaries", str(bdfm_path), "--existing", str(prev_path),
                        "--gtfs", str(mini_gtfs_dir), "--out", str(out_path)])
    assert rc == 0
    merged = json.loads(out_path.read_text())
    assert set(merged["shards"]) == {"456", "bdfm"}
    assert merged["n_reported"] == prev["n_reported"] > 0
    by_id = {s["stop_id"]: s for s in merged["stations"]}
    prev_by_id = {s["stop_id"]: s for s in prev["stations"]}
    for sid in PLATFORMS[:6]:
        assert by_id[sid]["status"] == prev_by_id[sid]["status"]
        assert by_id[sid]["verdict"] == prev_by_id[sid]["verdict"]


def test_ridership_profiles_by_complex():
    from pipeline.context import ridership_profiles_by_complex
    ts = pd.date_range("2026-09-07", periods=24 * 14, freq="h")   # two weeks from a Monday
    rows = []
    for cid, base in (("610", 100.0), ("A", 10.0)):
        for t in ts:
            rows.append({"ts": t, "hour": t.hour, "station_complex_id": cid, "station_complex": cid, "ridership": base * (1 + t.hour) * (0.5 if t.dayofweek >= 5 else 1.0), "transfers": 0.0})
    prof = ridership_profiles_by_complex(pd.DataFrame(rows))
    assert list(prof.columns) == ["station_complex_id", "day_type", "hour", "riders_per_hour"]
    assert set(prof["station_complex_id"]) == {"610", "A"} and len(prof) == 2 * 2 * 24
    g = prof[(prof["station_complex_id"] == "610") & (prof["day_type"] == "weekday")].set_index("hour")["riders_per_hour"]
    assert g[8] == pytest.approx(900.0) and prof[(prof["station_complex_id"] == "A") & (prof["day_type"] == "weekend")].set_index("hour")["riders_per_hour"][8] == pytest.approx(45.0)
    assert ridership_profiles_by_complex(pd.DataFrame()).empty


JS_HARNESS = """
import { resolveStation, catalogMeta, groupByLine, searchStations, STOP_ID } from "%s";
const idx = { api_base: "https://api.example/", reports_base: "https://api.example/data/reports/", stations_catalog: "https://api.example/data/stations.json",
  targets: [{ id: "grand-central-n", stop_id: "631N", station_name: "Grand Central-42 St", direction: "N", routes: ["4", "5", "6"], status: "ok" }] };
const DATA = "data/";
const cat = { stations: [
  { stop_id: "631N", name: "Grand Central-42 St", direction: "N", routes: ["4", "5", "6"], primary: "4", featured: "grand-central-n", status: "ok", severity: { score: 12, label: "low" }, verdict: "ok" },
  { stop_id: "631S", name: "Grand Central-42 St", direction: "S", routes: ["6", "4", "5"], primary: "6", featured: null, status: "ok", severity: { score: 40, label: "moderate" }, verdict: "worse" },
  { stop_id: "L08N", name: "Bedford Av", direction: "N", routes: ["L"], primary: "L", featured: null, status: "missing", severity: null, verdict: null },
  { stop_id: "R33N", name: "4 Av-9 St", direction: "N", routes: ["R", "N", "D", "W"], primary: "R", featured: null, status: "ok", severity: { score: 5, label: "none" }, verdict: "fine" } ] };
const out = {
  featured: resolveStation(idx, "grand-central-n", DATA), nightly: resolveStation(idx, "631S", DATA), bad: resolveStation(idx, "nope", DATA), lower: resolveStation(idx, "631s", DATA),
  noApi: resolveStation({ targets: [] }, "L08N", DATA), noCat: resolveStation({ targets: [], api_base: "https://api.example/" }, "L08N", DATA),
  meta: catalogMeta(cat, "631S"), metaMissing: catalogMeta(cat, "ZZ9N"), groups: groupByLine(cat.stations).map(g => [g.route, g.items.map(s => s.stop_id)]),
  search: searchStations(cat.stations, "grand", 10).map(s => s.stop_id), searchRoute: searchStations(cat.stations, "L", 10).map(s => s.stop_id), re: STOP_ID.test("A31N") && !STOP_ID.test("grand-central-n") };
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_station_resolver(tmp_path):
    mod = tmp_path / "stations.mjs"
    shutil.copy(ROOT / "site" / "stations.js", mod)
    (tmp_path / "h.mjs").write_text(JS_HARNESS % mod.as_uri())
    res = json.loads(subprocess.run(["node", str(tmp_path / "h.mjs")], capture_output=True, text=True, check=True).stdout)
    f = res["featured"]
    assert f["kind"] == "featured" and f["reportUrl"] == "data/reports/grand-central-n.json" and f["meta"]["stop_id"] == "631N"
    n = res["nightly"]
    assert n["kind"] == "nightly" and n["reportUrl"] == "https://api.example/data/reports/631S.json" and n["catalogUrl"] == "https://api.example/data/stations.json"
    assert res["bad"] is None and res["lower"] is None and res["re"] is True
    assert res["noApi"]["reportUrl"] == "data/reports/L08N.json" and res["noApi"]["catalogUrl"] == "data/stations.json"
    # only the origin known: the Worker's layout (client_export.api_endpoints puts reports under data/)
    assert res["noCat"]["reportUrl"] == "https://api.example/data/reports/L08N.json" and res["noCat"]["catalogUrl"] == "https://api.example/data/stations.json"
    m = res["meta"]
    assert m["id"] == "631S" and m["stop_id"] == "631S" and m["station_name"] == "Grand Central-42 St" and m["routes"] == ["6", "4", "5"] and m["severity"]["label"] == "moderate"
    assert res["metaMissing"] is None
    groups = dict((r, ids) for r, ids in res["groups"])
    assert groups["4"] == ["631N"] and groups["6"] == ["631S"] and groups["L"] == ["L08N"] and groups["R"] == ["R33N"] and list(groups) == ["4", "6", "L", "R"]
    assert res["search"] == ["631N", "631S"] and res["searchRoute"] == ["L08N"]
