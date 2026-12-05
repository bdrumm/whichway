"""The browser-side decoder/board (site/rt-client.js) must agree with the Python parser and position rules."""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from mta_delay_insights.sources import gtfs_realtime as rt
from mta_delay_insights.sources.gtfs_static import NY_TZ
from mta_delay_insights.realtime.status import live_trains
from pipeline import lib
from pipeline.client_export import export_client_schedule
from tests.test_positions import _snapshot

ROOT = Path(__file__).resolve().parents[1]
HARNESS = """
import { parseFeed, computeBoard, tripSuffix, lineBoard, planJourneys, journeyFeeds, trainProgress, segmentTrips, stationIndex, enumeratePaths, reachableStations, pathTrips, schedHeadwayAt } from "%s";
import { readFileSync } from "node:fs";
const schedule = JSON.parse(readFileSync(process.argv[2], "utf8"));
const lines = JSON.parse(readFileSync(process.argv[2].replace("client_schedule", "client_lines"), "utf8")).lines;
const feeds = {}; for (const [key, path] of Object.entries(JSON.parse(process.argv[3]))) feeds[key] = parseFeed(new Uint8Array(readFileSync(path)));
const now = Number(process.argv[4]);
const board = computeBoard(schedule, feeds, now);
board.line = lineBoard(schedule, lines["6_N"] || [], feeds, "6", "N", now);
board.plan = planJourneys(schedule, feeds, now); board.journey_feeds = journeyFeeds(schedule);
const L6 = schedule.lines["6_N"]; const fi = L6.stops.indexOf("635N"), ti = L6.stops.indexOf("631N");
// a second poll 150 s later in which one in-transit train has arrived: its segment run is timed from the feed timestamps
{ const fd = feeds[Object.keys(feeds)[0]]; const moving = fd.vehicles.find(v => v.status === "IN_TRANSIT_TO" && v.trip.route_id === "6" && L6.stops.indexOf(v.stop_id) > 0);
  if (moving) { const t0 = moving.timestamp; moving.status = "STOPPED_AT"; moving.timestamp = t0 + 150; const lb2 = lineBoard(schedule, lines["6_N"] || [], feeds, "6", "N", now + 150);
    const tr = lb2.trains.find(t => t.trip_id === moving.trip.trip_id); board.speed = { trip: moving.trip.trip_id, run_sec: t0 + 150 - t0, last_run: tr && tr.last_run, first_poll_segment: (board.line.trains.find(t => t.trip_id === moving.trip.trip_id) || {}).segment }; moving.status = "IN_TRANSIT_TO"; moving.timestamp = t0; } }
board.travel = { trips: segmentTrips(board.line, L6, fi, ti, now), progress0: board.line.trains.map(t => trainProgress(t, 0, L6)), progress60: board.line.trains.map(t => trainProgress(t, 60, L6)) };
const index = stationIndex(schedule); const usq = index.stationOf("635N"), s59 = index.stationOf("629N"), gc = index.stationOf("631N");
const paths = enumeratePaths(schedule, index, usq, s59, 8);
const boards = {}; for (const k of Object.keys(schedule.lines)) { const [r, d] = k.split("_"); boards[k] = lineBoard(schedule, lines[k] || [], feeds, r, d, now); }
board.paths = { n_stations: index.stations.size, usq, s59, gc, reach: Object.fromEntries(reachableStations(schedule, index, usq)), paths: paths.map(p => ({ id: p.id, label: p.label, sched_sec: p.sched_sec, legs: p.legs.map(l => ({ keys: l.keys, routes: l.routes, from: l.from, to: l.to, sched_ride_sec: l.sched_ride_sec })), transfer: p.transfer, its: pathTrips(boards, schedule, p, now, 3) })),
  hw6: schedHeadwayAt(schedule, lines, ["6_N"], "635N", now), hw46: schedHeadwayAt(schedule, lines, ["4_N", "6_N"], "631N", now) };
const parsed = Object.fromEntries(Object.entries(feeds).map(([k, f]) => [k, { timestamp: f.timestamp, trips: f.trips.length, vehicles: f.vehicles.length,
  sample: f.trips[0] && { trip_id: f.trips[0].trip.trip_id, route: f.trips[0].trip.route_id, n_stops: f.trips[0].stops.length, first: f.trips[0].stops[0] } }]));
console.log(JSON.stringify({ board, parsed, suffix: tripSuffix("AFA25GEN-1038-Sunday-00_000600_1..S03R") }));
"""


def _run_board(static, tmp_path, hold_sec=0.0):
    sim, now, feeds, held = _snapshot(static, hold_sec=hold_sec)
    targets = {"targets": [{"id": "gc", "station": "Grand Central", "direction": "N", "routes": ["6", "4"]}], "upstream_stops": 3,
               "journeys": [{"id": "usq-59", "label": "Union Sq to 59 St", "legs": [
                   {"from": {"station": "14 St-Union Sq", "direction": "N", "routes": ["6"]}, "to": {"station": "Grand Central", "direction": "N", "routes": ["6"]}},
                   {"transfer_min": 1, "from": {"station": "Grand Central", "direction": "N", "routes": ["4"]}, "to": {"station": "59 St", "direction": "N", "routes": ["4"]}}]}]}
    _, feed_keys, resolved = lib.stops_and_feeds(static, targets)
    from mta_delay_insights.realtime.journey import resolve_journeys
    export_client_schedule(static, resolved, resolve_journeys(static, targets), tmp_path, datetime.fromtimestamp(now, NY_TZ), list(feeds))
    paths = {}
    for k, data in feeds.items():
        (tmp_path / f"{k}.pb").write_bytes(data); paths[k] = str(tmp_path / f"{k}.pb")
    mod = tmp_path / "rt-client.mjs"; shutil.copy(ROOT / "site" / "rt-client.js", mod)
    (tmp_path / "harness.mjs").write_text(HARNESS % mod.as_uri())
    out = subprocess.run(["node", str(tmp_path / "harness.mjs"), str(tmp_path / "client_schedule.json"), json.dumps(paths), str(now)],
                         capture_output=True, text=True, check=True)
    return json.loads(out.stdout), now, feeds, held


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_decoder_matches_python_parser(static, tmp_path):
    res, now, feeds, _ = _run_board(static, tmp_path)
    key, data = next(iter(feeds.items()))
    msg = rt.parse_feed(data)
    tu = rt.trip_updates_frame(msg, key, now); vp = rt.vehicle_positions_frame(msg, key, now)
    p = res["parsed"][key]
    assert p["timestamp"] == msg.header.timestamp
    assert p["trips"] == tu["trip_id"].nunique() and p["vehicles"] == len(vp)
    first = tu[tu["trip_id"] == p["sample"]["trip_id"]].sort_values("arrival_ts")
    assert p["sample"]["n_stops"] == len(first) and p["sample"]["first"]["arrival"] == int(first["arrival_ts"].iloc[0])
    assert res["suffix"] == "000600_1..S03R"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_board_flags_the_held_train_like_the_server(static, tmp_path):
    res, now, feeds, held = _run_board(static, tmp_path, hold_sec=400)
    board = res["board"]
    tgt = board["targets"][0]
    assert tgt["stop_id"] == "631N" and tgt["arrivals"] and tgt["disturbed"]
    assert all(a["sched_ts"] is not None for a in tgt["arrivals"]), "every synthetic trip should match today's schedule"
    row = next(a for a in tgt["arrivals"] if a["trip_id"] == held)
    assert row["position"]["holding"] and row["position"]["since_sec"] >= 400 and row["corroboration"] == "feed_optimistic"
    assert row["hold_eta_ts"] >= row["eta_ts"] + 600
    # same verdicts as the Python side for that train
    server = {t.trip_id: t for t in live_trains(feeds, static, now)}[held]
    assert server.holding and server.corroboration == "feed_optimistic"
    assert abs(row["position"]["position_lateness_sec"] - server.position_lateness_sec) < 120
    assert board["summary"]["holding"] >= 1 and board["summary"]["trips"] > 5
    hw = tgt["per_route"]["6"]["sched_headway_sec"]; assert hw and 120 <= hw <= 1200


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_line_board_places_every_train(static, tmp_path):
    res, now, feeds, held = _run_board(static, tmp_path, hold_sec=400)
    lb = res["board"]["line"]
    assert lb and lb["route"] == "6" and len(lb["stops"]) >= 10
    trains = lb["trains"]
    assert len(trains) >= 5 and all(t["points"] for t in trains)
    assert trains == sorted(trains, key=lambda t: (-t["next_idx"], t["eta_ts"]))     # furthest along first
    with_pos = [t for t in trains if t["position"]]
    assert len(with_pos) >= len(trains) * 0.8 and all(t["position"]["stop_idx"] is not None for t in with_pos)
    assert sum(1 for t in trains if t["lateness_sec"] is not None) >= len(trains) * 0.8, "line schedule should give lateness"
    h = next(t for t in trains if t["trip_id"] == held)
    assert h["position"]["holding"] and h["corroboration"] == "feed_optimistic" and lb["n_holding"] >= 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_planner_chains_legs_from_the_feed(static, tmp_path):
    res, now, feeds, held = _run_board(static, tmp_path, hold_sec=400)
    plan = res["board"]["plan"]
    assert res["board"]["journey_feeds"] == ["1234567S"]
    j = plan["journeys"][0]
    assert j["id"] == "usq-59" and j["options"] and j["best"]
    b = j["best"]
    assert len(b["legs"]) == 2 and b["legs"][0]["route"] == "6" and b["legs"][1]["route"] == "4"
    l1, l2 = b["legs"]
    assert now <= l1["board_ts"] < l1["arrive_ts"] and l1["arrive_ts"] + 60 <= l2["board_ts"] < l2["arrive_ts"] == b["arrive_ts"]
    assert b["total_sec"] == b["arrive_ts"] - now and 300 < b["total_sec"] < 3600
    assert j["options"] == sorted(j["options"], key=lambda o: o["arrive_ts"])
    if any(l["trip_id"] == held for o in j["options"] for l in o["legs"]):
        assert any(l["holding"] for o in j["options"] for l in o["legs"] if l["trip_id"] == held)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_alert_parser_matches_python(tmp_path):
    from mta_delay_insights.sources import alerts as alerts_src
    sample = ROOT / "tests" / "fixtures" / "subway_alerts_sample.json"
    doc = json.loads(sample.read_text())
    df = alerts_src.alerts_frame(doc)
    now = float(df["active_start"].dropna().median()) if df["active_start"].notna().any() else 0.0
    active = alerts_src.alerts_active_at(df, now)
    py_kinds = {}
    for r in active.itertuples(index=False):
        py_kinds[alerts_src.alert_kind(r.alert_type, r.header)] = py_kinds.get(alerts_src.alert_kind(r.alert_type, r.header), 0) + 1
    mod = tmp_path / "rt-client.mjs"; shutil.copy(ROOT / "site" / "rt-client.js", mod)
    (tmp_path / "h.mjs").write_text(f"""
import {{ parseAlerts }} from "{mod.as_uri()}";
import {{ readFileSync }} from "node:fs";
const out = parseAlerts(JSON.parse(readFileSync({json.dumps(str(sample))}, "utf8")), {now});
const kinds = {{}}; for (const a of out) kinds[a.kind] = (kinds[a.kind] || 0) + 1;
console.log(JSON.stringify({{ n: out.length, kinds, first: out[0] }}));
""")
    res = json.loads(subprocess.run(["node", str(tmp_path / "h.mjs")], capture_output=True, text=True, check=True).stdout)
    assert res["n"] == len(active) and res["kinds"] == py_kinds
    assert res["first"]["kind"] == "delay" or not py_kinds.get("delay")
    assert res["first"]["routes"] and res["first"]["header"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_travel_helpers_dead_reckon_and_pick_trips(static, tmp_path):
    res, now, feeds, held = _run_board(static, tmp_path, hold_sec=400)
    tv = res["board"]["travel"]; trains = res["board"]["line"]["trains"]
    trips = tv["trips"]
    assert trips and trips == sorted(trips, key=lambda t: t["board_ts"])
    for t in trips:
        assert t["board_ts"] >= now - 60 and t["arrive_ts"] > t["board_ts"] and t["ride_sec"] == t["arrive_ts"] - t["board_ts"]
        assert t["sched_ride_sec"] and t["ride_vs_sched_sec"] == t["ride_sec"] - t["sched_ride_sec"] and t["stops_to_origin"] >= 1
    p0, p60 = tv["progress0"], tv["progress60"]
    assert len(p0) == len(trains) == len(p60)
    for t, a, b in zip(trains, p0, p60):
        pos = t["position"]
        if pos and pos["status"] == "STOPPED_AT":
            assert a["idx"] == pos["stop_idx"] == b["idx"] and a["state"] in ("stopped", "holding", "terminal")
        elif pos:
            assert pos["stop_idx"] - 1 <= a["idx"] < pos["stop_idx"] and b["idx"] >= a["idx"] and a["state"] in ("moving", "stalled")
        else:
            assert a["state"] == "unknown"
    h = next(t for t in trains if t["trip_id"] == held); ph = next(p for t, p in zip(trains, p0) if t["trip_id"] == held)
    assert ph["state"] == "holding" and ph["since"] >= 400


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_station_graph_paths_and_itineraries(static, tmp_path):
    res, now, feeds, held = _run_board(static, tmp_path, hold_sec=400)
    P = res["board"]["paths"]
    assert P["n_stations"] >= 10 and P["usq"] != P["s59"]
    assert P["reach"][P["s59"]]["how"] == "direct" and P["reach"][P["gc"]]["how"] == "direct" and "6" in P["reach"][P["s59"]]["direct"]
    assert all(isinstance(e["via"], list) for e in P["reach"].values())
    paths = P["paths"]; assert paths and paths == sorted(paths, key=lambda p: p["sched_sec"])
    direct = [p for p in paths if p["transfer"] is None]
    assert direct and set(direct[0]["legs"][0]["routes"]) >= {"4", "6"}, "the 4 and the 6 serve the same stops: merged into one direct option"
    assert all(p["transfer"] is None or p["transfer"]["walk_sec"] > 0 for p in paths)
    assert not any(p["transfer"] and p["legs"][0]["routes"][0] in direct[0]["legs"][0]["routes"] for p in paths), "no change off a line that goes there directly"
    its = direct[0]["its"]; assert its and len(its[0]["legs"]) == 1 and its[0]["board_ts"] >= now - 60 and its[0]["arrive_ts"] > its[0]["board_ts"]
    assert its[0]["sched_ride_sec"] == direct[0]["sched_sec"] and its == sorted(its, key=lambda x: x["arrive_ts"])
    assert P["hw6"] and 120 <= P["hw6"] <= 1200 and P["hw46"] and P["hw46"] < P["hw6"], "two routes at a stop: shorter combined headway"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_speed_from_state_transitions(static, tmp_path):
    res, now, feeds, held = _run_board(static, tmp_path)
    sp = res["board"].get("speed")
    assert sp, "the synthetic snapshot should have a train in transit"
    seg = sp["first_poll_segment"]
    assert seg and seg["dist_m"] > 200 and seg["sched_run_sec"] and 10 < seg["sched_speed_kmh"] < 80 and seg["covered_m"] <= seg["dist_m"]
    lr = sp["last_run"]
    assert lr and lr["run_sec"] == 150 and lr["dist_m"] and abs(lr["speed_kmh"] - lr["dist_m"] / 150 * 3.6) < 1e-6 and lr["sched_speed_kmh"]


def test_client_export_daytime_run_sec_by_band_midnight_rollover_and_shared_platform_transfers(tmp_path):
    """Overnight local trips with more stops must not pollute daytime canonical run_sec; run_sec_by_band covers
    overnight trips; client_lines spans [sd, sd+1]; station_transfers keeps ALL routes on shared platforms."""
    from datetime import date
    import pandas as pd
    from mta_delay_insights.realtime.client_export import export_client_schedule, station_transfers
    from mta_delay_insights.sources.gtfs_static import StaticGTFS

    # Build a minimal GTFS with express route A (daytime 90s/seg, overnight local 300s/seg with an extra trip stop)
    # and shared platform A41N served by A, C, F plus complex-linked R29N served by R.
    gtfs_dir = tmp_path / "gtfs"
    gtfs_dir.mkdir()
    pd.DataFrame([
        {"stop_id": "A40", "stop_name": "High St", "location_type": "1", "parent_station": "", "stop_lat": "40.699", "stop_lon": "-73.990"},
        {"stop_id": "A40N", "stop_name": "High St", "location_type": "0", "parent_station": "A40", "stop_lat": "40.699", "stop_lon": "-73.990"},
        {"stop_id": "A41", "stop_name": "Jay St-MetroTech", "location_type": "1", "parent_station": "", "stop_lat": "40.692", "stop_lon": "-73.987"},
        {"stop_id": "A41N", "stop_name": "Jay St-MetroTech", "location_type": "0", "parent_station": "A41", "stop_lat": "40.692", "stop_lon": "-73.987"},
        {"stop_id": "A42", "stop_name": "Hoyt-Schermerhorn", "location_type": "1", "parent_station": "", "stop_lat": "40.688", "stop_lon": "-73.985"},
        {"stop_id": "A42N", "stop_name": "Hoyt-Schermerhorn", "location_type": "0", "parent_station": "A42", "stop_lat": "40.688", "stop_lon": "-73.985"},
        {"stop_id": "A43", "stop_name": "Lafayette Av", "location_type": "1", "parent_station": "", "stop_lat": "40.686", "stop_lon": "-73.974"},
        {"stop_id": "A43N", "stop_name": "Lafayette Av", "location_type": "0", "parent_station": "A43", "stop_lat": "40.686", "stop_lon": "-73.974"},
        {"stop_id": "R29", "stop_name": "Jay St-MetroTech", "location_type": "1", "parent_station": "", "stop_lat": "40.692", "stop_lon": "-73.986"},
        {"stop_id": "R29N", "stop_name": "Jay St-MetroTech", "location_type": "0", "parent_station": "R29", "stop_lat": "40.692", "stop_lon": "-73.986"},
        {"stop_id": "R28", "stop_name": "Court St", "location_type": "1", "parent_station": "", "stop_lat": "40.694", "stop_lon": "-73.992"},
        {"stop_id": "R28N", "stop_name": "Court St", "location_type": "0", "parent_station": "R28", "stop_lat": "40.694", "stop_lon": "-73.992"},
    ]).to_csv(gtfs_dir / "stops.txt", index=False)
    pd.DataFrame([{"route_id": r} for r in ("A", "C", "F", "R")]).to_csv(gtfs_dir / "routes.txt", index=False)
    pd.DataFrame([{"service_id": "WKD", "monday": "1", "tuesday": "1", "wednesday": "1", "thursday": "1", "friday": "1",
                   "saturday": "1", "sunday": "1", "start_date": "20260101", "end_date": "20261231"}]).to_csv(gtfs_dir / "calendar.txt", index=False)
    pd.DataFrame([{"from_stop_id": "A41", "to_stop_id": "R29", "transfer_type": "2", "min_transfer_time": "180"}]).to_csv(gtfs_dir / "transfers.txt", index=False)

    trips, st_rows = [], []
    # 5 daytime express A trips (A42N -> A41N -> A40N, 90s per hop)
    for k in range(5):
        tid = f"WKD_08{k:02d}00_A..N01R"
        trips.append({"trip_id": tid, "route_id": "A", "service_id": "WKD", "direction_id": "0"})
        base = 8 * 3600 + k * 600
        for seq_i, sid in enumerate(["A42N", "A41N", "A40N"]):
            t = base + seq_i * 90
            hh, mm, ss = t // 3600, (t % 3600) // 60, t % 60
            ts = f"{hh:02d}:{mm:02d}:{ss:02d}"
            st_rows.append({"trip_id": tid, "stop_id": sid, "stop_sequence": str(seq_i + 1), "arrival_time": ts, "departure_time": ts})
    # 2 overnight local A trips that take 300s between A42N->A41N and A41N->A40N (plus start earlier at A43N so they have MORE stops!)
    for k in range(2):
        tid = f"WKD_02{k:02d}00_A..N02R"
        trips.append({"trip_id": tid, "route_id": "A", "service_id": "WKD", "direction_id": "0"})
        base = 2 * 3600 + k * 1200
        for seq_i, sid in enumerate(["A43N", "A42N", "A41N", "A40N"]):
            t = base + seq_i * 300
            hh, mm, ss = t // 3600, (t % 3600) // 60, t % 60
            ts = f"{hh:02d}:{mm:02d}:{ss:02d}"
            st_rows.append({"trip_id": tid, "stop_id": sid, "stop_sequence": str(seq_i + 1), "arrival_time": ts, "departure_time": ts})
    # C, F, R trips so A41N is shared by A, C, F and linked to R29N
    for r, stops_seq in [("C", ["A42N", "A41N", "A40N"]), ("F", ["A42N", "A41N", "A40N"]), ("R", ["R29N", "R28N"])]:
        tid = f"WKD_080000_{r}..N01R"
        trips.append({"trip_id": tid, "route_id": r, "service_id": "WKD", "direction_id": "0"})
        for seq_i, sid in enumerate(stops_seq):
            t = 8 * 3600 + seq_i * 100
            ts = f"{t // 3600:02d}:{(t % 3600) // 60:02d}:{t % 60:02d}"
            st_rows.append({"trip_id": tid, "stop_id": sid, "stop_sequence": str(seq_i + 1), "arrival_time": ts, "departure_time": ts})
    pd.DataFrame(trips).to_csv(gtfs_dir / "trips.txt", index=False)
    pd.DataFrame(st_rows).to_csv(gtfs_dir / "stop_times.txt", index=False)

    st = StaticGTFS.load(gtfs_dir)
    out_dir = tmp_path / "out"; out_dir.mkdir()
    now_dt = datetime(2026, 9, 14, 12, 0, tzinfo=NY_TZ)
    sched = export_client_schedule(st, [], [], out_dir, now_dt, extra_routes=["A", "C", "F", "R"])
    a_line = sched["lines"]["A_N"]
    # Daytime median is 90s (NOT overnight 300s!), while night band preserves 300s
    assert a_line["run_sec"] == [90, 90]
    assert a_line["run_sec_by_band"]["am_peak"] == [90, 90]
    assert a_line["run_sec_by_band"]["night"] == [300, 300]
    # client_lines exports BOTH sd and sd+1 (midnight rollover)
    cl = json.loads((out_dir / "client_lines.json").read_text())["lines"]["A_N"]
    assert len(cl) == 14  # 7 trips/day * 2 days
    # station_transfers on shared platform A41N preserves ALL routes (A, C, F, R), never erasing F!
    tr_a41 = sched["transfers"]["A41N"]
    lines_at_a41 = {o["line"]: o["min_sec"] for o in tr_a41}
    assert {"A_N", "C_N", "F_N", "R_N"} <= set(lines_at_a41)
    assert lines_at_a41["F_N"] == 0 and lines_at_a41["A_N"] == 0 and lines_at_a41["R_N"] == 180


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_observe_vehicle_preserves_in_transit_across_incoming_at_and_plan_journeys_uses_model(static, tmp_path):
    mod = tmp_path / "rt-client.mjs"; shutil.copy(ROOT / "site" / "rt-client.js", mod)
    script = tmp_path / "test_obs.mjs"
    script.write_text(f"""
import {{ observeVehicle, resetTrainHistory }} from "{mod.as_uri()}";
resetTrainHistory();
const line = {{ stops: ["S0", "S1", "S2"], names: ["a", "b", "c"], run_sec: [120, 120] }};
observeVehicle("k1", {{ status: "STOPPED_AT", stop_id: "S0", timestamp: 950 }}, 960, line);
observeVehicle("k1", {{ status: "IN_TRANSIT_TO", stop_id: "S1", timestamp: 1000 }}, 1030, line);
// Intermediate INCOMING_AT poll must NOT overwrite the IN_TRANSIT_TO departure timestamp 1000
observeVehicle("k1", {{ status: "INCOMING_AT", stop_id: "S1", timestamp: 1120 }}, 1125, line);
const lr = observeVehicle("k1", {{ status: "STOPPED_AT", stop_id: "S1", timestamp: 1150 }}, 1155, line);
console.log(JSON.stringify(lr));
""")
    lr = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, check=True).stdout)
    assert lr["from_stop"] == "S0" and lr["to_stop"] == "S1"
    assert lr["depart_ts"] == 1000 and lr["arrive_ts"] == 1150 and lr["run_sec"] == 150

    # Verify planJourneys applies client_model when passed as 5th argument
    res_raw, now, feeds, _ = _run_board(static, tmp_path, hold_sec=400)
    sched_path = tmp_path / "client_schedule.json"
    paths = {k: str(tmp_path / f"{k}.pb") for k in feeds}
    model = {
        "eta_calibration": {"horizons": [0, 120, 300, 600, 1200, 2400, 3600], "n": 100,
                            "all": [{"n": 100, "bias": 90.0, "p10": 30.0, "p90": 180.0}] * 6, "by_route": {}},
        "hold_survival": {"elapsed": [150, 240, 360, 600, 900, 1800], "expected": [200, 220, 250, 300, 350, 400],
                          "p50": [150] * 6, "p90": [500] * 6, "clears_2min": [0.4] * 6, "n_holds": 100},
    }
    (tmp_path / "model.json").write_text(json.dumps(model))
    pj = tmp_path / "pj.mjs"
    pj.write_text(f"""
import {{ parseFeed, planJourneys }} from "{mod.as_uri()}";
import {{ readFileSync }} from "node:fs";
const schedule = JSON.parse(readFileSync({json.dumps(str(sched_path))}, "utf8"));
const model = JSON.parse(readFileSync({json.dumps(str(tmp_path / "model.json"))}, "utf8"));
const feeds = {{}}; for (const [k, p] of Object.entries({json.dumps(paths)})) feeds[k] = parseFeed(new Uint8Array(readFileSync(p)));
const raw = planJourneys(schedule, feeds, {now}, 4);
const modPlan = planJourneys(schedule, feeds, {now}, 4, model);
console.log(JSON.stringify({{ raw: raw.journeys[0].best, modeled: modPlan.journeys[0].best }}));
""")
    out = json.loads(subprocess.run(["node", str(pj)], capture_output=True, text=True, check=True).stdout)
    assert out["raw"] and out["modeled"]
    assert out["modeled"]["legs"][0]["ride_source"] == "client_model"
    assert out["modeled"]["arrive_ts"] > out["raw"]["arrive_ts"] + 60
    assert out["modeled"]["total_lo_sec"] <= out["modeled"]["total_sec"] <= out["modeled"]["total_hi_sec"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_compact_gbdt_golden_fixture_matches_python(tmp_path):
    from mta_delay_insights.models.arrival import eval_compact_gbdt

    fixture = ROOT / "ios" / "WhichWayCore" / "Tests" / "WhichWayCoreTests" / "Fixtures" / "compact_gbdt_fixture.json"
    doc = json.loads(fixture.read_text())
    mod = tmp_path / "rt-client.mjs"
    shutil.copy(ROOT / "site" / "rt-client.js", mod)
    script = tmp_path / "gbdt.mjs"
    script.write_text(f"""
import {{ evalCompactGBDT }} from "{mod.as_uri()}";
import {{ readFileSync }} from "node:fs";
const doc = JSON.parse(readFileSync({json.dumps(str(fixture))}, "utf8"));
const featNames = doc.model.features;
const out = doc.cases.map(c => ({{
  name: c.name,
  byDict: evalCompactGBDT(doc.model, c.features),
  byArray: evalCompactGBDT(doc.model, featNames.map(f => c.features[f] ?? null)),
}}));
console.log(JSON.stringify(out));
""")
    rows = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, check=True).stdout)
    assert len(rows) == len(doc["cases"])
    for row, c in zip(rows, doc["cases"]):
        py = eval_compact_gbdt(doc["model"], c["features"])
        for mode in ("byDict", "byArray"):
            got = row[mode]
            assert got["p10"] <= got["p50"] <= got["p90"]
            for q in ("p10", "p50", "p90"):
                assert got[q] == pytest.approx(py[q], abs=1e-4), f"{c['name']} ({mode}) {q}"
                assert got[q] == pytest.approx(c["expected"][q], abs=1e-4), f"{c['name']} ({mode}) fixture {q}"
