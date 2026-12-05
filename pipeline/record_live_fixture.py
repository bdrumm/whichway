"""Live-snapshot fixture for the Cloudflare engine: the synthetic corridor's feeds at a few moments, the client
schedule exported for them, and what the Python ``build_live`` / ``current_alerts`` / ``assess_alerts`` make of them.

    python -m pipeline.record_live_fixture [--out engine/test/fixtures/live]

Writes ``schedule.json`` (client_schedule.json), ``lines.json`` (client_lines.json), ``client_model.json`` (the empty
client model), ``delay_model.json`` (a small hand-made lifecycle model with every table the scorer reads),
``alerts.json`` (the MTA-shaped alerts document: the scenario's signal alerts plus hand-made ones covering the
scorer's branches), ``polls.json`` (one feed snapshot per moment, base64 protobuf) and ``expected.json`` (per
moment: the snapshot's routes / alerts / positions / track changes / incidents from status.build_live, the current
alerts and their assessments). ``engine/test/live.test.mjs`` and ``assess.test.mjs`` replay them through the ports.
Everything here is synthetic; no real trip or rider data is involved.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

os.environ["TZ"] = "America/New_York"      # delay_service formats posting times in the process zone; the port uses New York
time.tzset()

from google.transit import gtfs_realtime_pb2 as pb  # noqa: E402

from mta_delay_insights import synthetic  # noqa: E402
from mta_delay_insights.realtime import delay_service  # noqa: E402
from mta_delay_insights.realtime.client_export import export_client_schedule  # noqa: E402
from mta_delay_insights.realtime.client_model import fit_client_model  # noqa: E402
from mta_delay_insights.realtime.journey import resolve_journeys  # noqa: E402
from mta_delay_insights.realtime.status import build_live  # noqa: E402
from mta_delay_insights.sources import alerts as alerts_src  # noqa: E402
from mta_delay_insights.sources import gtfs_realtime as rt  # noqa: E402
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS, service_midnight  # noqa: E402
from pipeline import lib  # noqa: E402
from pipeline.build_site import current_alerts  # noqa: E402

DEFAULT_OUT = Path(__file__).resolve().parents[1] / "engine" / "test" / "fixtures" / "live"
DAY = date(2026, 9, 9)                     # a Wednesday; with SEED the corridor has a 43-minute signal episode from 8:30
SEED = 10
FEED = "1234567S"


def _jsonable(v):
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in v]
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):
        v = v.item()
    if isinstance(v, float):
        return None if math.isnan(v) else v
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def mini_delay_model() -> dict:
    """A lifecycle model with every table assess_alert reads, small enough to live in the fixture: survival curves
    with different half-lives per group so the pick order shows, a relative-to-stated-end curve, the stale table and
    calibrated phases (by cause for 'signal' only, with a group too thin to count)."""
    grid = list(range(0, 361, 10))
    rel_grid = list(range(-120, 301, 10))
    surv = lambda half: [round(0.5 ** (g / half), 4) for g in grid]
    rel = lambda half, offset: [round(min(1.0, 0.5 ** (max(0, g - offset) / half)), 4) for g in rel_grid]
    phase_block = lambda p30, n: {"n_bins": n * 3, "n_alerts": max(1, n // 3), "p_gone_15": round(p30 * 0.5, 4), "n_gone_15": n,
                                  "p_gone_30": p30, "n_gone_30": n, "p_gone_60": round(min(1.0, p30 * 1.6), 4), "n_gone_60": n}
    return {
        "version": 1, "generated_at": 1791839847.0, "grid_min": 10, "n_events": 200, "n_ended": 180,
        "lifetime": {
            "all": {"n": 200, "n_ended": 180, "survival": surv(50)},
            "by_route": {"6": {"n": 40, "survival": surv(60)}, "4": {"n": 5, "survival": surv(30)}, "A": {"n": 12, "survival": surv(45)}},
            "by_cause": {"signal": {"n": 30, "survival": surv(70)}, "medical": {"n": 3, "survival": surv(20)}},
            "by_route_cause": {"6|signal": {"n": 12, "survival": surv(80)}, "4|signal": {"n": 2, "survival": surv(15)}},
            "relative": {"grid_min": 10, "grid_start": -120, "all": {"n": 150, "survival": rel(20, 0)},
                         "by_cause": {"signal": {"n": 20, "survival": rel(30, 10)}}, "by_route": {"A": {"n": 9, "survival": rel(15, -10)}}},
        },
        "stale": {"all": {"n": 100, "share_removed_within_30": 0.58}, "by_cause": {"signal": {"n": 20, "share_removed_within_30": 0.5}, "medical": {"n": 2}}},
        "phases": {
            "bin_min": 5, "margin_sec": 120.0, "recede": 0.5, "stale_min": 10, "signal": "gap",
            "evidence": {"n": 150, "start_min": 10.0, "never_min": 20.0},
            "by_phase": {"starting": phase_block(0.49, 120), "in effect": phase_block(0.33, 200), "waning": phase_block(0.43, 90),
                         "stale": phase_block(0.41, 150), "unconfirmed": phase_block(0.47, 80)},
            "by_cause": {"signal": {"n_alerts": 30, "phases": {"in effect": phase_block(0.25, 40), "starting": phase_block(0.6, 3), "unconfirmed": phase_block(0.55, 12)}}},
        },
    }


def extra_alerts(midnight: float, now_ref: float, static: StaticGTFS) -> list[dict]:
    """Hand-made entities beside the scenario's: a stated end (the relative curve), a notice, a planned change, an
    SI-only delay (skipped), a stale old notice, a downtown alert naming a station, one with no active period."""
    def ent(aid, atype, header, routes, start, end, created, updated, desc="Expect delays."):
        a = {"informed_entity": [{"agency_id": "MTASBWY", "route_id": r} for r in routes],
             "header_text": {"translation": [{"text": header, "language": "en"}]},
             "description_text": {"translation": [{"text": desc, "language": "en"}]},
             "transit_realtime.mercury_alert": {"created_at": int(created), "updated_at": int(updated), "alert_type": atype}}
        if start is not None:
            a["active_period"] = [{"start": int(start)} | ({"end": int(end)} if end is not None else {})]
        return {"id": aid, "alert": a}
    t = now_ref
    return [
        ent("lmm:alert:ended", "Delays", f"Downtown [4] trains are running with delays because of a medical call at {static.stop_name('629S')}.", ["4"],
            t - 50 * 60, t - 5 * 60, t - 50 * 60, t - 20 * 60),
        ent("lmm:alert:notice", "Station Notice", "Elevator out of service at Grand Central-42 St", ["4", "6"], t - 3600, None, t - 3600, t - 3600, ""),
        ent("lmm:planned:work", "Planned - Local to Express", "Planned work: [4] trains run express in both directions", ["4"], t - 7200, t + 7200, t - 86400 * 3, t - 7200, ""),
        ent("lmm:alert:si", "Delays", "[SIR] trains are running with delays because of signal problems at Great Kills.", ["SI"], t - 600, None, t - 600, t - 600),
        ent("lmm:alert:old", "Delays", "[6] trains are running with delays in both directions while we address a switch problem at Pelham Bay Park.", ["6"],
            t - 5 * 3600, None, t - 5 * 3600, t - 30 * 60),
        ent("lmm:alert:bound", "Delays", "Southbound [6] trains are running with delays after NYPD responded to an investigation at 23 St.", ["6"],
            t - 25 * 60, None, t - 25 * 60, t - 10 * 60),
        ent("lmm:alert:noperiod", "Delays", "[A] trains are running with delays because of a train with mechanical problems near Jay St-MetroTech.", ["A", "C"],
            None, None, t - 15 * 60, t - 15 * 60),
        ent("lmm:alert:gone", "Delays", "[4] trains are running with delays because of an obstruction at 59 St.", ["4"], t - 30 * 3600, t - 26 * 3600, t - 30 * 3600, t - 27 * 3600),
    ]


def hold_candidate(data: bytes, route: str = "6", direction: str = "N") -> str | None:
    """A train of the route dwelling (STOPPED_AT) at a mid-line stop of the direction, if the snapshot has one."""
    msg = rt.parse_feed(data)
    ends = {"640" + direction, "627" + direction}
    for ent in msg.entity:
        v = ent.vehicle
        if ent.HasField("vehicle") and v.trip.route_id == route and v.current_status == pb.VehiclePosition.VehicleStopStatus.Value("STOPPED_AT") \
                and v.stop_id.endswith(direction) and v.stop_id not in ends:
            return v.trip.trip_id
    return None


def inject_hold(data: bytes, now: float, hold_sec: float, held: str) -> bytes:
    """Make the dwelling train a hold of ``hold_sec`` whose ETAs the feed has not caught up with (optimistic)."""
    msg = rt.parse_feed(data)
    for ent in msg.entity:
        if ent.HasField("vehicle") and ent.vehicle.trip.trip_id == held:
            ent.vehicle.timestamp = int(now - hold_sec)
        if ent.HasField("trip_update") and ent.trip_update.trip.trip_id == held:
            for stu in ent.trip_update.stop_time_update:
                if stu.HasField("arrival"):
                    stu.arrival.time = max(int(now + 5), stu.arrival.time - 200)
                if stu.HasField("departure"):
                    stu.departure.time = max(int(now + 35), stu.departure.time - 200)
    return msg.SerializeToString()


def unit_cases(now: float, static: StaticGTFS) -> list[dict]:
    """assess_alert on hand-made rows and feed readings, at several ages: the phases and statuses the snapshot
    moments cannot reach (in effect, waning on a hold alone, standing, likely stale) and the feed-less path."""
    feeds = {"none": None, "late": {"6": {"lateness_sec": 300.0, "n_trains": 6, "n_held": 1}},
             "normal": {"6": {"lateness_sec": 60.0, "n_trains": 5, "n_held": 0}, "4": {"lateness_sec": 0.0, "n_trains": 4, "n_held": 0}},
             "thin": {"6": {"lateness_sec": 60.0, "n_trains": 1, "n_held": 0}},
             "held-only": {"6": {"lateness_sec": 0.0, "n_trains": 4, "n_held": 2}},
             "receding": {"6": {"lateness_sec": 150.0, "n_trains": 4, "n_held": 0}}}
    rows = [
        {"alert_id": "u:signal", "alert_type": "Delays", "routes": ["6"], "cause_category": "signal", "header": f"Uptown [6] trains are running with delays because of signal problems at {static.stop_name('633N')}.", "created_at": None, "active_start": None, "active_end": None},
        {"alert_id": "u:end", "alert_type": "Delays", "routes": ["4", "6"], "cause_category": "medical", "header": "[4] and [6] trains are delayed in both directions after EMS responded to a sick customer near 59 St.", "created_at": None, "active_start": None, "active_end": "end"},
        {"alert_id": "u:unknown", "alert_type": "Delays", "routes": ["A"], "cause_category": None, "header": "Trains are running slowly.", "created_at": None, "active_start": None, "active_end": None},
    ]
    out = []
    for age_min in (4.0, 15.0, 45.0, 250.0):
        for fname, feed in feeds.items():
            for row in rows:
                a = dict(row)
                a["created_at"] = now - age_min * 60
                a["active_start"] = a["created_at"]
                a["active_end"] = (a["created_at"] + 30 * 60) if row["active_end"] == "end" else None
                out.append({"age_min": age_min, "feed": fname, "alert": a, "assessment": delay_service.assess_alert(a, mini_delay_model(), now, feed, None)})
    return out


def settle(now: float, firsts: list[float]) -> float:
    """Nudge ``now`` so no trip's first predicted stop falls within the next 60 s: the Python reads such a trip as started
    (its ETA is due) while the board rule (a position or an assignment) does not; the moment is otherwise arbitrary."""
    while any(now < f <= now + 60 for f in firsts):
        now += 61
    return now


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as d:
        gtfs = synthetic.build_mini_gtfs(d, DAY - timedelta(days=2), DAY + timedelta(days=2))
        static = StaticGTFS.load(gtfs)
        sc = synthetic.Scenario("signal", DAY, DAY, DAY + timedelta(days=1), issues=list(synthetic.SCENARIOS["signal"]), directions=("N", "S"), seed=SEED)
        sim = synthetic.simulate(static, sc)
        midnight = service_midnight(DAY).timestamp()
        day_alerts = sim.alerts[sim.alerts["alert_type"] == "Delays"] if len(sim.alerts) else sim.alerts
        if day_alerts.empty:
            raise SystemExit("the scenario produced no signal episode on this day; pick another DAY or seed")
        episode = day_alerts.sort_values("created_at").iloc[0]
        created = float(episode["created_at"])
        firsts = [float(g["arrival_ts"].min()) for _, g in sim.arrivals.groupby("trip_key")]
        moments = [
            ("quiet", settle(midnight + 6 * 3600 + 20 * 60, firsts), None),
            ("fresh", settle(created + 6 * 60, firsts), None),
            ("in-effect", settle(created + 22 * 60, firsts), None),
        ]
        # the held moment: a 6 dwelling at a mid-line northbound stop (a 30 s window per stop) that the settle rule also allows
        t = created + 36 * 60
        while True:
            t = settle(t, firsts)
            _, _, data = synthetic.to_rt_snapshots(sim.arrivals, t, t)[0]
            if hold_candidate(data):
                break
            t += 7
        moments.append(("held", t, 400.0))
        now0 = moments[0][1]
        targets = {"targets": [{"id": "gc", "station": "Grand Central", "direction": "N", "routes": ["6", "4"]}], "upstream_stops": 3,
                   "journeys": [{"id": "usq-59", "label": "Union Sq to 59 St", "legs": [
                       {"from": {"station": "14 St-Union Sq", "direction": "N", "routes": ["6"]}, "to": {"station": "Grand Central", "direction": "N", "routes": ["6"]}},
                       {"transfer_min": 1, "from": {"station": "Grand Central", "direction": "N", "routes": ["4"]}, "to": {"station": "59 St", "direction": "N", "routes": ["4"]}}]},
                       {"id": "usq-59-express", "label": "Union Sq to 59 St on the 4", "legs": [
                       {"from": {"station": "14 St-Union Sq", "direction": "N", "routes": ["4"]}, "to": {"station": "59 St", "direction": "N", "routes": ["4"]}}]}]}
        _, feed_keys, resolved = lib.stops_and_feeds(static, targets)
        journeys = resolve_journeys(static, targets)
        sched_dir = Path(d) / "client"
        sched_dir.mkdir()
        export_client_schedule(static, resolved, journeys, sched_dir, datetime.fromtimestamp(now0, NY_TZ), sorted(feed_keys))
        (out / "schedule.json").write_text((sched_dir / "client_schedule.json").read_text())
        (out / "lines.json").write_text((sched_dir / "client_lines.json").read_text())
        client_model = fit_client_model(None, None, None, None, datetime.fromtimestamp(now0, NY_TZ).isoformat())
        (out / "client_model.json").write_text(json.dumps(_jsonable(client_model)))
        model = mini_delay_model()
        (out / "delay_model.json").write_text(json.dumps(model))
        doc = synthetic.alerts_json(sim.alerts)
        doc["entity"].extend(extra_alerts(midnight, created + 22 * 60, static))
        (out / "alerts.json").write_text(json.dumps(doc))
        alerts_df = alerts_src.alerts_frame(doc)

        polls, expected = [], []
        for name, now, hold in moments:
            _, _, data = synthetic.to_rt_snapshots(sim.arrivals, now, now)[0]
            held = hold_candidate(data) if hold else None
            if held:
                data = inject_hold(data, now, hold, held)
            polls.append({"name": name, "now": now, "feeds": {FEED: base64.b64encode(data).decode()}, "held_trip": held, "hold_sec": hold})
            live = build_live({FEED: data}, alerts_df, static, [], None, now, source="fixture")
            cur = current_alerts(alerts_df, now)
            feed = delay_service.feed_from_routes(live["routes"])
            assessed = delay_service.assess_alerts([a for a in cur if a.get("active_now")], model, now, feed)
            expected.append(_jsonable({
                "name": name, "now": now, "feed": feed,
                "live": {k: live[k] for k in ("generated_at", "generated_ts", "feeds", "trains_total", "trains_scheduled_not_started", "trains_matched",
                                              "summary", "routes", "alerts", "track_changes", "incidents_developing", "positions")},
                "current": cur, "assessed": assessed,
            }))
        (out / "polls.json").write_text(json.dumps({"feed": FEED, "service_date": DAY.isoformat(), "polls": polls}, indent=0))
        units = _jsonable(unit_cases(moments[2][1], static))
        (out / "expected.json").write_text(json.dumps({"moments": expected, "units": units}, indent=0))
        print(f"units: {len(units)} assess_alert cases, phases {sorted({u['assessment']['phase'] for u in units})}, statuses {sorted({u['assessment']['status'] for u in units})}")
        for m, e in zip(moments, expected):
            r = e["live"]
            print(f"{m[0]}: now={m[1]:.0f} trains={r['trains_total']} not_started={r['trains_scheduled_not_started']} matched={r['trains_matched']} "
                  f"summary={r['summary']} alerts={len(r['alerts'])} assessed={[(a['alert_id'], a['phase'], a['status']) for a in e['assessed']]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
