"""Exact train-serve parity tests between batch feature building (models/features.py) and live serving
(realtime/learned.py, realtime/status.py, realtime/server.py)."""
from __future__ import annotations

from datetime import datetime, timedelta
import time

import numpy as np
import pandas as pd

from mta_delay_insights import synthetic
from mta_delay_insights.models import (
    ArrivalModel,
    LiveFeedFusionModel,
    build_training_rows,
    train_arrival_model,
)
from mta_delay_insights.models.features import batch_live_features
from mta_delay_insights.realtime.learned import LearnedContext
from mta_delay_insights.realtime.server import LiveState
from mta_delay_insights.realtime.status import LiveTrain
from mta_delay_insights.storage.db import Store
from pipeline.benchmark import run_track2_parity
from tests.conftest import START


def _sim(static, days=4):
    sc = synthetic.Scenario("p", START, START + timedelta(days=1), START + timedelta(days=days),
                            issues=list(synthetic.SCENARIOS["mixed"]), directions=("N",))
    return synthetic.simulate(static, sc)


def test_learned_context_computes_sched_headway_and_uses_sched_trip_id(static):
    sim = _sim(static, days=3)
    rows = build_training_rows(sim.arrivals, static, sim.alerts, sim.weather_daily, k_set=(1, 2, 3))
    model = train_arrival_model(rows, max_iter=40, importance=False)

    store = Store(":memory:")
    store.insert_arrivals(sim.arrivals)
    # Pick a real trip mid-day
    a = sim.arrivals[sim.arrivals["route_id"].astype(str) == "6"].sort_values(["trip_key", "arrival_ts"])
    tk = a["trip_key"].unique()[len(a["trip_key"].unique()) // 2]
    g = a[a["trip_key"] == tk].sort_values("arrival_ts")
    sd_str, _, trip_id = tk.partition("|")
    sd = datetime.strptime(sd_str, "%Y%m%d").date()
    u_row = g.iloc[2]
    now = float(u_row["arrival_ts"])
    upcoming = [(str(r.stop_id), float(r.arrival_ts)) for r in g.iloc[3:].itertuples(index=False)]

    # 1) Normal trip_id match -> sched_headway_sec MUST be finite (not hardcoded NaN!)
    train = LiveTrain(trip_id=trip_id, route_id="6", direction="N", start_date=sd_str, feed="1234567S",
                      stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
                      service_date=sd, started=True)
    lctx = LearnedContext(model, store, static, now=now, alerts_df=sim.alerts, weather_daily=sim.weather_daily)
    st_row = lctx.state_for(train, upcoming[1][0])
    assert st_row is not None
    assert np.isfinite(st_row["sched_headway_sec"]) and st_row["sched_headway_sec"] > 0
    assert np.isfinite(st_row["headway_ratio"]) or np.isnan(st_row["gap_ahead_sec"])
    assert np.isfinite(st_row["sched_sec_per_stop"]) and np.isfinite(st_row["log_sched_run"])
    assert st_row["route_arrivals_30"] >= 0.0

    # 2) Nearest-matched trip (rt trip_id not in timetable, static trip id in sched_trip_id)
    static_tid = static.match_trip(trip_id, sd)
    assert static_tid is not None
    train_nearest = LiveTrain(trip_id="SUPPLEMENT_999999_6..N01R", route_id="6", direction="N", start_date=sd_str,
                              feed="1234567S", stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
                              lateness_sec=30.0, sched_matched=True, sched_trip_id=static_tid, sched_method="nearest",
                              service_date=sd, started=True)
    lctx2 = LearnedContext(model, store, static, now=now, alerts_df=sim.alerts, weather_daily=sim.weather_daily)
    st2 = lctx2.state_for(train_nearest, upcoming[1][0])
    assert st2 is not None, "LearnedContext must resolve schedules via train.sched_trip_id when trip_id is absent"
    assert np.isfinite(st2["sched_headway_sec"])
    store.close()


def test_recent_filters_confidence_bounds_dedups_and_returns_zero_route_count(static):
    sim = _sim(static, days=2)
    t_lo = float(sim.arrivals["arrival_ts"].min())
    a = sim.arrivals[sim.arrivals["arrival_ts"] <= t_lo + 4 * 3600].copy()
    # Inject low-confidence rows, extreme >5400s lateness rows, and duplicate (trip_key, stop_id) rows
    low_conf = a.iloc[[0]].copy()
    low_conf["trip_key"] = "LOWCONF|x"
    low_conf["confidence"] = 0.2
    bad_late = a.iloc[[1]].copy()
    bad_late["trip_key"] = "BADLATE|x"
    bad_late["arrival_ts"] = bad_late["arrival_ts"] + 9000.0  # > 5400s late
    dup = a.iloc[[2]].copy()
    dirty = pd.concat([a, low_conf, bad_late, dup], ignore_index=True)

    store = Store(":memory:")
    store.insert_arrivals(dirty)
    now = float(a["arrival_ts"].max())
    lctx = LearnedContext(ArrivalModel(), store, static, now=now)
    rec = lctx.recent()
    assert "LOWCONF|x" not in set(rec["trip_key"])
    assert "BADLATE|x" not in set(rec["trip_key"])
    assert not rec.duplicated(["trip_key", "stop_id"]).any()
    assert ((rec["lateness_sec"] > -900) & (rec["lateness_sec"] < 5400)).all()

    # For a route with zero recent arrivals, route_arrivals_30 must be 0.0 (not NaN!)
    g6 = a[a["route_id"].astype(str) == "6"].sort_values("arrival_ts")
    tk = g6["trip_key"].iloc[-1]
    sub = g6[g6["trip_key"] == tk].sort_values("arrival_ts")
    sd_str, _, trip_id = tk.partition("|")
    sd = datetime.strptime(sd_str, "%Y%m%d").date()
    upcoming = [(str(r.stop_id), float(r.arrival_ts)) for r in sub.iloc[1:].itertuples(index=False)]
    # Pretend train is on direction "S" (which has 0 arrivals in store)
    tr = LiveTrain(trip_id=trip_id, route_id="6", direction="S", start_date=sd_str, feed="1234567S",
                   stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
                   service_date=sd, started=True)
    ts = lctx.train_state(tr)
    assert ts is not None and ts["n_route"] == 0.0
    store.close()


def test_position_lateness_override_updates_momentum_and_k_off_zero_alignment(static):
    sim = _sim(static, days=2)
    store = Store(":memory:")
    store.insert_arrivals(sim.arrivals)
    a = sim.arrivals[sim.arrivals["route_id"].astype(str) == "6"].sort_values(["trip_key", "arrival_ts"])
    tk = a["trip_key"].unique()[len(a["trip_key"].unique()) // 2]
    g = a[a["trip_key"] == tk].sort_values("arrival_ts")
    sd_str, _, trip_id = tk.partition("|")
    sd = datetime.strptime(sd_str, "%Y%m%d").date()
    u_row = g.iloc[4]
    now = float(u_row["arrival_ts"]) + 30.0
    upcoming = [(str(r.stop_id), float(r.arrival_ts)) for r in g.iloc[5:].itertuples(index=False)]

    # Active hold: position_lateness_sec is +400s beyond observed arrival lateness
    tr_base = LiveTrain(trip_id=trip_id, route_id="6", direction="N", start_date=sd_str, feed="1234567S",
                        stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
                        service_date=sd, started=True)
    lctx = LearnedContext(ArrivalModel(), store, static, now=now)
    st_base = lctx.train_state(tr_base)
    assert st_base is not None

    tr_held = LiveTrain(trip_id=trip_id, route_id="6", direction="N", start_date=sd_str, feed="1234567S",
                        stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
                        service_date=sd, started=True, position_lateness_sec=st_base["lat_u"] + 400.0)
    lctx_h = LearnedContext(ArrivalModel(), store, static, now=now)
    st_held = lctx_h.train_state(tr_held)
    assert st_held["lat_u"] == st_base["lat_u"] + 400.0
    assert abs((st_held["mom1"] - st_base["mom1"]) - 400.0) < 1e-6, "mom1 must reflect the active hold jump"
    assert abs((st_held["mom3"] - st_base["mom3"]) - 400.0) < 1e-6, "mom3 must reflect the active hold jump"

    # k_off=0 fallback with future next_eta_ts > now + 90s must not fabricate gap_ahead_sec against past arrival
    tr_future = LiveTrain(trip_id="UNSEEN_TRIP", route_id="6", direction="N", start_date=sd_str, feed="1234567S",
                          stops=[(upcoming[0][0], now + 600.0), (upcoming[1][0], now + 720.0)],
                          next_stop_id=upcoming[0][0], next_eta_ts=now + 600.0,
                          lateness_sec=20.0, sched_trip_id=static.match_trip(trip_id, sd),
                          service_date=sd, started=True)
    lctx_f = LearnedContext(ArrivalModel(), store, static, now=now)
    st_f = lctx_f.train_state(tr_future)
    assert st_f is not None and st_f["k_off"] == 0 and st_f["gap"] is None
    store.close()


def test_live_context_populates_alerts_events_nws_climatology_and_calibrated_blend(static):
    sim = _sim(static, days=4)
    rows = build_training_rows(sim.arrivals, static, sim.alerts, sim.weather_daily, k_set=(1, 2, 3))
    model = train_arrival_model(rows, max_iter=40, importance=False)
    assert "feed_excess" not in model.features, "default state model enables live feed blending"

    t0 = float(sim.arrivals["arrival_ts"].iloc[len(sim.arrivals) // 2])
    # Live alert WITHOUT last_seen_ts and updated_at < now (previously wiped 100% to NaN!)
    live_alerts = pd.DataFrame([{"alert_id": "live1", "alert_type": "Delays", "header": "signal problem",
                                 "routes": ["6"], "active_start": t0 - 600, "active_end": None,
                                 "updated_at": t0 - 300, "cause_category": "signal"}])
    events_df = pd.DataFrame([{"ts_start": t0 - 1800, "ts_end": t0 + 1800, "kind": "street_event",
                               "weight": 0.7, "routes": ["6"], "title": "parade"}])
    nws_df = pd.DataFrame([{"onset_ts": t0 - 3600, "ends_ts": t0 + 3600, "severity": "Severe"}])
    clim = {"grid_by_route": {"6": [[1.5] * 24 for _ in range(7)]}}

    store = Store(":memory:")
    store.insert_arrivals(sim.arrivals)
    a6 = sim.arrivals[sim.arrivals["route_id"].astype(str) == "6"]
    tk = a6.iloc[len(a6) // 2]["trip_key"]
    g = a6[a6["trip_key"] == tk].sort_values("arrival_ts")
    sd_str, _, trip_id = tk.partition("|")
    sd = datetime.strptime(sd_str, "%Y%m%d").date()
    now = float(g.iloc[1]["arrival_ts"])
    upcoming = [(str(r.stop_id), float(r.arrival_ts)) for r in g.iloc[2:].itertuples(index=False)]
    tr = LiveTrain(trip_id=trip_id, route_id="6", direction="N", start_date=sd_str, feed="1234567S",
                   stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
                   service_date=sd, started=True)

    # Set timestamps aligned with `now`
    live_alerts["active_start"] = now - 600
    live_alerts["updated_at"] = now - 300
    events_df["ts_start"] = now - 1800
    events_df["ts_end"] = now + 1800
    nws_df["onset_ts"] = now - 3600
    nws_df["ends_ts"] = now + 3600

    lctx = LearnedContext(model, store, static, now=now, alerts_df=live_alerts, weather_daily=sim.weather_daily,
                          events_df=events_df, nws_df=nws_df, climatology=clim)
    row = lctx.state_for(tr, upcoming[0][0])
    X = batch_live_features([row], lctx.fctx)
    assert X["alert_active"].iloc[0] == 1.0, "live alerts without last_seen_ts must not be wiped to NaN"
    assert X["street_event_w"].iloc[0] == 0.7
    assert X["nws_any"].iloc[0] == 1.0 and X["nws_severe"].iloc[0] == 1.0
    assert X["clim_rate"].iloc[0] == 1.5

    # Calibrated feed blend runs (no dead-code blend=False!)
    p_unblended = lctx.predict(tr, upcoming[0][0], feed_spread=None)
    lctx._pred.clear()
    p_blended = lctx.predict(tr, upcoming[0][0], feed_spread=120.0, feed_bias=25.0)
    assert p_unblended["blended"] is False
    assert p_blended["blended"] is True
    assert p_blended["lo_ts"] <= p_blended["eta_ts"] <= p_blended["hi_ts"]

    # Stage 2 LiveFeedFusionModel integrates cleanly into LearnedContext.predict
    rows_with_feed = rows.copy()
    rng = np.random.default_rng(1)
    rows_with_feed["feed_excess"] = rows_with_feed["delta_sec"] + rng.normal(0, 15, len(rows_with_feed))
    fm = LiveFeedFusionModel.train(rows_with_feed, model, n_estimators=30, seed=1)
    assert fm.ready
    model.fusion_model = fm
    lctx._pred.clear()
    p_fused = lctx.predict(tr, upcoming[0][0], feed_spread=120.0)
    assert p_fused["blended"] is True and p_fused["lo_ts"] <= p_fused["eta_ts"] <= p_fused["hi_ts"]
    store.close()


def test_end_to_end_batch_vs_live_parity_gate_passes(static):
    """Track 2 Parity Gate: exact feature & prediction parity between build_training_rows and LearnedContext."""
    sim = _sim(static, days=4)
    rows = build_training_rows(sim.arrivals, static, sim.alerts, sim.weather_daily, k_set=(1, 2, 3, 5))
    model = train_arrival_model(rows, max_iter=50, importance=False)

    res = run_track2_parity(
        sim.arrivals, static, model, alerts_df=sim.alerts, weather_daily=sim.weather_daily,
        k_set=(1, 2, 3, 5), max_origins=40, parity_tol_sec=0.5,
    )
    assert res["n_paired"] >= 50
    assert res["feature_diffs"] == {}, f"unexpected train-serve feature skews: {res['feature_diffs']}"
    assert res["mae_diff_sec"] < 0.01
    assert res["max_pred_diff_sec"] < 1e-4
    assert res["parity_gate_pass"] is True


def test_server_resolves_newer_models_lake_artifact(static, tmp_path):
    """server.py must pick data/models_lake/arrival.joblib when newer than data/arrival.joblib."""
    data_dir = tmp_path / "data"
    lake_dir = data_dir / "models_lake"
    lake_dir.mkdir(parents=True)
    old_p = data_dir / "arrival.joblib"
    new_p = lake_dir / "arrival.joblib"
    old_p.write_bytes(b"old")
    time.sleep(0.02)
    new_p.write_bytes(b"new")
    st = LiveState(static, [], ["1234567S"], store=None, collect=False, learned_path=old_p)
    assert st._resolve_learned_path() == new_p
