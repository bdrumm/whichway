"""End-to-end build from a data directory laid out like the data branch, including backfilled network history."""
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from mta_delay_insights import config, synthetic
from mta_delay_insights.sources.gtfs_static import NY_TZ, service_midnight
from pipeline import build_site, lib
from tests.conftest import START

GC = {"id": "grand-central-n", "station": "Grand Central", "direction": "N", "routes": ["6", "4"], "label": "GC"}
USQ = {"id": "union-sq-n", "station": "14 St-Union Sq", "direction": "N", "routes": ["6"], "label": "USQ"}
JOURNEY = {"id": "usq-59", "label": "Union Sq to 59 St", "legs": [
    {"from": {"station": "14 St-Union Sq", "direction": "N", "routes": ["6"]}, "to": {"station": "Grand Central", "direction": "N", "routes": ["6"]}},
    {"transfer_min": 1, "from": {"station": "Grand Central", "direction": "N", "routes": ["4"]}, "to": {"station": "59 St", "direction": "N", "routes": ["4"]}}]}


def make_branch_dir(static, data_dir: Path, targets_list=(GC,)) -> tuple[Path, Path, list[str]]:
    """A synthetic nine-day corridor in the branch layout: six "backfilled" days at every stop (arrivals_all/ plus the
    backfill manifest), the last three days at the stops of interest (arrivals/), alerts, weather, one collect run.
    Returns (data dir, targets.json path, the backfilled days)."""
    sc = synthetic.Scenario("t", START, START + timedelta(days=3), START + timedelta(days=9),
                            issues=list(synthetic.SCENARIOS["mixed"]), directions=("N", "S"))
    sim = synthetic.simulate(static, sc)
    data_dir.mkdir(parents=True, exist_ok=True)
    targets = {"targets": list(targets_list), "journeys": [JOURNEY], "collect": {"all_stops": True}, "upstream_stops": 6, "route_share_of_entries": 0.5}
    targets_path = data_dir.parent / f"targets_{data_dir.name}.json"
    targets_path.write_text(json.dumps(targets))
    stops, _, _ = lib.stops_and_feeds(static, targets)
    arr = sim.arrivals
    cut = service_midnight(START + timedelta(days=6)).timestamp()
    net = arr[arr["arrival_ts"] < cut].copy(); net["source"] = "subwaydata"; net["train_id"] = "06 0000  BBR/PEL"
    lib.save_network_arrivals(data_dir, net)
    days = sorted({d.isoformat() for d in pd.to_datetime(net["arrival_ts"], unit="s", utc=True).dt.tz_convert("America/New_York").dt.date})
    (data_dir / "arrivals_all" / "backfill_manifest.json").write_text(json.dumps({"days": {d: {"rows": 1} for d in days}}))
    own = arr[(arr["arrival_ts"] >= cut) & arr["stop_id"].isin(stops)]
    lib.save_arrivals(data_dir, own)
    lib.save_alerts(data_dir, sim.alerts, time.time())
    lib.save_context(data_dir, "weather_daily", sim.weather_daily)
    lib.append_run(data_dir, {"kind": "collect", "iso": "x", "polls": 10, "arrivals": 10, "errors": 0, "per_feed": [{"feed": "1234567S", "first_ts": cut, "last_ts": cut + 3000}]})
    return data_dir, targets_path, days


def build_args(data_dir: Path, targets_path: Path, gtfs, out: Path, **extra):
    """An argparse-like namespace for ``build_from_data`` (the attributes ``main`` would set, plus ``extra``)."""
    base = {"data_dir": str(data_dir), "targets": str(targets_path), "gtfs": str(gtfs), "site_src": str(lib.ROOT / "site"), "out": str(out), "no_feeds": True}
    return type("Args", (), {**base, **extra})


def test_build_from_data_with_backfill(static, mini_gtfs_dir, tmp_path):
    data_dir, targets_path, days = make_branch_dir(static, tmp_path / "data-branch")
    index = build_site.build_from_data(build_args(data_dir, targets_path, mini_gtfs_dir, tmp_path / "site"))
    out = tmp_path / "site" / "data"
    assert (out / "index.json").exists() and index["targets"]
    st = json.loads((out / "status.json").read_text())
    assert st["datasets"]["network_arrivals"] > 10000 and st["datasets"]["backfill_days"] == len(days)
    # the backfilled days count as full coverage and feed the station report (baseline exists)
    rep = json.loads((out / "reports" / "grand-central-n.json").read_text())
    assert rep["arrival_count"] > 1000
    routes = json.loads((out / "routes.json").read_text())
    assert routes["routes"] and routes["routes"][0]["status"] in ("ok", "collecting")   # the route window is relative to wall-clock time
    sc = json.loads((out / "scorecard.json").read_text()); assert len(sc["rows"]) >= 2
    lines = json.loads((out / "index.json").read_text())["lines_view"]; assert any(l["route"] == "6" for l in lines)
    card = json.loads((out / "models" / "arrival.card.json").read_text()); assert card["status"] in ("ok", "insufficient_data")
    tr = json.loads((out / "train_runs.json").read_text()); assert tr["n_pairs"] > 20
    assert (out / "digest.md").exists() and (out / "climatology.json").exists()
    cs = json.loads((out / "client_schedule.json").read_text())
    assert cs["targets"]["grand-central-n"]["stop_id"] == "631N" and cs["constants"]["hold_sec"] > 0 and cs["feeds"]
    # without --api-base nothing about the engine is published, and the MTA alerts feed keeps its key
    assert not any(k in cs for k in ("api_base", "live_url", "assessed_alerts_url", "reports_base", "stations_catalog"))
    assert cs["alerts_url"] == config.rt_feed_url("subway_alerts_json")
    assert not any(k in index for k in ("api_base", "live_url"))


def _tree(d: Path) -> dict[str, dict]:
    return {p.relative_to(d).as_posix(): json.loads(p.read_text()) for p in sorted(d.rglob("*.json"))}


def test_parallel_build_equals_serial_and_publishes_the_api(static, mini_gtfs_dir, tmp_path):
    """``--jobs 2`` (worker processes over a snapshot of the store) writes the very same reports and models as the
    serial build; ``--api-base`` adds the engine's endpoints to index.json and client_schedule.json without touching
    ``alerts_url``; ``--skip-learned`` leaves a stub card that a bundle's card then replaces in the index."""
    data_dir, targets_path, _ = make_branch_dir(static, tmp_path / "data-branch", (GC, USQ))
    now = datetime.combine(START + timedelta(days=10), datetime.min.time(), NY_TZ)      # pinned: the two builds must agree to the second
    serial = build_site.build_from_data(build_args(data_dir, targets_path, mini_gtfs_dir, tmp_path / "s1", skip_learned=True, jobs=1,
                                                   api_base="https://whichway-engine.example.workers.dev", now=now))
    parallel = build_site.build_from_data(build_args(data_dir, targets_path, mini_gtfs_dir, tmp_path / "s2", skip_learned=True, jobs=2, now=now))
    out1, out2 = tmp_path / "s1" / "data", tmp_path / "s2" / "data"
    assert [t["id"] for t in serial["targets"]] == ["grand-central-n", "union-sq-n"] == [t["id"] for t in parallel["targets"]]
    assert all(t["status"] == "ok" for t in serial["targets"])
    assert _tree(out1 / "reports") == _tree(out2 / "reports"), "the parallel reports differ from the serial ones"
    assert _tree(out1 / "models") == _tree(out2 / "models"), "the parallel models differ from the serial ones"
    assert serial["targets"] == parallel["targets"] and serial["models"] == parallel["models"]
    st1, st2 = json.loads((out1 / "status.json").read_text()), json.loads((out2 / "status.json").read_text())
    assert st1["jobs"] == 1 and st2["jobs"] == 2 and st1["learned_skipped"]
    assert st1["gtfs"]["covers_service_date"] is True and st1["gtfs"]["service_date"] == (START + timedelta(days=9)).isoformat(), "00:00 minus 3 h"
    assert st1["arrivals_total"] == st2["arrivals_total"] and st1["datasets"]["coverage_source"] == "backfill"
    # the engine's endpoints, only when asked for; the MTA alerts feed under alerts_url either way
    want = {"api_base": "https://whichway-engine.example.workers.dev/", "live_url": "https://whichway-engine.example.workers.dev/data/live.json",
            "assessed_alerts_url": "https://whichway-engine.example.workers.dev/data/alerts.json",
            "reports_base": "https://whichway-engine.example.workers.dev/data/reports/", "stations_catalog": "https://whichway-engine.example.workers.dev/data/stations.json"}
    cs1, cs2 = json.loads((out1 / "client_schedule.json").read_text()), json.loads((out2 / "client_schedule.json").read_text())
    assert {k: serial[k] for k in want} == want and {k: cs1[k] for k in want} == want
    assert not any(k in parallel for k in want) and not any(k in cs2 for k in want)
    assert cs1["alerts_url"] == cs2["alerts_url"] == config.rt_feed_url("subway_alerts_json")
    # --skip-learned: a stub card, and the index says so until a bundle installs a real card
    card = json.loads((out1 / "models" / "arrival.card.json").read_text())
    assert card["status"] == "skipped" and serial["learned_model"]["status"] == "skipped"
    (out1 / "models" / "arrival.card.json").write_text(json.dumps({"status": "ok", "n_train": 1200, "trained_at": "x", "evaluation": {"mae_model": 42.5, "mae_schedule": 60.0}}))
    lm = build_site.refresh_learned_index(out1)
    assert lm["status"] == "ok" and lm["mae_model"] == 42.5 and json.loads((out1 / "index.json").read_text())["learned_model"]["n_train"] == 1200
    assert "live_url" in json.loads((out1 / "index.json").read_text()), "the refresh keeps the rest of the index"


def test_client_schedule_export(static, tmp_path):
    from pipeline.client_export import export_client_schedule
    from mta_delay_insights.sources.gtfs_static import NY_TZ
    targets = {"targets": [{"id": "gc", "station": "Grand Central", "direction": "N", "routes": ["6", "4"]}], "upstream_stops": 3}
    _, feeds, resolved = lib.stops_and_feeds(static, targets)
    now = datetime.combine(START + timedelta(days=2), datetime.min.time(), tzinfo=NY_TZ) + timedelta(hours=9)
    cs = export_client_schedule(static, resolved, [], tmp_path, now, feeds)
    tgt = cs["targets"]["gc"]
    assert tgt["stop_id"] == "631N" and len(tgt["sched"]) > 50 and all(len(x) == 3 for x in tgt["sched"])
    assert tgt["sched"] == sorted(tgt["sched"], key=lambda x: x[2]) and {x[1] for x in tgt["sched"]} == {"6", "4"}
    ln = cs["lines"]["6_N"]
    assert ln["stops"] and len(ln["run_sec"]) == len(ln["stops"]) - 1 and all(r is None or r > 0 for r in ln["run_sec"])
    assert len(ln["dist_m"]) == len(ln["stops"]) - 1 and all(d and 200 < d < 3000 for d in ln["dist_m"]), "segment lengths from the stop coordinates"
    assert (tmp_path / "client_schedule.json").exists()
    # geometry for map views: coordinates per canonical stop, the simplified track when the feed has shapes
    from pipeline.client_export import export_client_geometry
    geo = export_client_geometry(static, list(cs["lines"].keys()), tmp_path, now)
    assert set(geo["lines"]) == set(cs["lines"]) and (tmp_path / "client_geometry.json").exists()
    for k, g in geo["lines"].items():
        assert len(g["coords"]) == len(cs["lines"][k]["stops"]) and all(c is None or (len(c) == 2 and 40 < c[0] < 41.5) for c in g["coords"])
        assert isinstance(g["shape"], list)
    cl = json.loads((tmp_path / "client_lines.json").read_text())
    ls = cl["lines"]["6_N"]
    assert len(ls) > 50 and all(len(x) == 3 and 0 <= x[1] < len(ln["stops"]) for x in ls) and ls == sorted(ls, key=lambda x: x[2])
    assert cs["route_feeds"]["6"] == "1234567S" and cs["target_feeds"]
    # transfers: the 6 and the 4 share Grand Central (same stop id in the mini corridor): the same platform, or the one
    # across it, so no walk is booked whatever transfers.txt says (its figure is a station-wide allowance).
    # Both 4_N and 6_N stay in tx["631N"] so riders arriving on 4 can transfer to 6 (callers filter out origin route);
    # a single-route stop like 632N still has no self-transfer onto 6.
    tx = cs["transfers"]
    assert {o["line"] for o in tx["631N"]} >= {"4_N", "6_N"} and all(o["stop"] == "631N" and o["min_sec"] == 0 for o in tx["631N"] if o["line"] in ("4_N", "6_N"))
    assert all(o["line"].split("_")[0] != "6" for o in tx.get("632N", [])), "single-route stop has no self-transfer onto the same route"
    # the engine's endpoints go in beside the feed URLs when a base is given; alerts_url still means the MTA feed
    cs2 = export_client_schedule(static, resolved, [], tmp_path, now, feeds, api_base="https://engine.example")
    assert cs2["api_base"] == "https://engine.example/" and cs2["live_url"] == "https://engine.example/data/live.json"
    assert cs2["alerts_url"] == cs["alerts_url"] == config.rt_feed_url("subway_alerts_json") and "api_base" not in cs


def test_build_from_data_with_bundle_dir_upfront_and_age_thresholds(static, mini_gtfs_dir, tmp_path):
    from tests.test_bundle import _write_synthetic_bundle

    data_dir, targets_path, _ = make_branch_dir(static, tmp_path / "data-branch")
    now = datetime.combine(START + timedelta(days=10), datetime.min.time(), NY_TZ)
    # Bundle 10 days old -> installed upfront with age_status="warn"
    bdir = _write_synthetic_bundle(tmp_path / "models-branch", built_ts=now.timestamp() - 10 * 86400, mae=41.0, cov=0.81)
    idx = build_site.build_from_data(build_args(
        data_dir, targets_path, mini_gtfs_dir, tmp_path / "site_warn",
        skip_learned=True, now=now, bundle_dir=str(bdir),
    ))
    out = tmp_path / "site_warn" / "data"
    st = json.loads((out / "status.json").read_text())
    assert st["bundle"]["installed"] is True and st["bundle"]["age_status"] == "warn"
    assert st["bundle"]["warn_days"] == 7.0 and st["bundle"]["critical_days"] == 21.0
    assert st["datasets"]["client_model"]["routes_carry"] == 22
    assert idx["learned_model"]["status"] == "ok" and idx["learned_model"]["mae_model"] == 41.0
    dig = json.loads((out / "digest.json").read_text())
    assert any(it["kind"] == "model" and "41 s" in it["text"] for it in dig["items"])

    # Bundle 24 days old -> installed upfront with age_status="critical"
    bdir_crit = _write_synthetic_bundle(tmp_path / "models-crit", built_ts=now.timestamp() - 24 * 86400, mae=41.0, cov=0.81)
    build_site.build_from_data(build_args(
        data_dir, targets_path, mini_gtfs_dir, tmp_path / "site_crit",
        skip_learned=True, now=now, bundle_dir=str(bdir_crit),
    ))
    st_crit = json.loads((tmp_path / "site_crit" / "data" / "status.json").read_text())
    assert st_crit["bundle"]["installed"] is True and st_crit["bundle"]["age_status"] == "critical" and st_crit["bundle"]["warning"]
