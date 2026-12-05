"""Parity fixtures for the Cloudflare engine: sequences of feed polls and what the Python collector makes of them.

    python -m pipeline.record_polls [--out engine/test/fixtures/parity] [--expected-only]

Each case is a folder with ``polls.json`` (the options the trackers ran with and every poll as base64 protobuf, in
order) and ``expected.json`` (the arrivals, ETA samples, dwells and segment runs the Python ``ArrivalTracker``,
``DwellTracker`` and ``SegmentTracker`` emitted, poll by poll, plus the final ``flush``). ``engine/test/parity.test.mjs``
replays the polls through the JavaScript ports and must get the same rows. ``--expected-only`` rewrites only the
expectations from the polls already on disk (after a change to the Python side). Everything here is synthetic;
no real trip or rider data is involved.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from mta_delay_insights import synthetic
from mta_delay_insights.collect.arrivals import ArrivalTracker
from mta_delay_insights.collect.dwells import DwellTracker, SegmentTracker
from mta_delay_insights.sources import gtfs_realtime as rt
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS, service_midnight

DEFAULT_OUT = Path(__file__).resolve().parents[1] / "engine" / "test" / "fixtures" / "parity"


def _clean(v):
    if v is None:
        return None
    if isinstance(v, float):
        return None if math.isnan(v) else v
    if hasattr(v, "item"):          # numpy scalars
        v = v.item()
        return None if isinstance(v, float) and math.isnan(v) else v
    return v


def _rows(df: pd.DataFrame) -> list[dict]:
    return [{k: _clean(v) for k, v in r.items()} for r in df.to_dict(orient="records")]


def run_python(polls: list[tuple[str, float, bytes]], options: dict) -> dict:
    """Replay the polls through the Python trackers, one set per feed, as the collector does."""
    soi = set(options["stops_of_interest"]) if options.get("stops_of_interest") else None
    ss = options.get("sample_stops")
    ss = set(ss) if ss is not None else None
    trackers: dict[str, tuple[ArrivalTracker, DwellTracker, SegmentTracker]] = {}
    out = {"arrivals": [], "eta_samples": [], "dwells": [], "segment_runs": [], "snapshots": [], "flush": []}
    for feed, ts, data in polls:
        if feed not in trackers:
            trackers[feed] = (ArrivalTracker(soi, options.get("poll_interval_sec", 30.0), sample_stops=ss), DwellTracker(soi), SegmentTracker())
        at, dt, st = trackers[feed]
        msg = rt.parse_feed(data)
        tu = rt.trip_updates_frame(msg, feed, ts)
        vp = rt.vehicle_positions_frame(msg, feed, ts)
        arr = at.update(tu, ts)
        for r in _rows(arr):
            out["arrivals"].append({"poll_ts": ts, "feed": feed, **r})
        for r in _rows(at.take_samples()):
            out["eta_samples"].append({"poll_ts": ts, "feed": feed, **r})
        for r in _rows(dt.update(vp, ts)):
            out["dwells"].append({"poll_ts": ts, "feed": feed, **r})
        for r in _rows(st.update(vp, ts)):
            out["segment_runs"].append({"poll_ts": ts, "feed": feed, **r})
        feed_ts = float(msg.header.timestamp) if msg.header.HasField("timestamp") else None
        out["snapshots"].append({"feed": feed, "fetched_at": ts, "feed_ts": feed_ts, "n_trip_updates": int(tu["trip_id"].nunique()),
                                 "n_vehicles": int(len(vp)), "n_arrivals_emitted": int(len(arr))})
    last = max(ts for _, ts, _ in polls)
    for feed, (at, _, _) in trackers.items():
        for r in _rows(at.flush(last + 60)):
            out["flush"].append({"feed": feed, **r})
    return out


# ----------------------------------------------------------------------------- the cases

def handmade_polls(t0: float, feed: str = "ace") -> list[tuple[str, float, bytes]]:
    """A scripted sequence covering the traps: stops with no time, a stop dropped then re-added (flicker), a
    vanished trip, tracks and train ids, a trip with no start date, a hold, a vehicle stamped in the future."""
    P = 30
    polls = []

    def poll(i, trips):
        ts = t0 + i * P
        polls.append((feed, float(ts), rt.encode_trip_updates(trips, ts - 5)))

    a = {"trip_id": "096400_A..S57R", "route_id": "A", "start_date": "20261031", "train_id": "1A 1604 207/FAR", "is_assigned": True}
    c = {"trip_id": "097100_C..S04R", "route_id": "C", "start_date": "20261031"}
    e = {"trip_id": "098200_E..S71R", "route_id": "E"}      # no start date on purpose
    # poll 0: the A predicted at four stops, one of them timeless; standing at A31S; tracks on the first stop
    poll(0, [dict(a, stops=[("A31S", t0 + 40, t0 + 70), ("A32S", t0 + 200, t0 + 230), ("A33S", None, None), ("A34S", t0 + 500, None)],
                  tracks={"A31S": ("A4", "A4")}, vehicle={"stop_id": "A31S", "status": "STOPPED_AT", "ts": t0 - 20}),
             dict(c, stops=[("A31S", t0 + 90, t0 + 120), ("A32S", t0 + 260, t0 + 290)], vehicle={"stop_id": "A31S", "status": "INCOMING_AT", "ts": t0 - 10}),
             dict(e, stops=[("A31S", t0 + 150, None), ("A32S", t0 + 300, None)], vehicle={"stop_id": "A31S", "status": "IN_TRANSIT_TO", "ts": t0 - 40})])
    # poll 1: the A still at A31S (dwell grows), the C arrives; tracks change (actual track last-wins)
    poll(1, [dict(a, stops=[("A31S", t0 + 45, t0 + 75), ("A32S", t0 + 205, t0 + 235), ("A33S", None, None), ("A34S", t0 + 505, None)],
                  tracks={"A31S": ("A4", "A2")}, vehicle={"stop_id": "A31S", "status": "STOPPED_AT", "ts": t0 - 20}),
             dict(c, stops=[("A31S", t0 + 92, t0 + 122), ("A32S", t0 + 262, t0 + 292)], vehicle={"stop_id": "A31S", "status": "STOPPED_AT", "ts": t0 + 25}),
             dict(e, stops=[("A31S", t0 + 150, None), ("A32S", t0 + 300, None)], vehicle={"stop_id": "A31S", "status": "IN_TRANSIT_TO", "ts": t0 - 40})])
    # poll 2: the A has left A31S (served), in transit to A32S; the C holds at A31S; the E's A31S prediction vanishes then comes back (flicker)
    poll(2, [dict(a, stops=[("A32S", t0 + 210, t0 + 240), ("A33S", None, None), ("A34S", t0 + 510, None)],
                  vehicle={"stop_id": "A32S", "status": "IN_TRANSIT_TO", "ts": t0 + 72}),
             dict(c, stops=[("A31S", t0 + 95, t0 + 125), ("A32S", t0 + 265, t0 + 295)], vehicle={"stop_id": "A31S", "status": "STOPPED_AT", "ts": t0 + 25}),
             dict(e, stops=[("A32S", t0 + 300, None)], vehicle={"stop_id": "A31S", "status": "IN_TRANSIT_TO", "ts": t0 - 40})])
    poll(3, [dict(a, stops=[("A32S", t0 + 212, t0 + 242), ("A33S", None, None), ("A34S", t0 + 512, None)],
                  vehicle={"stop_id": "A32S", "status": "IN_TRANSIT_TO", "ts": t0 + 72}),
             dict(c, stops=[("A31S", t0 + 100, t0 + 130), ("A32S", t0 + 270, t0 + 300)], vehicle={"stop_id": "A31S", "status": "STOPPED_AT", "ts": t0 + 25}),
             dict(e, stops=[("A31S", t0 + 155, None), ("A32S", t0 + 305, None)], vehicle={"stop_id": "A31S", "status": "IN_TRANSIT_TO", "ts": t0 - 40})])
    # polls 4-8: the C keeps holding at A31S (≥ 150 s → a hold); the A reaches A32S (segment run); the E disappears from the feed (vanishes)
    for i in range(4, 9):
        ts = t0 + i * P
        trips = [dict(c, stops=[("A31S", ts + 10, ts + 40), ("A32S", ts + 180, ts + 210)], vehicle={"stop_id": "A31S", "status": "STOPPED_AT", "ts": t0 + 25})]
        if i < 7:
            trips.append(dict(a, stops=[("A32S", t0 + 215, t0 + 245), ("A33S", None, None), ("A34S", t0 + 515, None)],
                              vehicle={"stop_id": "A32S", "status": "IN_TRANSIT_TO", "ts": t0 + 72}))
        else:
            trips.append(dict(a, stops=[("A34S", t0 + 520, None)], vehicle={"stop_id": "A32S", "status": "STOPPED_AT", "ts": t0 + 214}))
        poll(i, trips)
    # poll 9: the C finally leaves; a vehicle stamped in the future (ignored by the segment tracker, clamped by dwells)
    poll(9, [dict(c, stops=[("A32S", t0 + 400, t0 + 430)], vehicle={"stop_id": "A32S", "status": "IN_TRANSIT_TO", "ts": t0 + 9 * P + 500}),
             dict(a, stops=[("A34S", t0 + 520, None)], vehicle={"stop_id": "A34S", "status": "IN_TRANSIT_TO", "ts": t0 + 250})])
    # polls 10-14: nothing but the A; then the A vanishes with A34S still in the future (dropped silently) — unless 120 s slack covers it
    for i in range(10, 13):
        poll(i, [dict(a, stops=[("A34S", t0 + 520, None)], vehicle={"stop_id": "A34S", "status": "IN_TRANSIT_TO", "ts": t0 + 250})])
    poll(13, [])
    poll(14, [])
    poll(15, [])
    return polls


def synthetic_polls(minutes: int = 20) -> tuple[list[tuple[str, float, bytes]], dict]:
    """The synthetic 6/4 corridor with a signal problem, polled every 30 s for ``minutes`` at the morning peak."""
    with tempfile.TemporaryDirectory() as d:
        day = date(2026, 9, 9)
        gtfs = synthetic.build_mini_gtfs(d, day - timedelta(days=2), day + timedelta(days=2))
        static = StaticGTFS.load(gtfs)
        sc = synthetic.Scenario("signal", day, day, day + timedelta(days=1), issues=list(synthetic.SCENARIOS["signal"]), directions=("N",))
        sim = synthetic.simulate(static, sc)
    t0 = service_midnight(day).timestamp() + 8 * 3600
    snaps = synthetic.to_rt_snapshots(sim.arrivals, t0, t0 + minutes * 60, poll_interval=30)
    return [(f, float(ts), b) for f, ts, b in snaps], {"stops_of_interest": None, "sample_stops": ["631N", "632N", "633N"], "poll_interval_sec": 30.0}


def cases() -> dict[str, tuple[list, dict]]:
    noon = 1791388800.0                       # 2026-10-07 12:00 EDT
    dst = 1793599200.0 + 3600                 # 2026-11-01 ~01:00 EST, the hour that happens twice
    return {
        "handmade": (handmade_polls(noon), {"stops_of_interest": None, "sample_stops": None, "poll_interval_sec": 30.0}),
        "handmade-interest": (handmade_polls(noon), {"stops_of_interest": ["A31S", "A34S"], "sample_stops": None, "poll_interval_sec": 30.0}),
        "midnight-dst": (handmade_polls(dst - 300), {"stops_of_interest": None, "sample_stops": None, "poll_interval_sec": 30.0}),
        "synthetic-corridor": synthetic_polls(),
    }


def write_case(folder: Path, polls: list, options: dict, expected_only: bool) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    pf = folder / "polls.json"
    if expected_only and pf.exists():
        doc = json.loads(pf.read_text())
        options = doc["options"]
        polls = [(p["feed"], float(p["ts"]), base64.b64decode(p["pb"])) for p in doc["polls"]]
    else:
        pf.write_text(json.dumps({"options": options, "polls": [{"feed": f, "ts": ts, "pb": base64.b64encode(b).decode()} for f, ts, b in polls]}, indent=0))
    (folder / "expected.json").write_text(json.dumps(run_python(polls, options), indent=0))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--expected-only", action="store_true")
    args = ap.parse_args(argv)
    out = Path(args.out)
    for name, (polls, options) in cases().items():
        write_case(out / name, polls, options, args.expected_only)
        exp = json.loads((out / name / "expected.json").read_text())
        print(f"{name}: {len(polls)} polls -> {len(exp['arrivals'])} arrivals, {len(exp['eta_samples'])} samples, "
              f"{len(exp['dwells'])} dwells, {len(exp['segment_runs'])} runs, {len(exp['flush'])} flushed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
