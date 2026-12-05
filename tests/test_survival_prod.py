"""Production tests for Covariate-Conditioned Discrete-Time Survival Hazard models:
  - Left-truncated, right-censored discrete logistic hazard fitting & compact JSON (< 15 KB)
  - Zero-dependency runtime scorer (score_logistic_hazard) parity & bounds
  - pipeline/delay_model.py + realtime/delay_service.py integration & seamless KM fallback
  - realtime/client_model.py fit_hold_hazard / fit_stall_hazard / remaining_hold_hazard & fallback
"""
from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from mta_delay_insights.analysis import delay_lifecycle as dl
from mta_delay_insights.analysis import survival_hazard as sh
from mta_delay_insights.realtime import client_model as cm
from mta_delay_insights.realtime import delay_service as ds
from mta_delay_insights.sources.gtfs_static import NY_TZ
from pipeline import delay_model as dm


def test_discrete_logistic_hazard_fit_serialize_and_zero_dep_scoring():
    rng = np.random.default_rng(123)
    n = 360
    t0 = 1_760_000_000.0
    # Two strong covariates: x_fast increases clearance hazard, x_slow lowers clearance hazard
    x_fast = rng.integers(0, 2, size=n).astype(float)
    x_slow = rng.normal(0.0, 1.0, size=n)
    lin_rate = np.exp(-2.8 + 1.4 * x_fast - 0.8 * x_slow)
    # Left-truncated at 120s (entry_sec=120) with geometric/exponential excess and ~15% right-censoring
    entry = np.full(n, 120.0)
    raw_extra = rng.exponential(scale=60.0 / lin_rate)
    true_dur = entry + raw_extra
    cens_time = rng.uniform(180.0, 2400.0, size=n)
    is_cens = rng.random(n) < 0.15
    obs_dur = np.where(is_cens, np.minimum(true_dur, cens_time), true_dur)
    ev = np.where(is_cens & (cens_time < true_dur), 0, 1)
    max_h = 3600.0
    ev = np.where(obs_dur >= max_h, 0, ev).astype(np.int32)
    obs_dur = np.minimum(obs_dur, max_h)

    df = pd.DataFrame({
        "start_ts": t0 + np.arange(n) * 300.0,
        "entry_sec": entry,
        "duration_sec": obs_dur,
        "event": ev,
        "x_fast": x_fast,
        "x_slow": x_slow,
    })

    # Strict chronological out-of-sample evaluation: covariate logistic hazard beats Marginal KM!
    res = sh.evaluate_survival_model(
        df, covariates=["x_fast", "x_slow"], bin_sec=60.0, n_bins=60,
        eval_horizons_sec=(300.0, 600.0, 1200.0), backend="logistic", seed=7,
    )
    assert res["status"] == "ok"
    assert res["c_index_model"] > 0.72 and res["c_index_model"] > res["c_index_km"] + 0.15
    assert res["mean_ipcw_brier_model"] < res["mean_ipcw_brier_km"]
    assert res["loglik_per_event_model"] > res["loglik_per_event_km"]

    # Compact JSON serialization (< 15 KB!) and exact round-trip
    mdl: sh.DiscreteSurvivalHazardModel = res["model"]
    payload = mdl.to_dict()
    raw_json = json.dumps(payload)
    assert len(raw_json.encode("utf-8")) < 15_000
    assert sh.is_valid_hazard_payload(payload)
    restored = sh.DiscreteSurvivalHazardModel.from_dict(json.loads(raw_json))

    # Zero-dep scorer vs restored batch predict_hazards at exact integer bin boundary
    probe_fast = {"x_fast": 1.0, "x_slow": -1.0}
    probe_slow = {"x_fast": 0.0, "x_slow": 1.5}
    sc_fast = sh.score_logistic_hazard(payload, probe_fast, elapsed_sec=120.0, horizons_sec=(300.0, 600.0, 1200.0))
    sc_slow = sh.score_logistic_hazard(payload, probe_slow, elapsed_sec=120.0, horizons_sec=(300.0, 600.0, 1200.0))
    assert 0.0 <= sc_fast["p_clear_300s"] <= sc_fast["p_clear_600s"] <= sc_fast["p_clear_1200s"] <= 1.0
    assert sc_fast["p_clear_600s"] > sc_slow["p_clear_600s"] + 0.25
    assert sc_fast["expected_remaining_sec"] < sc_slow["expected_remaining_sec"]
    assert 0.0 <= sc_fast["p50_remaining_sec"] <= sc_fast["p90_remaining_sec"]

    batch_h = restored.predict_hazards(pd.DataFrame([probe_fast, probe_slow]))
    batch_sum = sh.conditional_survival_summary(batch_h, bin_sec=60.0, elapsed_sec=120.0, horizons_sec=(300.0, 600.0, 1200.0))
    assert sc_fast["p_clear_600s"] == pytest.approx(float(batch_sum["p_clear_600s"].iloc[0]), abs=1e-4)
    assert sc_slow["p_clear_600s"] == pytest.approx(float(batch_sum["p_clear_600s"].iloc[1]), abs=1e-4)

    # Missing/NaN covariates impute cleanly to standardized 0 without raising
    sc_miss = sh.score_logistic_hazard(payload, {"x_fast": None, "x_slow": float("nan")}, elapsed_sec=180.0)
    assert np.isfinite(sc_miss["expected_remaining_sec"]) and 0.0 <= sc_miss["p_clear_1800s"] <= 1.0


def test_delay_model_and_delay_service_hazard_scoring_and_km_fallback():
    rng = np.random.default_rng(7)
    t0 = datetime(2026, 9, 1, 7, 0, tzinfo=NY_TZ).timestamp()
    rows = []
    # 120 chronological alerts: signal (~18m), rolling_stock (~45m), track (~110m), with 10% right-censoring
    causes = ["signal", "rolling_stock", "track"]
    for i in range(120):
        start = t0 + i * 5400.0
        cause = causes[i % 3]
        dur = float(
            rng.uniform(10.0, 26.0) if cause == "signal"
            else (rng.uniform(35.0, 58.0) if cause == "rolling_stock" else rng.uniform(85.0, 150.0))
        )
        cens = bool(i % 10 == 9)
        if cens:
            dur = min(dur, 40.0)
        rows.append({
            "alert_id": f"al_{i}", "alert_type": "Delays", "planned": False, "cause_category": cause,
            "created_at": start, "updated_at": start + dur * 60.0, "active_start": start, "active_end": None,
            "routes": ["6"] if cause == "signal" else ["A", "C", "E"], "stops": [],
            "header": f"Delays due to {cause}", "description": "", "last_seen_ts": start + dur * 60.0,
        })
    windows = [(t0 - 300.0, t0 + 125 * 5400.0)]
    ev = dl.live_events(pd.DataFrame(rows), windows=windows)

    # Fit compact hazard model (< 15 KB JSON)
    hz = dm.fit_alert_hazard_model(ev)
    assert hz is not None and sh.is_valid_hazard_payload(hz)
    assert len(json.dumps(hz).encode("utf-8")) < 15_000

    # Holdout reports BOTH KM and hazard_model IPCW Brier / ECE / C-index
    ho = dm.evaluate_holdout(ev)
    assert ho["status"] == "ok"
    assert ho["km"] is not None and ho["hazard_model"] is not None
    assert ho["km"]["c_index"] > 0.70 and ho["hazard_model"]["c_index"] > 0.70
    assert ho["hazard_model"]["by_horizon"]["30"]["brier"] < ho["hazard_model"]["by_horizon"]["30"]["base_brier"]
    assert ho["km"]["by_horizon"]["30"]["brier"] < ho["km"]["by_horizon"]["30"]["base_brier"]

    # Build full delay_model.json with BOTH KM curves and hazard_model
    tables = dl.lifecycle_tables(ev)
    model_with_hz = dl.build_model(tables, {"n_measured": 0}, t0 + 125 * 5400.0, {"store": "test"})
    model_with_hz["hazard_model"] = hz
    model_with_hz["holdout"] = ho

    # Report renders both KM and Logistic Hazard rows
    md = dm.report(model_with_hz, ev, pd.DataFrame(), {"store": "test", "windows": 1, "polling_hours": 180.0,
                                                       "first_day": "2026-09-01", "last_day": "2026-09-09", "prewarn_days": 0})
    assert "Logistic Hazard" in md and "Kaplan-Meier" in md

    # delay_service.assess_alert uses hazard_model when present
    now = t0 + 125 * 5400.0
    a_sig = {"alert_id": "live_sig", "alert_type": "Delays", "routes": ["6"], "cause_category": "signal",
             "header": "[6] delays due to signal problems", "created_at": now - 300.0, "active_start": now - 300.0, "active_end": None}
    a_trk = {"alert_id": "live_trk", "alert_type": "Delays", "routes": ["A", "C", "E"], "cause_category": "track",
             "header": "[A][C][E] delays due to track work", "created_at": now - 300.0, "active_start": now - 300.0, "active_end": None}
    r_sig = ds.assess_alert(a_sig, model_with_hz, now)
    r_trk = ds.assess_alert(a_trk, model_with_hz, now)
    assert r_sig["basis"] == "hazard (signal)" and r_trk["basis"] == "hazard (track)"
    assert r_sig["p_clear_30"] > r_trk["p_clear_30"] + 0.30
    assert r_sig["expected_remaining_min"] < r_trk["expected_remaining_min"]

    # Seamless fallback to KM curves when hazard_model is absent or malformed
    model_km_only = dict(model_with_hz)
    model_km_only.pop("hazard_model")
    r_km = ds.assess_alert(a_sig, model_km_only, now)
    assert not r_km["basis"].startswith("hazard") and 0.0 <= r_km["p_clear_30"] <= 1.0

    model_bad_hz = {**model_km_only, "hazard_model": {"type": "broken"}}
    r_bad = ds.assess_alert(a_sig, model_bad_hz, now)
    assert r_bad["p_clear_30"] == r_km["p_clear_30"] and r_bad["basis"] == r_km["basis"]


def test_client_model_hold_and_stall_hazard_scoring_and_fallback(static):
    rng = np.random.default_rng(99)
    n = 240
    t0 = datetime(2026, 9, 10, 8, 0, tzinfo=NY_TZ).timestamp()
    # Synthetic interior holds at 632N (short when no alert ~210s, long when active alert ~780s)
    # Plus 20 terminal holds at 635N (origin of route 6) that MUST be excluded!
    routes = ["6"] * n
    stops = ["632N"] * n
    ts_start = np.array([t0 + i * 1800.0 for i in range(n)], dtype=float)
    has_alert = np.array([1 if i % 2 == 1 else 0 for i in range(n)])
    dwell_sec = np.where(has_alert == 1, rng.uniform(500.0, 1100.0, size=n), rng.uniform(160.0, 290.0, size=n))
    holds = pd.DataFrame({
        "trip_key": [f"h_{i}" for i in range(n)],
        "route_id": routes,
        "direction": ["N" if i % 3 else "S" for i in range(n)],
        "stop_id": stops,
        "stopped_from_ts": ts_start,
        "stopped_to_ts": ts_start + dwell_sec,
        "dwell_sec": dwell_sec,
        "polls": [3] * n,
    })
    # Add terminal holds that fit_hold_hazard MUST drop
    term_stop = static.canonical_stop_sequence("6", "N")[0]
    term_holds = holds.head(20).copy()
    term_holds["trip_key"] = "term_" + term_holds["trip_key"]
    term_holds["stop_id"] = term_stop
    term_holds["dwell_sec"] = 3000.0
    holds_all = pd.concat([holds, term_holds], ignore_index=True)

    # Active unplanned alerts aligned with has_alert == 1 rows
    al_rows = [{
        "alert_id": f"al_{i}", "planned": False, "routes": ["6"],
        "active_start": ts_start[i] - 120.0, "active_end": ts_start[i] + 120.0, "last_seen_ts": ts_start[i] + 120.0,
    } for i in range(n) if has_alert[i] == 1]
    alerts_df = pd.DataFrame(al_rows)

    hold_hz = cm.fit_hold_hazard(holds_all, static, alerts=alerts_df)
    assert hold_hz is not None and sh.is_valid_hazard_payload(hold_hz)
    assert hold_hz["n_train"] == n, "terminal holds must be excluded"
    assert len(json.dumps(hold_hz).encode("utf-8")) < 15_000

    # Synthetic tunnel stall k=1 rows (outdoor/river crossings stall longer)
    k1_df = pd.DataFrame({
        "t": ts_start,
        "k": 1,
        "route_id": routes,
        "direction": ["N"] * n,
        "u": stops,
        "delta_sec": np.where(has_alert == 1, rng.uniform(450.0, 950.0, size=n), rng.uniform(140.0, 260.0, size=n)),
        "frac_outdoor_ahead": has_alert.astype(float),
        "cbtc_frac_ahead": np.zeros(n),
        "n_river_crossings_ahead": has_alert.astype(float),
        "sched_run_sec": np.full(n, 120.0),
        "hour_sin": np.sin(2 * np.pi * (np.arange(n) % 24) / 24.0),
        "hour_cos": np.cos(2 * np.pi * (np.arange(n) % 24) / 24.0),
        "peak": np.zeros(n),
        "weekend": np.zeros(n),
        "alert_active": has_alert.astype(float),
        "precip_3h_mm": np.zeros(n),
        "snow_cm": np.zeros(n),
    })
    stall_hz = cm.fit_stall_hazard(k1_df)
    assert stall_hz is not None and sh.is_valid_hazard_payload(stall_hz)
    assert len(json.dumps(stall_hz).encode("utf-8")) < 15_000

    # Build client model dict containing hold_survival + hold_hazard + stall_hazard
    surv = cm.fit_hold_survival(holds_all, static)
    cmodel = {
        "version": cm.VERSION,
        "eta_calibration": cm.fit_eta_calibration(None, None),
        "hold_survival": surv,
        "hold_hazard": hold_hz,
        "stall_hazard": stall_hz,
        "lateness_carry": cm.fit_lateness_carry(None, static),
    }

    # Covariate-conditioned scoring distinguishes alert_active=1 vs alert_active=0
    cov_calm = sh.hold_covariates_from_record("6", "N", t0, alert_active=0.0)
    cov_alert = sh.hold_covariates_from_record("6", "N", t0, alert_active=1.0)
    r_calm = cm.remaining_hold_hazard(cmodel, 150.0, covariates=cov_calm, kind="hold")
    r_alert = cm.remaining_hold_hazard(cmodel, 150.0, covariates=cov_alert, kind="hold")
    assert 0.0 <= r_calm["p50"] <= r_calm["p90"] <= cm.MAX_P90_REMAINING_SEC
    assert 0.0 <= r_calm["clears_2min"] <= 1.0
    assert r_alert["expected"] > r_calm["expected"] + 120.0
    assert r_calm["clears_2min"] > r_alert["clears_2min"]

    # Tunnel stall scoring uses stall_hazard
    s_calm = cm.remaining_hold_hazard(cmodel, 150.0, covariates={**cov_calm, "stop_outdoor": 0.0, "n_river_cross": 0.0}, kind="stall")
    s_alert = cm.remaining_hold_hazard(cmodel, 150.0, covariates={**cov_alert, "stop_outdoor": 1.0, "n_river_cross": 1.0}, kind="stall")
    assert s_alert["expected"] > s_calm["expected"] + 120.0

    # Clean fallback to KM hold_survival when covariates are None OR hold_hazard is absent
    km_ref = cm.remaining_hold(surv, 240.0)
    assert cm.remaining_hold_hazard(cmodel, 240.0, covariates=None) == km_ref
    assert cm.remaining_hold_hazard({"hold_survival": surv}, 240.0, covariates=cov_alert) == km_ref

    # predict_train uses hold_hazard when train carries covariates, and matches KM bit-for-bit when absent!
    line = {"stops": [f"S{i}" for i in range(6)], "run_sec": [100] * 5}
    base_train = {
        "trip_id": "t1", "route": "6", "next_idx": 1,
        "points": [[i, t0 + 60 + (i - 1) * 100] for i in range(1, 6)],
        "lateness_sec": 0.0, "effective_lateness_sec": 0.0, "sched_ts": t0 + 60,
        "position": {"status": "STOPPED_AT", "since_sec": 180.0, "holding": True, "stalled": False},
    }
    p_km = cm.predict_train(base_train, line, cmodel, t0)
    assert p_km["hold_extra_sec"] == pytest.approx(cm.remaining_hold(surv, 180.0)["expected"])
    p_calm = cm.predict_train({**base_train, "covariates": cov_calm}, line, cmodel, t0)
    p_alert = cm.predict_train({**base_train, "covariates": cov_alert}, line, cmodel, t0)
    assert p_alert["hold_extra_sec"] > p_calm["hold_extra_sec"] + 120.0
