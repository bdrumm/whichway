"""Network-wide hold log (dwell >= HOLD_SEC at any stop) and the alert-latency analysis."""
from __future__ import annotations

import numpy as np
import pandas as pd

from mta_delay_insights.analysis.holds import hold_summary, match_holds_to_alerts
from mta_delay_insights.collect.dwells import HOLD_SEC, DwellTracker
from pipeline import lib

T0 = int(pd.Timestamp("2026-09-21 08:00", tz="America/New_York").timestamp())


def _veh(status, stop, ts, trip="t1"):
    return pd.DataFrame([{"snapshot_ts": ts, "feed": "x", "trip_id": trip, "route_id": "6", "start_date": "20260921", "direction": "N",
                          "stop_id": stop, "current_stop_sequence": 1, "current_status": status, "vehicle_ts": ts}])


def test_tracker_keeps_holds_outside_the_stops_of_interest():
    dt = DwellTracker({"631N"})
    # a normal dwell at a stop we do not monitor: dropped
    dt.update(_veh("STOPPED_AT", "629N", T0), T0)
    assert dt.update(_veh("IN_TRANSIT_TO", "628N", T0 + 40), T0 + 40).empty
    # a hold (>= HOLD_SEC) at a stop we do not monitor: kept
    dt.update(_veh("STOPPED_AT", "625N", T0 + 100), T0 + 100)
    dt.update(_veh("STOPPED_AT", "625N", T0 + 100), T0 + 100 + HOLD_SEC + 30)
    out = dt.update(_veh("IN_TRANSIT_TO", "624N", T0 + 400), T0 + 400)
    assert len(out) == 1 and out.iloc[0]["stop_id"] == "625N" and out.iloc[0]["dwell_sec"] >= HOLD_SEC
    assert DwellTracker({"631N"}, hold_sec=None).update(_veh("STOPPED_AT", "625N", T0), T0).empty


def _holds(days=3):
    rows = []
    rng = np.random.default_rng(1)
    for d in range(days):
        base = T0 + d * 86400
        for i in range(12):
            # routine 3-minute holds at 625N through the day, plus two long ones at 633N in the morning peak
            rows.append({"trip_key": f"k|{d}-{i}", "route_id": "6", "direction": "N", "stop_id": "625N", "stopped_from_ts": base + i * 3600, "stopped_to_ts": base + i * 3600 + 180, "dwell_sec": 180 + rng.integers(0, 30), "polls": 6})
        for i in range(2):
            rows.append({"trip_key": f"h|{d}-{i}", "route_id": "6", "direction": "N", "stop_id": "633N", "stopped_from_ts": base + 600 + i * 900, "stopped_to_ts": base + 600 + i * 900 + 480, "dwell_sec": 480, "polls": 16})
        rows.append({"trip_key": f"x|{d}", "route_id": "4", "direction": "N", "stop_id": "631N", "stopped_from_ts": base + 5 * 3600, "stopped_to_ts": base + 5 * 3600 + 400, "dwell_sec": 400, "polls": 13})
    return pd.DataFrame(rows)


def _alerts(days=3):
    rows = []
    for d in range(days):
        base = T0 + d * 86400
        # an unplanned delay alert on the 6 posted 8 minutes after the first long hold each morning
        rows.append({"alert_id": f"a{d}", "alert_type": "Delays", "planned": False, "cause_category": "signal", "created_at": base + 600 + 480, "updated_at": base + 3000,
                     "active_start": base + 600 + 480, "active_end": base + 3600, "routes": ["6"], "stops": [], "header": "Northbound 6 trains are running with delays", "description": "", "last_seen_ts": base + 3600})
        # planned work on the 4: must not count
        rows.append({"alert_id": f"p{d}", "alert_type": "Planned Work", "planned": True, "cause_category": "planned", "created_at": base, "updated_at": base,
                     "active_start": base + 4 * 3600, "active_end": base + 8 * 3600, "routes": ["4"], "stops": [], "header": "Planned work", "description": "", "last_seen_ts": base})
    return pd.DataFrame(rows)


def test_hold_summary_and_alert_latency(static, tmp_path):
    holds, alerts = _holds(), _alerts()
    m = match_holds_to_alerts(holds[holds["dwell_sec"] >= 300], alerts)
    six = m[m["stop_id"] == "633N"]
    assert six["alert_latency_sec"].notna().all() and set(six["alert_latency_sec"].round()) == {480.0, -420.0}
    assert m[m["route_id"] == "4"]["alert_id"].isna().all(), "planned work is not an alert for a hold"
    seq = static.canonical_stop_sequence("6", "N"); origin, last = seq[0], seq[-1]
    terminal_wait = pd.DataFrame([{"trip_key": "t|0", "route_id": "6", "direction": "N", "stop_id": origin, "stopped_from_ts": T0 + 100, "stopped_to_ts": T0 + 1000, "dwell_sec": 900, "polls": 30},
                                  {"trip_key": "t|1", "route_id": "6", "direction": "N", "stop_id": last, "stopped_from_ts": T0 + 100, "stopped_to_ts": T0 + 700, "dwell_sec": 600, "polls": 20}])
    s = hold_summary(pd.concat([holds, terminal_wait], ignore_index=True), alerts, static)
    assert s["n_terminal"] == 2 and all(x["stop_id"] not in (origin, last) for x in s["by_stop"]), "waiting at either terminal is not a hold"
    assert s["n"] == len(holds) and s["days"] == 3 and s["per_day"] == len(holds) / 3
    assert s["by_stop"][0]["stop_id"] == "625N" and s["by_stop"][0]["name"] == static.stop_name("625N") and s["by_stop"][0]["n"] == 36
    assert {r["route"] for r in s["by_route"]} == {"6", "4"} and abs(sum(s["by_hour"]) - len(holds) / 3) < 1e-6
    lg = s["long"]
    assert lg["n"] == 9 and lg["share_with_alert"] == round(6 / 9, 3) and lg["share_alert_after"] == round(3 / 9, 3) and lg["median_latency_sec"] == 480
    assert s["longest"][0]["dwell_sec"] == 480 and len(s["longest"]) == 9
    assert hold_summary(pd.DataFrame(), alerts, static)["n"] == 0 and hold_summary(None, None, None)["n"] == 0
    assert lib.save_holds(tmp_path, holds) and len(lib.load_holds(tmp_path)) == len(holds)


def test_hold_summary_lists_every_stop_when_asked():
    """The build publishes every stop (the app's hold risk looks up the rider's own platform); other callers keep the 25-row table."""
    rows = [{"trip_key": f"k{i}", "route_id": "6", "direction": "N", "stop_id": f"S{i:02d}N", "stopped_from_ts": T0 + i * 60,
             "stopped_to_ts": T0 + i * 60 + 200 + 30 * i, "dwell_sec": 200 + 30 * i, "polls": 7} for i in range(30)]
    holds = pd.DataFrame(rows)
    every = hold_summary(holds, None, None, top_stops=None)
    default = hold_summary(holds, None, None)
    assert len(every["by_stop"]) == 30 and len(default["by_stop"]) == 25
    assert default["by_stop"] == every["by_stop"][:25], "the same order: the worst stop first"
    assert [x["stop_id"] for x in every["by_stop"]] == [f"S{i:02d}N" for i in range(29, -1, -1)]
    assert len(hold_summary(holds, None, None, top_stops=5)["by_stop"]) == 5
    assert every["n"] == default["n"] == 30


def test_unplanned_delays_with_only_planned_alerts_is_empty_not_a_crash():
    from mta_delay_insights.analysis.holds import _unplanned_delays, match_holds_to_alerts
    planned = pd.DataFrame([{"alert_id": "p1", "alert_type": "Planned - Part Suspended", "planned": True, "header": "Planned work",
                             "active_start": 1000.0, "active_end": 2000.0, "updated_at": None, "routes": ["A"]}])
    assert _unplanned_delays(planned).empty
    notice = planned.assign(planned=False, alert_type="Station Notice", header="Elevator out")
    assert _unplanned_delays(notice).empty
    holds = pd.DataFrame([{"trip_key": "t", "route_id": "A", "stop_id": "A31N", "stopped_from_ts": 1500.0, "dwell_sec": 400.0}])
    assert match_holds_to_alerts(holds, planned)["alert_id"].isna().all()


def test_find_stations_exact_parent_id(static):
    some = static.stops[static.stops["parent_station"].isna() | (static.stops["parent_station"].astype(str) == "")]["stop_id"].iloc[0]
    hits = static.find_stations(some)
    assert hits["stop_id"].tolist() == [some]


def test_dwell_tracker_rejects_1970_grace_poll_gap_and_flush():
    from mta_delay_insights.collect.collector import Collector
    from mta_delay_insights.sources import gtfs_realtime as rt
    from mta_delay_insights.storage.db import Store

    empty_vp = pd.DataFrame(columns=_veh("STOPPED_AT", "631N", T0).columns)

    # 1) Corrupt 1970 vehicle_ts must be rejected (clamped to snapshot_ts, dwell_sec == 0, not 56.6 yrs!)
    dt = DwellTracker({"631N"})
    bad = _veh("STOPPED_AT", "631N", 8_519_706)
    bad["snapshot_ts"] = T0
    dt.update(bad, T0)
    out = dt.update(_veh("IN_TRANSIT_TO", "630N", T0 + 30), T0 + 30)
    assert len(out) == 1 and out.iloc[0]["stopped_from_ts"] == T0 and out.iloc[0]["dwell_sec"] == 0.0

    # 2) 2-poll missed-VP grace: 1 or 2 missed polls keep the hold alive; 3rd missed poll closes it at last seen ts
    dt2 = DwellTracker({"631N"})
    dt2.update(_veh("STOPPED_AT", "631N", T0), T0)
    dt2.update(_veh("STOPPED_AT", "631N", T0), T0 + 60)
    assert dt2.update(empty_vp, T0 + 90).empty, "1st missed poll tolerated"
    assert dt2.update(empty_vp, T0 + 120).empty, "2nd missed poll tolerated"
    # Reappearing on poll after 2 misses continues the hold seamlessly without splitting
    assert dt2.update(_veh("STOPPED_AT", "631N", T0), T0 + 150).empty
    assert dt2.update(empty_vp, T0 + 180).empty
    assert dt2.update(empty_vp, T0 + 210).empty
    closed = dt2.update(empty_vp, T0 + 240)
    assert len(closed) == 1 and closed.iloc[0]["stopped_to_ts"] == T0 + 150 and closed.iloc[0]["dwell_sec"] == 150.0

    # 3) Poll gap > 180s (Mac sleep) splits/closes pre-sleep dwell at pre-sleep last_ts
    dt3 = DwellTracker({"631N"})
    dt3.update(_veh("STOPPED_AT", "631N", T0), T0)
    dt3.update(_veh("STOPPED_AT", "631N", T0), T0 + 60)
    # 30-minute Mac sleep, train still sitting there after wake
    split = dt3.update(_veh("STOPPED_AT", "631N", T0 + 1860), T0 + 1860)
    assert len(split) == 1 and split.iloc[0]["stopped_to_ts"] == T0 + 60 and split.iloc[0]["dwell_sec"] == 60.0

    # 4) DwellTracker.flush() and Collector.flush() persist in-progress holds
    store = Store(":memory:")
    col = Collector(store, ["1234567S"], stops_of_interest={"631N"}, poll_interval_sec=30, track_dwells=True)
    for dt_off in (0, 60, 120, 180):
        pb = rt.encode_trip_updates([{"trip_id": "048000_6..N01R", "route_id": "6", "start_date": "20260921",
                                      "stops": [("631N", T0 + 300, None)],
                                      "vehicle": {"stop_id": "631N", "status": "STOPPED_AT", "ts": T0}}], T0 + dt_off)
        col.ingest("1234567S", pb, T0 + dt_off)
    assert store.dwells().empty, "still STOPPED_AT, not yet emitted"
    col.flush(T0 + 200)
    dw = store.dwells()
    assert len(dw) == 1 and dw.iloc[0]["stop_id"] == "631N" and dw.iloc[0]["dwell_sec"] == 180.0


def test_holds_exclude_all_trip_terminals_and_ignore_expired_alerts():
    import io
    import zipfile
    from mta_delay_insights.sources.gtfs_static import StaticGTFS

    # Feed where R has a short-turn terminal at G21N, while E runs through G21N
    stops = "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station\n" \
            "R45N,Bay Ridge,40.62,-74.03,0,R45\nG21N,Queens Plaza,40.75,-73.94,0,G21\nG08N,Forest Hills,40.72,-73.84,0,G08\n"
    routes = "route_id,route_short_name,route_long_name,route_type\nR,R,Broadway,1\nE,E,8 Av,1\n"
    trips = "route_id,service_id,trip_id,direction_id\nR,W,W_01_R..N,0\nR,W,W_02_R..N,0\nR,W,W_03_R..N,0\nE,W,W_04_E..N,0\n"
    st = "\n".join([
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence",
        "W_01_R..N,08:00:00,08:00:00,R45N,1", "W_01_R..N,08:30:00,08:30:00,G21N,2", "W_01_R..N,08:50:00,08:50:00,G08N,3",
        "W_02_R..N,08:10:00,08:10:00,R45N,1", "W_02_R..N,08:40:00,08:40:00,G21N,2", "W_02_R..N,09:00:00,09:00:00,G08N,3",
        # Short-turn R trip terminating at G21N
        "W_03_R..N,08:20:00,08:20:00,R45N,1", "W_03_R..N,08:50:00,08:50:00,G21N,2",
        # E runs through G21N (does NOT terminate there)
        "W_04_E..N,08:00:00,08:00:00,R45N,1", "W_04_E..N,08:25:00,08:25:00,G21N,2", "W_04_E..N,08:45:00,08:45:00,G08N,3",
    ]) + "\n"
    cal = "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nW,1,1,1,1,1,1,1,20260901,20261231\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("stops.txt", stops); zf.writestr("routes.txt", routes); zf.writestr("trips.txt", trips)
        zf.writestr("stop_times.txt", st); zf.writestr("calendar.txt", cal)
    g = StaticGTFS.load(buf.getvalue())

    holds_df = pd.DataFrame([
        {"trip_key": "k|1", "route_id": "R", "direction": "N", "stop_id": "G21N", "stopped_from_ts": T0, "stopped_to_ts": T0 + 400, "dwell_sec": 400.0, "polls": 12},
        {"trip_key": "k|2", "route_id": "E", "direction": "N", "stop_id": "G21N", "stopped_from_ts": T0 + 2000, "stopped_to_ts": T0 + 2400, "dwell_sec": 400.0, "polls": 12},
    ])
    # Alert ended 10 minutes BEFORE E's hold at T0+2000 -> must NOT match!
    alerts_df = pd.DataFrame([
        {"alert_id": "old", "alert_type": "Delays", "planned": False, "header": "E delays",
         "active_start": T0, "active_end": T0 + 1400, "updated_at": T0 + 1400, "routes": ["E"]},
    ])
    s = hold_summary(holds_df, alerts_df, g)
    assert s["n_terminal"] == 1 and s["n"] == 1, "R short-turn at G21N excluded; through-running E at G21N kept"
    assert s["by_route"][0]["route"] == "E"
    m = match_holds_to_alerts(holds_df[holds_df["route_id"] == "E"], alerts_df)
    assert m["alert_id"].isna().all(), "alert that ended before hold started must not match"
