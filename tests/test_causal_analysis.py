"""Comprehensive statistical, causal, trend, and Page CUSUM pre-warning tests."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from mta_delay_insights import config, synthetic
from mta_delay_insights.analysis import attribution as at
from mta_delay_insights.analysis import metrics as mt
from mta_delay_insights.analysis import prewarn as pw
from mta_delay_insights.analysis import significance as sg
from mta_delay_insights.analysis import transfers as trf
from mta_delay_insights.analysis import trends as tr
from mta_delay_insights.realtime.incidents import developing_incidents
from mta_delay_insights.realtime.journey import LegSpec
from mta_delay_insights.sources.gtfs_static import NY_TZ, service_midnight
from mta_delay_insights.storage.db import ARRIVAL_COLUMNS, DWELL_COLUMNS, Store
from pipeline import stations as st_mod
from tests.conftest import START


# --------------------------------------------------------------------------- #
# 1. Day-Clustered Block Bootstrap, BH-FDR, Rider Impact, Severity Calibration
# --------------------------------------------------------------------------- #
def test_day_clustered_block_bootstrap_vs_iid_on_autocorrelated_delays():
    """Autocorrelated within-day delays inflate IID false positives; day-clustered bootstrap corrects SE 3-4x."""
    rng = np.random.default_rng(123)
    n_days = 12
    n_per_day = 30
    days_w = np.repeat([f"2026-09-{d:02d}" for d in range(1, n_days + 1)], n_per_day)
    days_b = np.repeat([f"2026-08-{d:02d}" for d in range(1, n_days + 1)], n_per_day)

    def _sim_clustered(r: np.random.Generator) -> np.ndarray:
        vals = []
        for _ in range(n_days):
            day_shock = r.normal(0.0, 50.0)
            x = np.zeros(n_per_day)
            e = r.normal(0.0, 10.0, n_per_day)
            for i in range(n_per_day):
                x[i] = (0.8 * x[i - 1] if i > 0 else 0.0) + e[i]
            vals.append(day_shock + x)
        return np.concatenate(vals)

    w = _sim_clustered(rng)
    b = _sim_clustered(rng)
    iid_res = sg.bootstrap_mean_diff_test(w, b, n_iter=1000, seed=7)
    blk_res = sg.bootstrap_mean_diff_test(w, b, n_iter=1000, seed=7, blocks_a=days_w, blocks_b=days_b)
    assert blk_res["block_bootstrap"] is True and blk_res["method"] in ("day_cluster", "day_cluster_stratified")
    assert blk_res["n_blocks_a"] == n_days and blk_res["n_blocks_b"] == n_days
    iid_width = iid_res["ci_hi"] - iid_res["ci_lo"]
    blk_width = blk_res["ci_hi"] - blk_res["ci_lo"]
    assert blk_width > 2.5 * iid_width, f"expected cluster CI >> IID CI ({blk_width:.1f} vs {iid_width:.1f})"

    # Verify FPR across 80 null trials: IID falsely triggers >> 25%, day-clustered stays well calibrated
    iid_fp = 0
    blk_fp = 0
    for trial in range(80):
        wt = _sim_clustered(rng)
        bt = _sim_clustered(rng)
        ri = sg.bootstrap_mean_diff_test(wt, bt, n_iter=400, seed=trial)
        rb = sg.bootstrap_mean_diff_test(wt, bt, n_iter=400, seed=trial, blocks_a=days_w, blocks_b=days_b)
        if ri["ci_lo"] > 0 or ri["ci_hi"] < 0:
            iid_fp += 1
        if (rb["ci_lo"] > 0 or rb["ci_hi"] < 0) and rb["p_value"] < 0.05:
            blk_fp += 1
    assert iid_fp / 80 > 0.35
    assert blk_fp / 80 <= 0.12

    # Graceful fallback when fewer than 3 days exist in synthetic tests
    few_days = np.repeat(["2026-09-01", "2026-09-02"], 10)
    fb = sg.bootstrap_mean_diff_test(rng.normal(10, 2, 20), rng.normal(0, 2, 20),
                                     n_iter=300, seed=7, blocks_a=few_days, blocks_b=few_days)
    assert np.isfinite(fb["diff"]) and fb["ci_lo"] > 0 and fb["method"] == "moving_block"


def test_benjamini_hochberg_fdr_control_and_catalog_fdr():
    """BH-FDR controls false discovery rate < 5% across 100 null hypotheses and 950-platform catalogs."""
    # Exact monotonic step-up check + NaN preservation
    qs = sg.benjamini_hochberg([0.001, 0.04, 0.5, float("nan"), 0.02])
    assert qs[0] == pytest.approx(0.004)
    assert qs[4] == pytest.approx(0.04)
    assert qs[1] == pytest.approx(0.0533333333, rel=1e-4)
    assert qs[2] == pytest.approx(0.5)
    assert np.isnan(qs[3])
    assert sg.benjamini_hochberg([]) == []

    # 200 trials x 100 null p-values: BH-FDR FWER/FDR < 5% (unadjusted averages 5 false positives/trial)
    rng = np.random.default_rng(7)
    n_trials = 200
    fdr_any_fp = 0
    raw_fps = []
    for _ in range(n_trials):
        p = rng.uniform(0.0, 1.0, 100)
        q = sg.benjamini_hochberg(p)
        raw_fps.append(int((p < 0.05).sum()))
        if any(qv < 0.05 for qv in q):
            fdr_any_fp += 1
    assert np.mean(raw_fps) > 3.5
    assert fdr_any_fp / n_trials <= 0.08  # exact FWER=0.05 under global null

    # 950-platform nightly catalog FDR: ~945 null platforms + 5 truly degraded platforms
    p_null = rng.uniform(0.0, 1.0, 945)
    p_true = np.array([1e-6, 5e-6, 1e-5, 2e-5, 3e-5])
    stations = []
    for i, pv in enumerate(np.concatenate([p_true, p_null])):
        stations.append({
            "stop_id": f"S{i:03d}N",
            "status": "ok",
            "min_p_value": float(pv),
            "has_worse": bool(pv < 0.05),
            "severity": {"score": 55.0 if pv < 0.05 else 0.0, "label": "high" if pv < 0.05 else "none"},
        })
    meta = st_mod.apply_catalog_fdr(stations, alpha=0.05)
    assert meta["n_tested"] == 950
    # All 5 truly degraded platforms survive BH-FDR
    assert all(stations[i]["fdr_significant"] is True for i in range(5))
    # Null platforms: almost zero false positives (old unadjusted had ~47 false positives out of 945!)
    null_fp = sum(1 for s in stations[5:] if s["fdr_significant"])
    assert null_fp <= 2
    # Suppressed null platforms have severity dampened to 0 while preserving raw_score
    suppressed = [s for s in stations[5:] if s["min_p_value"] < 0.05 and not s["fdr_significant"]]
    assert suppressed and all(s["severity"]["score"] == 0.0 and s["severity"]["raw_score"] == 55.0 for s in suppressed)


def test_signed_rider_impact_zero_bias_and_calibrated_severity():
    """Summing signed hourly deltas before clipping removes positive noise bias; severity uses -log10(q)/4."""
    hours = list(range(24))
    # Symmetric +/- 30s alternating noise across 24 hours: true net impact = 0
    alt = [30.0 if h % 2 == 0 else -30.0 for h in hours]
    w = pd.DataFrame({"hour": hours, "apt_sec": [60.0 + d for d in alt], "lateness_mean_sec": [30.0 + d for d in alt], "n_actual": 20})
    b = pd.DataFrame({"hour": hours, "apt_sec": [60.0] * 24, "lateness_mean_sec": [30.0] * 24, "n_actual": 20})
    rp = pd.DataFrame({"hour": hours, "riders_per_hour": [2000.0] * 24})
    imp = sg.rider_impact(w, b, rp, hours, route_share=1.0)
    assert abs(imp.net_passenger_minutes_per_day) < 1e-6
    assert imp.passenger_minutes_per_day == 0.0
    assert imp.apt_passenger_minutes_per_day == 0.0 and imp.att_passenger_minutes_per_day == 0.0

    # Monte Carlo zero-mean noise: mean signed net impact ~ 0 (unbiased!)
    rng = np.random.default_rng(11)
    nets = []
    for _ in range(200):
        dw = rng.normal(0.0, 25.0, 24)
        w2 = pd.DataFrame({"hour": hours, "apt_sec": 60.0 + dw, "lateness_mean_sec": 30.0 + dw, "n_actual": 20})
        nets.append(sg.rider_impact(w2, b, rp, hours).net_passenger_minutes_per_day)
    assert abs(float(np.mean(nets))) < 1500.0  # SE ~ 350; old pre-clipped bias was > +19,000!

    # Calibrated severity_score distinguishes marginal q=0.049 from extreme q=1e-5
    c_marg = sg.Comparison("apt_sec", 90, 0, 90, 10, 170, 0.049, 0.4, 20, 20, True, "worse", q_value=0.049, fdr_significant=True)
    c_strong = sg.Comparison("apt_sec", 90, 0, 90, 70, 110, 1e-5, 0.4, 20, 20, True, "worse", q_value=1e-5, fdr_significant=True)
    s_marg, p_marg = sg.severity_score([c_marg], None)
    s_strong, p_strong = sg.severity_score([c_strong], None)
    assert p_marg["confidence"] == pytest.approx(-np.log10(0.049) / 4.0, abs=1e-3)
    assert p_strong["confidence"] == pytest.approx(1.0, abs=1e-3)
    assert s_strong - s_marg > 20.0


# --------------------------------------------------------------------------- #
# 2. Simpson's Paradox Platform Weighting & Coverage-Adjusted service_delivered
# --------------------------------------------------------------------------- #
def test_simpsons_paradox_platform_weighting_and_coverage_service_delivered():
    """Cancelled route keeps its scheduled service weight (n_sched); summarize_profile uses coverage_fraction."""
    sd = date(2026, 9, 9)
    t0 = service_midnight(sd).timestamp() + 8 * 3600
    # Route A: scheduled every 240s (15/hr), runs all 15 trains on time (hw=240, ew=120, lat=0)
    ts_a = t0 + np.arange(15) * 240.0
    # Route B: scheduled every 240s (15/hr), cancels ~70% -> only 4 trains observed (hw=900, ew=450, lat=360)
    ts_b = t0 + np.arange(4) * 900.0
    df = pd.concat([
        pd.DataFrame({
            "trip_key": [f"a{i}" for i in range(len(ts_a))], "route_id": "A", "stop_id": "631N",
            "arrival_ts": ts_a, "sched_arrival_ts": ts_a, "lateness_sec": 0.0,
            "sched_headway_sec": 240.0, "service_date": sd, "pred_drift_sec": 0.0, "confidence": 1.0,
        }),
        pd.DataFrame({
            "trip_key": [f"b{i}" for i in range(len(ts_b))], "route_id": "B", "stop_id": "631N",
            "arrival_ts": ts_b, "sched_arrival_ts": ts_b - 360.0, "lateness_sec": 360.0,
            "sched_headway_sec": 240.0, "service_date": sd, "pred_drift_sec": 0.0, "confidence": 1.0,
        }),
    ], ignore_index=True)
    flagged = mt.flag_arrivals(df)
    r_sched = pd.DataFrame([
        {"service_date": sd, "hour": 8, "route_id": "A", "n_sched": 15},
        {"service_date": sd, "hour": 8, "route_id": "B", "n_sched": 15},
    ])
    prof = mt.hourly_profile(flagged, sched_counts=r_sched)
    assert len(prof) == 1
    # Equal 50/50 scheduled weight -> expected_wait = (120 + 450) / 2 = 285s, lateness = (0 + 360) / 2 = 180s
    # (Old n_actual weighting gave ew=189.5s and lat=75.8s, hiding Route B's collapse!)
    assert prof.loc[0, "expected_wait_sec"] == pytest.approx(285.0, abs=1.0)
    assert prof.loc[0, "lateness_mean_sec"] == pytest.approx(180.0, abs=1.0)
    # Without explicit r_sched, 3600 / sched_headway_sec gives the exact same 50/50 scheduled weight!
    prof_inferred = mt.hourly_profile(flagged)
    assert prof_inferred.loc[0, "expected_wait_sec"] == pytest.approx(285.0, abs=1.0)
    assert prof_inferred.loc[0, "lateness_mean_sec"] == pytest.approx(180.0, abs=1.0)

    # Coverage-adjusted headline service_delivered on 50-minute polls (5/6 coverage)
    h0 = 1000.0 * 3600.0
    p_cov = pd.DataFrame({
        "service_date": [sd] * 4,
        "hour": [8, 9, 10, 11],
        "n_actual": [10, 10, 10, 2],       # 10/10 covered trains in hrs 8-10; 2 in excluded 10-min hr 11
        "n_sched": [12, 12, 12, 12],
        "bucket_start_ts": [h0 + i * 3600.0 for i in range(4)],
        "late_share": 0.0, "lateness_median_sec": 0.0, "lateness_mean_sec": 0.0,
        "gap_share": 0.0, "bunching_share": 0.0, "headway_cv": 0.0, "sched_headway_sec": 300.0,
        "expected_wait_sec": 150.0, "apt_sec": 0.0, "problem_share": 0.0, "pred_drift_mean_sec": 0.0,
    })
    intervals = [(h0 + i * 3600.0, h0 + i * 3600.0 + 3000.0) for i in range(3)] + [(h0 + 3 * 3600.0, h0 + 3 * 3600.0 + 600.0)]
    p_adj = mt.apply_coverage(p_cov, intervals)
    summ = mt.summarize_profile(p_adj)
    # 30 actual / (36 * 50/60 = 30 expected) = 1.00 (old raw sum gave 32/48 = 0.667!)
    assert summ["service_delivered"] == pytest.approx(1.0, abs=1e-6)


# --------------------------------------------------------------------------- #
# 3. Causal Attribution: Same-Track Stratified Merge, Per-Cause Alerts, Unconditional Upstream
# --------------------------------------------------------------------------- #
def _build_merge_frames(same_track: bool, true_merge_sec: float, peak_confound_sec: float, seed: int = 7):
    rng = np.random.default_rng(seed)
    up_rows = []
    tgt_rows = []
    days = [date(2026, 9, 7) + timedelta(days=i) for i in range(10)]
    for di, d in enumerate(days):
        mid = service_midnight(d).timestamp()
        for h in (8, 9, 12, 13, 14):
            is_peak = h in (8, 9)
            p_conf = 0.75 if is_peak else 0.15
            for k in range(12):
                sched_p = mid + h * 3600 + k * 300.0
                sched_s = sched_p + 120.0
                lat_p = float(rng.normal(20.0, 15.0))
                has_other_ahead = rng.random() < p_conf
                trk_other = "1" if same_track else "2"
                if has_other_ahead:
                    # Place route "4" train 60s before route "6"'s projected arrival at 635N
                    other_ts = sched_s + lat_p - 60.0
                    up_rows.append({
                        "trip_key": f"d{di}|4_{h}_{k}", "route_id": "4", "stop_id": "635N",
                        "arrival_ts": other_ts, "sched_arrival_ts": other_ts, "lateness_sec": 0.0,
                        "service_date": d, "actual_track": trk_other,
                    })
                delta = float(rng.normal(peak_confound_sec if is_peak else 0.0, 15.0))
                if has_other_ahead and same_track:
                    delta += true_merge_sec
                lat_s = lat_p + delta
                tk = f"d{di}|6_{h}_{k}"
                up_rows.append({
                    "trip_key": tk, "route_id": "6", "stop_id": "636N",
                    "arrival_ts": sched_p + lat_p, "sched_arrival_ts": sched_p, "lateness_sec": lat_p,
                    "service_date": d, "actual_track": "1",
                })
                up_rows.append({
                    "trip_key": tk, "route_id": "6", "stop_id": "635N",
                    "arrival_ts": sched_s + lat_s, "sched_arrival_ts": sched_s, "lateness_sec": lat_s,
                    "service_date": d, "actual_track": "1",
                })
                tgt_rows.append({
                    "trip_key": tk, "route_id": "6", "stop_id": "631N",
                    "arrival_ts": sched_s + 240.0 + lat_s, "sched_arrival_ts": sched_s + 240.0,
                    "lateness_sec": lat_s, "problem": bool(lat_s >= 120.0), "service_date": d,
                })
    return pd.DataFrame(tgt_rows), pd.DataFrame(up_rows)


def test_merge_lens_same_track_and_hour_stratification():
    """merge_lens ignores cross-track trains, eliminates peak confounding, and recovers true same-track merge delay."""
    # (a) Different physical tracks ("1" vs "2") -> ZERO merge conflict reported
    tgt_diff, up_diff = _build_merge_frames(same_track=False, true_merge_sec=0.0, peak_confound_sec=120.0)
    assert at.merge_lens(tgt_diff, up_diff, "6", ["635N", "636N"], {"4": ["635N"]}, None) == []

    # (b) Same track, ZERO true merge effect, strong peak confounding (+120s dwell in hrs 8-9 where 75% conflict)
    # Naive raw diff is ~+65s (false positive!), stratified AIPW controls for (hour, daytype) -> ~0s (no false positive!)
    tgt_conf, up_conf = _build_merge_frames(same_track=True, true_merge_sec=0.0, peak_confound_sec=120.0)
    assert at.merge_lens(tgt_conf, up_conf, "6", ["635N", "636N"], {"4": ["635N"]}, None) == []

    # (c) Same track, TRUE +110s merge delay on top of peak congestion -> detected accurately (~110s, not ~175s!)
    tgt_real, up_real = _build_merge_frames(same_track=True, true_merge_sec=110.0, peak_confound_sec=120.0)
    evs = at.merge_lens(tgt_real, up_real, "6", ["635N", "636N"], {"4": ["635N"]}, None)
    assert len(evs) == 1 and evs[0].cause == "interlining_merge"
    det = evs[0].details
    assert det["track_filtered"] is True and det["stratified"] is True
    assert 85.0 <= det["extra_sec"] <= 135.0
    assert det["raw_extra_sec"] > det["extra_sec"] + 25.0  # raw diff was inflated by peak confounding


def test_alerts_lens_per_cause_lift_and_deterministic_overlap():
    """Each cause_category gets its own p_with & lift, and overlapping alerts are multi-label order-invariant."""
    t0 = 1_757_400_000.0
    n = 120
    ts = t0 + np.arange(n) * 300.0
    # 0..29: signal alert window (90% problems); 30..59: benign crew alert window (10% problems); 60..119: no alert (10% problems)
    # Overlap region 20..29 also has a 'track' alert active alongside 'signal'
    prob = np.zeros(n, dtype=bool)
    prob[:27] = True          # 27/30 = 90% in signal
    prob[30:33] = True        # 3/30 = 10% in crew
    prob[60:66] = True        # 6/60 = 10% in no-alert
    flagged = pd.DataFrame({"arrival_ts": ts, "route_id": "6", "problem": prob})
    alerts = pd.DataFrame([
        {"alert_type": "Delays", "header": "Signal problems", "planned": False, "cause_category": "signal",
         "routes": ["6"], "stops": [], "active_start": ts[0], "active_end": ts[29], "updated_at": ts[29]},
        {"alert_type": "Delays", "header": "Track issue", "planned": False, "cause_category": "track",
         "routes": ["6"], "stops": [], "active_start": ts[20], "active_end": ts[29], "updated_at": ts[29]},
        {"alert_type": "Delays", "header": "Crew notice", "planned": False, "cause_category": "crew",
         "routes": ["6"], "stops": [], "active_start": ts[30], "active_end": ts[59], "updated_at": ts[59]},
    ])
    ev1 = at.alerts_lens(flagged, alerts, ["6"], ["631N"])
    ev2 = at.alerts_lens(flagged, alerts.iloc[::-1].reset_index(drop=True), ["6"], ["631N"])
    # Completely order-invariant (multi-label attribution, never overwritten by row order)
    assert [(e.cause, round(e.share_explained, 4), round(e.lift, 4)) for e in ev1] == [
        (e.cause, round(e.share_explained, 4), round(e.lift, 4)) for e in ev2
    ]
    by_cause = {e.cause: e for e in ev1}
    assert set(by_cause) == {"signal", "track", "crew"}
    # signal has p_with=0.90 vs p_without=0.10 -> lift 9.0x; crew has p_with=0.10 vs 0.10 -> lift 1.0x!
    assert by_cause["signal"].lift == pytest.approx(9.0, rel=1e-3)
    assert by_cause["crew"].lift == pytest.approx(1.0, rel=1e-3)
    assert by_cause["crew"].details["p_with"] == pytest.approx(0.10, abs=1e-6)
    assert by_cause["track"].details["n_problem_covered"] == 7  # indices 20..26 all retained despite signal overlap


def test_upstream_lens_unconditional_eliminates_collider_bias():
    """Conditioning segment excess on is_late creates collider bias; unconditional all-trains excess stays ~0s."""
    rng = np.random.default_rng(19)
    n = 400
    t0 = 1_757_400_000.0
    # 3 segments: s3 -> s2 -> s1 -> target. True mean segment excess is 0s on EVERY segment,
    # with random hop jitter N(0, 75s) so some trains exceed is_late=300s purely by chance.
    up_rows = []
    tgt_rows = []
    for i in range(n):
        tk = f"t{i}"
        s3_sch = t0 + i * 300.0
        l3 = float(rng.normal(120.0, 60.0))
        e_32 = float(rng.normal(0.0, 20.0))
        e_21 = float(rng.normal(0.0, 20.0))
        e_1t = float(rng.normal(0.0, 90.0))  # zero mean, large variance on approach -> huge collider bias if conditioned on is_late!
        l2 = l3 + e_32
        l1 = l2 + e_21
        lt = l1 + e_1t
        for sid, sch, lat in (("S3N", s3_sch, l3), ("S2N", s3_sch + 120, l2), ("S1N", s3_sch + 240, l1)):
            up_rows.append({"trip_key": tk, "route_id": "6", "stop_id": sid, "arrival_ts": sch + lat, "sched_arrival_ts": sch, "lateness_sec": lat})
        tgt_rows.append({
            "trip_key": tk, "route_id": "6", "stop_id": "T0N",
            "arrival_ts": s3_sch + 360 + lt, "sched_arrival_ts": s3_sch + 360,
            "lateness_sec": lt, "is_late": lt >= 300.0,
        })
    flagged = pd.DataFrame(tgt_rows)
    upstream = pd.DataFrame(up_rows)
    assert flagged["is_late"].sum() >= 25  # plenty of late trains to trigger collider bias under old code
    evs = at.upstream_lens(flagged, upstream, ["S1N", "S2N", "S3N"], None)
    up_ev = next(e for e in evs if e.lens == "upstream")
    segs = up_ev.details["segments"]
    app_row = segs[segs["to"] == "__target__"].iloc[0]
    # Unconditional mean excess on approach is ~0s (old late-only conditioned median was > +70s!)
    assert abs(app_row["mean_excess_sec"]) < 20.0
    assert up_ev.details["unconditional_segments"] is True
    assert not any(e.lens == "run_time_pattern" for e in evs)


# --------------------------------------------------------------------------- #
# 4. Transfers: Daytype-Matched origin_wait_excess, Deseasonalized Comovement, Same-Track Interaction
# --------------------------------------------------------------------------- #
def test_origin_wait_excess_matches_same_daytype_schedule(static):
    """Perfectly on-schedule weekday + weekend service yields ~0s origin_wait_excess (not fake weekend penalty)."""
    # Simulate 7 days (Mon..Sun) with zero noise: exact scheduled arrival times on every daytype!
    rows = []
    d0 = START
    while d0.weekday() != 0:
        d0 += timedelta(days=1)
    for off in range(7):
        d = d0 + timedelta(days=off)
        ev = static.scheduled_stop_events("631N", d, ["6"])
        for r in ev.itertuples(index=False):
            rows.append({
                "trip_key": f"{d.strftime('%Y%m%d')}|{r.trip_id}", "trip_id": r.trip_id.split("_", 1)[1],
                "route_id": "6", "start_date": d.strftime("%Y%m%d"), "direction": "N",
                "stop_id": "631N", "arrival_ts": float(r.arrival_ts), "departure_ts": float(r.arrival_ts) + 30.0,
                "source": "synthetic", "confidence": 1.0,
            })
    store = Store(":memory:")
    store.insert_arrivals(pd.DataFrame(rows, columns=ARRIVAL_COLUMNS))
    leg = LegSpec(from_stop="631N", to_stop="629N", from_name="GC", to_name="59 St", routes=["6"], stops=["631N", "629N"])
    start_ts = service_midnight(d0).timestamp()
    end_ts = service_midnight(d0 + timedelta(days=7)).timestamp()
    means, ns = trf.origin_wait_excess(store, static, leg, start_ts, end_ts)
    # Hour 8 has 240s weekday headway and 360s weekend headway; daytype matching yields 0.0s excess!
    assert means[8] is not None and abs(means[8]) < 1.0


def test_cross_line_comovement_removes_diurnal_confounding(static):
    """Two lines sharing rush-hour lateness but independent shocks have ~0 deseasonalized Spearman."""
    rng = np.random.default_rng(29)
    d0 = START
    rows = []
    for off in range(10):
        d = d0 + timedelta(days=off)
        ev = static.scheduled_stop_events("631N", d, ["6", "4"])
        for r in ev.itertuples(index=False):
            hr = int((r.arrival_sec // 3600) % 24)
            diurnal = 200.0 if hr in (7, 8, 9, 16, 17, 18) else 0.0
            noise = float(rng.normal(0.0, 25.0))
            lat = diurnal + noise
            rows.append({
                "trip_key": f"{d.strftime('%Y%m%d')}|{r.trip_id}", "trip_id": r.trip_id.split("_", 1)[1],
                "route_id": str(r.route_id), "start_date": d.strftime("%Y%m%d"), "direction": "N",
                "stop_id": "631N", "arrival_ts": float(r.arrival_ts) + lat, "departure_ts": float(r.arrival_ts) + lat + 30.0,
                "source": "synthetic", "confidence": 1.0,
            })
    store = Store(":memory:")
    store.insert_arrivals(pd.DataFrame(rows, columns=ARRIVAL_COLUMNS))
    start_ts = service_midnight(d0).timestamp()
    end_ts = service_midnight(d0 + timedelta(days=10)).timestamp()
    com = trf.cross_line_comovement(store, static, "631N", ["6"], "631N", ["4"], start_ts, end_ts)
    assert com["ok"] is True and com["deseasonalized"] is True
    assert com["raw_spearman"] > 0.45       # raw series strongly confounded by rush hour!
    assert abs(com["spearman"]) < 0.15      # deseasonalized residuals show true independence!


def test_cross_line_interaction_restricts_to_same_track(static):
    """Routes on distinct actual_track values at a shared stop do not trigger cross_line_interaction."""
    sc = synthetic.Scenario("t", START, START + timedelta(days=4), START + timedelta(days=10),
                            issues=list(synthetic.SCENARIOS["merge"]), directions=("N",))
    sim = synthetic.simulate(static, sc)
    arr = sim.arrivals.copy()
    arr["actual_track"] = np.where(arr["route_id"] == "6", "1", "2")  # local on track 1, express on track 2
    store = Store(":memory:")
    store.insert_arrivals(arr)
    start_ts = service_midnight(sc.start).timestamp()
    end_ts = service_midnight(sc.end).timestamp()
    res = trf.cross_line_interaction(store, static, "6", "4", "N", ["635N", "631N"], start_ts, end_ts)
    assert res is None or not res["significant"]


# --------------------------------------------------------------------------- #
# 5. Trends: Seasonal Hamed-Rao Mann-Kendall & MBIC Changepoint FPR
# --------------------------------------------------------------------------- #
def test_seasonal_hamed_rao_mk_and_mbic_changepoint():
    """Seasonal HR-MK rejects pure weekday/weekend cycles and AR(1) drift; MBIC keeps n=14 white-noise FPR < 6%."""
    # Pure weekday/weekend seasonality (zero trend) -> flat with p=1.0
    days = pd.date_range("2026-08-24", periods=28).date
    vals = [100.0 if pd.Timestamp(d).dayofweek < 5 else 0.0 for d in days]
    prof = pd.DataFrame({"service_date": days, "hour": 8, "n_actual": 20, "apt_sec": vals})
    res_seas = tr.trend_test(prof, "apt_sec")
    assert res_seas.seasonal is True and res_seas.direction == "flat" and res_seas.p_value == pytest.approx(1.0)

    # Short series n=6 falls back cleanly to standard Kendall
    prof_short = pd.DataFrame({"service_date": days[:6], "hour": 8, "n_actual": 20, "apt_sec": [1, 2, 3, 4, 5, 6]})
    res_short = tr.trend_test(prof_short, "apt_sec")
    assert res_short.seasonal is False and res_short.direction == "worsening"

    # AR(1) stationary process (phi=0.65, n=60): Hamed-Rao correction cuts FPR dramatically vs raw Kendall
    rng = np.random.default_rng(77)
    d60 = pd.date_range("2026-08-24", periods=60).date
    fp_hr = 0
    for _ in range(100):
        e = rng.normal(0.0, 1.0, 60)
        x = np.zeros(60)
        for i in range(1, 60):
            x[i] = 0.65 * x[i - 1] + e[i]
        s = pd.Series(x, index=d60)
        if tr.seasonal_mann_kendall(s)["p_value"] < 0.05:
            fp_hr += 1
    assert fp_hr / 100 <= 0.10

    # MBIC changepoint on n=14 white noise: FPR < 6% (vs 20-30% previously!)
    d14 = pd.date_range("2026-08-24", periods=14).date
    cp_fp = sum(tr.changepoint(pd.Series(rng.normal(0.0, 1.0, 14), index=d14))[0] is not None for _ in range(200))
    assert cp_fp / 200 <= 0.06

    # Real GTFS pick step shift on n=14 is cleanly detected at exact index 7
    step_s = pd.Series(np.concatenate([rng.normal(10.0, 1.5, 7), rng.normal(35.0, 1.5, 7)]), index=d14)
    cp_d, cp_sh = tr.changepoint(step_s)
    assert cp_d == str(d14[7]) and cp_sh is not None and cp_sh > 20.0


# --------------------------------------------------------------------------- #
# 6. Prewarn & Realtime Incidents: Page CUSUM, Standardized z, Track Fusion & Band Base Rates
# --------------------------------------------------------------------------- #
def test_page_cusum_suppresses_chronic_slow_segment_and_detects_real_slowdown():
    """Standardized z + Page CUSUM suppresses chronic slow segments while detecting true shifts."""
    rng = np.random.default_rng(33)
    # Build 3 days of segment losses:
    # Segment A->B: chronically +130s slow every day (sigma=30s) -> NO episode on ordinary days!
    # Segment B->C: normal mu=0s, sigma=30s, then 4 consecutive trains lose +100s -> CUSUM fires!
    t0 = datetime(2026, 9, 7, 8, 0, tzinfo=NY_TZ).timestamp()
    rows = []
    for day in range(3):
        base_t = t0 + day * 86400.0
        for i in range(30):
            ts = base_t + i * 300.0
            rows.append({"route_id": "6", "direction": "N", "prev_stop": "A", "stop_id": "B",
                         "arrival_ts": ts, "delta": 130.0 + float(rng.normal(0, 12.0)), "trip_key": f"d{day}_ab_{i}", "actual_track": "1"})
            loss_bc = 100.0 if (day == 2 and 10 <= i <= 13) else float(rng.normal(0, 12.0))
            rows.append({"route_id": "6", "direction": "N", "prev_stop": "B", "stop_id": "C",
                         "arrival_ts": ts, "delta": loss_bc, "trip_key": f"d{day}_bc_{i}", "actual_track": "1"})
    losses = pd.DataFrame(rows)
    eps = pw.slowdown_episodes(losses)
    # Chronic segment A->B must NOT fire (z ~ 0 after segment x band standardization!)
    assert eps[eps["from_stop"] == "A"].empty
    # True developing slowdown on B->C (even at +100s < old 120s cutoff!) fires via Page CUSUM!
    bc = eps[eps["from_stop"] == "B"]
    assert len(bc) == 1
    assert bc.iloc[0]["cusum_z"] >= pw.CUSUM_THRESHOLD_H
    assert bc.iloc[0]["peak_z"] >= 2.5


def test_developing_incidents_fusion_holds_headway_and_same_track_corroboration(static):
    """developing_incidents fuses Page CUSUM + live holds + open headway + same-track cross-route corroboration."""
    d = START
    while d.weekday() >= 5:
        d += timedelta(days=1)
    t_now = service_midnight(d).timestamp() + 8 * 3600 + 30 * 60
    ev6 = static.scheduled_stop_events(["633N", "632N"], d, ["6"])
    ev4 = static.scheduled_stop_events(["635N", "631N"], d, ["4"])

    # Pick 4 recent 6 trips arriving at 632N inside [t_now - 1000, t_now - 60]
    t6_32 = ev6[(ev6["stop_id"] == "632N") & (ev6["arrival_ts"] >= t_now - 1200) & (ev6["arrival_ts"] <= t_now - 200)].sort_values("arrival_ts")
    arr_rows = []
    # Inject a modest +95s loss on the last 2 trains of route 6 on track "1", corroborated by route "X" on track "1"
    for idx, r in enumerate(t6_32.tail(2).itertuples(index=False)):
        rt_id = r.trip_id.split("_", 1)[1]
        p33 = float(ev6[(ev6["trip_id"] == r.trip_id) & (ev6["stop_id"] == "633N")]["arrival_ts"].iloc[0])
        tk = f"{d.strftime('%Y%m%d')}|{rt_id}"
        arr_rows.append({"trip_key": tk, "trip_id": rt_id, "route_id": "6", "start_date": d.strftime("%Y%m%d"),
                         "direction": "N", "stop_id": "633N", "arrival_ts": p33, "actual_track": "1", "confidence": 1.0})
        arr_rows.append({"trip_key": tk, "trip_id": rt_id, "route_id": "6", "start_date": d.strftime("%Y%m%d"),
                         "direction": "N", "stop_id": "632N", "arrival_ts": float(r.arrival_ts) + 150.0, "actual_track": "1", "confidence": 1.0})
    # Also add a live STOPPED_AT hold of 240s at 631N on route 4 (with no completed arrivals yet!)
    store = Store(":memory:")
    store.insert_arrivals(pd.DataFrame(arr_rows, columns=ARRIVAL_COLUMNS))
    store.insert_dwells(pd.DataFrame([{
        "trip_key": "hold_4", "route_id": "4", "direction": "N", "stop_id": "631N",
        "stopped_from_ts": t_now - 240.0, "stopped_to_ts": t_now, "dwell_sec": 240.0, "polls": 8,
    }], columns=DWELL_COLUMNS))
    # Pass explicit baseline mu=0, sigma=30s so z=5.0 per train
    base = {"by_seg_band": {}, "by_seg": {}, "by_route_band": {}, "prior": (0.0, 30.0)}
    inc = developing_incidents(store, static, t_now, alerts_now=None, baselines=base)
    hit6 = [x for x in inc if x["route_id"] == "6" and x["to_stop"] == "632N"]
    assert hit6 and hit6[0]["cusum_z"] >= 4.0 and hit6[0]["fused_score"] >= hit6[0]["cusum_z"]
    assert hit6[0]["open_headway_ratio"] is not None
    # Live hold on route 4 at 631N should surface even without 2 completed slow trains!
    hit4 = [x for x in inc if x["route_id"] == "4" and x["to_stop"] == "631N"]
    assert hit4 and hit4[0]["n_holds"] == 1 and hit4[0]["max_hold_sec"] == pytest.approx(240.0)

    # Cross-route corroboration on the SAME physical track ("1") vs DIFFERENT track ("2") in slowdown_episodes
    t_ep = datetime(2026, 9, 8, 8, 0, tzinfo=NY_TZ).timestamp()
    cor_rows = []
    for k in range(3):
        ts = t_ep + k * 240.0
        # Route 6 and Route 5 both lose 90s on the exact same physical track "1" -> corroborated!
        cor_rows.append({"route_id": "6", "direction": "N", "prev_stop": "633N", "stop_id": "632N",
                         "arrival_ts": ts, "delta": 90.0, "trip_key": f"c6_{k}", "actual_track": "1"})
        cor_rows.append({"route_id": "5", "direction": "N", "prev_stop": "633N", "stop_id": "632N",
                         "arrival_ts": ts + 30.0, "delta": 90.0, "trip_key": f"c5_{k}", "actual_track": "1"})
        # Route 4 loses 90s on a DIFFERENT physical track "2" -> NOT corroborated with 6!
        cor_rows.append({"route_id": "4", "direction": "N", "prev_stop": "633N", "stop_id": "632N",
                         "arrival_ts": ts + 60.0, "delta": 90.0, "trip_key": f"c4_{k}", "actual_track": "2"})
    eps_cor = pw.slowdown_episodes(pd.DataFrame(cor_rows), baselines=base)
    r6_ep = eps_cor[eps_cor["route_id"] == "6"].iloc[0]
    r4_ep = eps_cor[eps_cor["route_id"] == "4"].iloc[0]
    assert r6_ep["corroborated_routes"] == ["5"]
    assert r4_ep["corroborated_routes"] == []
    assert r6_ep["fused_score"] > r4_ep["fused_score"]


def test_prewarn_hour_band_stratified_base_rates():
    """base_rates stratifies by NY time band so peak vs night rates do not inflate lift."""
    # 5 full 24h weekday polling windows
    t0 = datetime(2026, 9, 7, 0, 0, tzinfo=NY_TZ).timestamp()
    windows = [(t0, t0 + 5 * 86400.0)]
    # 10 alerts in am_peak (4 hrs/day x 5 days = 20 hrs -> 0.5 alerts/hr), 0 alerts at night (30 hrs -> 0 alerts/hr)
    ev_rows = []
    for day in range(5):
        for k in range(2):
            ts = t0 + day * 86400.0 + 8 * 3600.0 + k * 1800.0
            ev_rows.append({"event_id": f"e_{day}_{k}", "routes": ["6"], "cause": "signal",
                            "start_ts": ts, "end_ts": ts + 1200.0, "station": "28 St", "direction": "N"})
    events = pd.DataFrame(ev_rows)
    ep_rows = []
    for day in range(5):
        # Episode begins at 08:25 (after alert 1 ended at 08:20, 5 min before alert 2 at 08:30 -> open pre-warning!)
        ts = t0 + day * 86400.0 + 8 * 3600.0 + 1500.0
        ep_rows.append({"route_id": "6", "direction": "N", "from_stop": "633N", "to_stop": "632N",
                        "start_ts": ts, "end_ts": ts + 300.0, "onset_ts": ts, "n_bins": 2,
                        "peak_loss_sec": 180.0, "peak_n_slow": 3, "peak_n": 3, "band": "am_peak"})
    episodes = pd.DataFrame(ep_rows)
    br = pw.base_rates(events, episodes, windows)
    assert "6" in br and "by_band" in br["6"]
    am_rate = br["6"]["by_band"]["am_peak"]["alert_p30"]
    night_rate = br["6"]["by_band"]["night"]["alert_p30"]
    overall_rate = br["6"]["alert_p30"]
    # AM peak base rate is ~0.221 (1 - exp(-0.5*0.5)) >> overall ~0.041 >> night 0.0!
    assert am_rate == pytest.approx(1.0 - np.exp(-0.5 * 0.5), rel=1e-2)
    assert night_rate == pytest.approx(0.0)
    assert am_rate > 4.0 * overall_rate

    labeled = pw.label_episodes(episodes, events)
    leads = pw.alert_leads(events, episodes)
    tbl = pw.prewarn_tables(labeled, leads, min_n=1, base=br)
    assert tbl["all"]["band_stratified"] is True
    # Band-stratified base_p_alert_30 uses am_peak rate (~0.221), NOT diluted all-day rate (~0.041)!
    assert tbl["all"]["base_p_alert_30"] == pytest.approx(am_rate, rel=1e-2)
