"""Realized inter-station runs: tracker, distances, speed profile."""
from __future__ import annotations

import pandas as pd

from mta_delay_insights.analysis.segments import segment_profile
from mta_delay_insights.collect.dwells import SegmentTracker
from pipeline import lib

T0 = int(pd.Timestamp("2026-09-21 08:00", tz="America/New_York").timestamp())


def _veh(status, stop, ts, trip="t1"):
    return pd.DataFrame([{"snapshot_ts": ts, "feed": "x", "trip_id": trip, "route_id": "6", "start_date": "20260921", "direction": "N",
                          "stop_id": stop, "current_stop_sequence": 1, "current_status": status, "vehicle_ts": ts}])


def test_segment_tracker_times_a_run_from_state_transitions():
    st = SegmentTracker()
    assert st.update(_veh("STOPPED_AT", "633N", T0), T0 + 5).empty                       # at 28 St
    assert st.update(_veh("IN_TRANSIT_TO", "632N", T0 + 40), T0 + 35).empty             # departed 08:00:40 (feed timestamp), seen at the next poll
    assert st.update(_veh("IN_TRANSIT_TO", "632N", T0 + 40), T0 + 65).empty
    out = st.update(_veh("STOPPED_AT", "632N", T0 + 133), T0 + 95)                        # arrived 08:02:13
    assert len(out) == 1
    r = out.iloc[0]
    assert r["from_stop"] == "633N" and r["to_stop"] == "632N" and r["run_sec"] == 93 and r["depart_ts"] == T0 + 40 and r["arrive_ts"] == T0 + 133
    # a train that jumps from stop to stop without a transit observation gives no run (departure time unknown)
    assert st.update(_veh("STOPPED_AT", "631N", T0 + 300), T0 + 305).empty
    # a status-less vehicle counts as in transit (GTFS-RT default); future-dated vehicles are ignored
    st2 = SegmentTracker(); st2.update(_veh("STOPPED_AT", "633N", T0), T0)
    st2.update(_veh(None, "632N", T0 + 30), T0 + 30)
    assert len(st2.update(_veh("STOPPED_AT", "632N", T0 + 110), T0 + 120)) == 1
    assert st2.update(_veh("STOPPED_AT", "631N", T0 + 9000), T0 + 150).empty


def test_segment_lengths_and_profile(static, tmp_path):
    dist = static.segment_lengths("6", "N"); seq = static.canonical_stop_sequence("6", "N")
    assert len(dist) == len(seq) - 1 and all(d and 200 < d < 3000 for d in dist)
    run = static.canonical_run_sec("6", "N")
    assert len(run) == len(dist) and all(r and 30 <= r <= 600 for r in run)
    rows = []
    for day in range(2):
        for k in range(8):
            t = T0 + day * 86400 + k * 600
            for i in range(len(seq) - 1):
                slow = 1.5 if seq[i + 1] == "632N" else 1.0          # 33 St is a slow zone
                rows.append({"trip_key": f"d|{day}-{k}", "route_id": "6", "direction": "N", "from_stop": seq[i], "to_stop": seq[i + 1],
                             "depart_ts": t + i * 100, "arrive_ts": t + i * 100 + run[i] * slow, "run_sec": run[i] * slow})
    df = pd.DataFrame(rows)
    prof = segment_profile(df, static)
    assert prof["n"] == len(df) and prof["days"] == 2 and prof["n_segments"] == len(seq) - 1
    key = "6_N|632N"; sg = prof["by_key"][key]
    assert sg["consecutive"] and sg["dist_m"] and sg["sched_run_sec"] and abs(sg["ratio"] - 1.5) < 0.05 and sg["speed_kmh"] < sg["sched_speed_kmh"]
    assert prof["slow"] and prof["slow"][0]["to_stop"] == "632N" and all(x["ratio"] < 1.2 for x in prof["fast"][:1])
    assert sg["by_hour_run_sec"][8] is not None and sum(1 for v in sg["by_hour_run_sec"] if v is not None) >= 1
    assert segment_profile(None, static)["n"] == 0
    assert lib.save_segment_runs(tmp_path, df) and len(lib.load_segment_runs(tmp_path)) == len(df)


def test_segment_tracker_preserves_depart_across_incoming_and_bounds():
    st = SegmentTracker()
    # STOPPED_AT A -> IN_TRANSIT_TO B (T0+40) -> INCOMING_AT B (T0+110) -> STOPPED_AT B (T0+133)
    assert st.update(_veh("STOPPED_AT", "633N", T0), T0 + 5).empty
    assert st.update(_veh("IN_TRANSIT_TO", "632N", T0 + 40), T0 + 45).empty
    assert st.update(_veh("INCOMING_AT", "632N", T0 + 110), T0 + 115).empty
    out = st.update(_veh("STOPPED_AT", "632N", T0 + 133), T0 + 140)
    assert len(out) == 1
    r = out.iloc[0]
    assert r["from_stop"] == "633N" and r["to_stop"] == "632N"
    assert r["depart_ts"] == T0 + 40 and r["arrive_ts"] == T0 + 133 and r["run_sec"] == 93

    # Missed IN_TRANSIT_TO (only INCOMING_AT -> STOPPED_AT) must NOT emit a bogus 23s approach time
    assert st.update(_veh("INCOMING_AT", "631N", T0 + 210), T0 + 215).empty
    assert st.update(_veh("STOPPED_AT", "631N", T0 + 233), T0 + 240).empty

    # Reject run_sec < 10 and > 3600
    assert st.update(_veh("IN_TRANSIT_TO", "630N", T0 + 260), T0 + 265).empty
    assert st.update(_veh("STOPPED_AT", "630N", T0 + 265), T0 + 270).empty, "run_sec=5 < 10 must be rejected"
    st_long = SegmentTracker()
    st_long.update(_veh("STOPPED_AT", "633N", T0), T0)
    st_long.update(_veh("IN_TRANSIT_TO", "632N", T0 + 30), T0 + 30)
    assert st_long.update(_veh("STOPPED_AT", "632N", T0 + 3700), T0 + 3700).empty, "run_sec=3670 > 3600 must be rejected"

    # Reject ancient vehicle_ts (1970) and prune stale entries older than 3600s
    st_stale = SegmentTracker()
    assert st_stale.update(_veh("STOPPED_AT", "633N", 8_519_706), T0).empty and len(st_stale.state) == 0
    st_stale.update(_veh("STOPPED_AT", "633N", T0), T0)
    assert len(st_stale.state) == 1
    st_stale.update(pd.DataFrame(columns=_veh("STOPPED_AT", "633N", T0).columns), T0 + 3601)
    assert len(st_stale.state) == 0
