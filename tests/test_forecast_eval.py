"""Live projections are recorded per snapshot and scored against the arrivals observed afterwards."""
from __future__ import annotations

import pandas as pd

from mta_delay_insights.realtime import build_live
from mta_delay_insights.realtime.evaluate import evaluate_projections, projections_from_live, summarize_forecast_eval
from pipeline import lib
from tests.test_positions import _snapshot


def test_projections_are_scored_against_observed_arrivals(static, tmp_path):
    sim, now, feeds, held = _snapshot(static, hold_sec=400)
    targets = {"targets": [{"id": "gc", "station": "Grand Central", "direction": "N", "routes": ["6", "4"]}], "upstream_stops": 3}
    _, _, resolved = lib.stops_and_feeds(static, targets)
    for t in resolved:
        rr = lib.resolve_target(static, t); t["upstream"], t["terminals"] = rr["upstream"], rr["terminals"]
    live = build_live(feeds, None, static, resolved, {}, now)
    proj = projections_from_live(live)
    assert proj and all(p["stop_id"] == "631N" for p in proj)
    assert any(p["sim_eta_ts"] is not None for p in proj), "simulation projections should be attached"
    assert any(p["holding"] for p in proj) and any(p["hold_eta_ts"] is not None for p in proj)
    # "what happened": the synthetic truth at the platform
    truth = sim.arrivals[(sim.arrivals["stop_id"] == "631N") & (sim.arrivals["arrival_ts"] > now - 600)]
    ev = evaluate_projections(pd.DataFrame(proj), truth)
    assert len(ev) >= len(proj) * 0.6
    assert ev["feed_err_sec"].abs().median() < 900 and ev["sim_err_sec"].dropna().abs().median() < 900
    # the held train's feed ETA was made optimistic: its feed error must be negative (arrived after the promise)
    row = ev[ev["trip_id"] == held]
    assert not row.empty and row["feed_err_sec"].iloc[0] < 0
    summary = summarize_forecast_eval(ev)
    assert summary["n"] == len(ev) and summary["by_horizon"] and summary["overall"]["feed"]["n"] == len(ev)
    assert {c["corroboration"] for c in summary["corroboration"]} & {"agree", "feed_optimistic", "position_unknown", "no_position"}
    assert summary["held"]["n"] >= 1
    # round trip through the data branch
    lib.save_forecast_eval(tmp_path, ev)
    back = lib.load_forecast_eval(tmp_path)
    assert len(back) == len(ev) and set(back.columns) >= {"made_ts", "trip_id", "feed_err_sec", "sim_err_sec"}
    assert summarize_forecast_eval(pd.DataFrame())["n"] == 0


def test_evaluate_projections_multiday_trip_id_and_parquet_float64():
    import numpy as np
    day1 = 1_760_000_000.0
    day2 = day1 + 86400.0
    # Recurring daily trip_id on day 1 and day 2, plus an orphan day-1 forecast whose only arrival is day 2
    proj = pd.DataFrame([
        {"made_ts": day1, "target_id": "gc", "stop_id": "631N", "trip_id": "080000_6..N01R", "route_id": "6",
         "horizon_sec": 300.0, "feed_eta_ts": day1 + 300.0, "model_eta_ts": day1 + 320.0, "model_source": "learned",
         "sim_eta_ts": day1 + 315.0, "hold_eta_ts": None, "corroboration": "agree", "holding": False, "stalled": False,
         "stops_away": 2, "eta_lo_ts": day1 + 260.0, "eta_hi_ts": day1 + 400.0, "client_eta_ts": day1 + 310.0},
        {"made_ts": day2, "target_id": "gc", "stop_id": "631N", "trip_id": "080000_6..N01R", "route_id": "6",
         "horizon_sec": -20.0, "feed_eta_ts": day2 - 20.0, "model_eta_ts": day2 + 10.0, "model_source": "learned",
         "sim_eta_ts": day2 + 5.0, "hold_eta_ts": None, "corroboration": "agree", "holding": True, "stalled": False,
         "stops_away": 0, "eta_lo_ts": day2 - 40.0, "eta_hi_ts": day2 + 80.0, "client_eta_ts": day2 + 15.0},
        {"made_ts": day1, "target_id": "gc", "stop_id": "631N", "trip_id": "090000_6..N01R", "route_id": "6",
         "horizon_sec": 300.0, "feed_eta_ts": day1 + 300.0, "model_eta_ts": day1 + 300.0, "model_source": "learned",
         "sim_eta_ts": day1 + 300.0, "hold_eta_ts": None, "corroboration": "agree", "holding": False, "stalled": False,
         "stops_away": 2, "eta_lo_ts": day1 + 240.0, "eta_hi_ts": day1 + 360.0, "client_eta_ts": day1 + 300.0},
    ])
    arr = pd.DataFrame([
        {"trip_id": "080000_6..N01R", "stop_id": "631N", "arrival_ts": day1 + 330.0},
        {"trip_id": "080000_6..N01R", "stop_id": "631N", "arrival_ts": day2 + 25.0},
        {"trip_id": "090000_6..N01R", "stop_id": "631N", "arrival_ts": day2 + 330.0},  # next day only: > +7200s -> must NOT match day 1!
    ])
    ev = evaluate_projections(proj, arr)
    assert len(ev) == 2
    assert ev["feed_err_sec"].abs().max() < 60.0
    # Simulate Parquet float64 / NaN coercion on holding and stalled (data/lake/forecast_eval schema)
    ev_pq = ev.copy()
    ev_pq["holding"] = pd.Series([0.0, 1.0], dtype="float64")
    ev_pq["stalled"] = pd.Series([np.nan, 0.0], dtype="float64")
    s = summarize_forecast_eval(ev_pq)
    assert s["n"] == 2 and s["days"] == 2 and s["held"]["n"] == 1
    assert s["overall"]["client"]["n"] == 2 and s["overall"]["client"]["mae_sec"] < 25.0
    assert s["overall"]["interval"]["n"] == 2 and s["overall"]["interval"]["coverage"] == 1.0
    # Negative horizon lands in its own <0 bucket (horizon_lo_sec=None, horizon_hi_sec=0), not >=3600
    assert any(b["horizon_lo_sec"] is None and b["horizon_hi_sec"] == 0 for b in s["by_horizon"])
