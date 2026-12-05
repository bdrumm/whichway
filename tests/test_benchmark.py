"""Tests for DuckDB 30-core feature engine parity, multi-pick GTFS, DST day bounds, 3-way leak-free splits,
horizon-stratified additive CQR, XGBoost/LightGBM/sklearn backends, compact GBDT distillation & evaluation,
and the 3-track leak-free benchmark harness."""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from mta_delay_insights import synthetic
from mta_delay_insights.lake import MAC, Lake
from mta_delay_insights.models import (
    ArrivalModel,
    DistilledClientModel,
    eval_compact_gbdt,
    export_compact_gbdt,
    fit_cqr,
    train_arrival_model,
)
from mta_delay_insights.models.context import FeatureContext
from mta_delay_insights.models.features import FEATURES, build_training_rows
from mta_delay_insights.realtime import client_model as cm
from mta_delay_insights.sources.gtfs_static import StaticGTFS
from pipeline import benchmark as bm
from pipeline import train_model as tm
from pipeline.features_duckdb import build_features_duckdb, build_lake_features_duckdb, load_feature_partitions
from tests.conftest import START


@pytest.fixture(scope="module")
def sim_8d(static):
    sc = synthetic.Scenario("b", START, START + timedelta(days=2), START + timedelta(days=8),
                            issues=list(synthetic.SCENARIOS["mixed"]), directions=("N", "S"))
    out = synthetic.simulate(static, sc)
    arr = out.arrivals.copy()
    arr["actual_track"] = np.where(arr["route_id"].astype(str) == "4", "EXP", "LOC")
    arr.loc[arr.index[::40], "actual_track"] = "ALT"
    out.arrivals = arr
    return out


def _eta_samples(arr: pd.DataFrame) -> pd.DataFrame:
    a = arr.sort_values(["trip_key", "arrival_ts"])
    nxt = a.groupby("trip_key").shift(-2)
    ok = nxt["stop_id"].notna().values
    rng = np.random.default_rng(11)
    return pd.DataFrame({
        "trip_key": a["trip_key"].values[ok], "route_id": a["route_id"].values[ok],
        "stop_id": nxt["stop_id"].values[ok], "at_stop": a["stop_id"].values[ok],
        "at_ts": a["arrival_ts"].values[ok] - 25.0, "stops_ahead": 2,
        "eta_ts": nxt["arrival_ts"].values[ok] + rng.normal(0, 25, ok.sum()),
    })


def test_duckdb_features_exact_parity_vs_pandas_and_parquet_roundtrip(static, sim_8d, tmp_path):
    arr = sim_8d.arrivals.head(12000).copy()
    eta = _eta_samples(arr)
    fc = FeatureContext.build(alerts_df=sim_8d.alerts, weather_daily=sim_8d.weather_daily)
    k_set = (1, 2, 3, 5)
    r_pd = build_training_rows(arr, static, eta_samples=eta, k_set=k_set, ctx=fc)
    r_dk = build_features_duckdb(arr, static, eta_samples=eta, k_set=k_set, ctx=fc, threads=2)

    r_pd = r_pd.sort_values(["trip_key", "u", "d", "k"]).reset_index(drop=True)
    r_dk = r_dk.sort_values(["trip_key", "u", "d", "k"]).reset_index(drop=True)
    assert len(r_pd) == len(r_dk) and len(r_dk) > 5000
    assert r_dk["feed_excess"].notna().any()
    assert r_dk["reconstructed_track_changed"].notna().mean() > 0.9

    diffs = {}
    for c in FEATURES:
        a = pd.to_numeric(r_pd[c], errors="coerce").values
        b = pd.to_numeric(r_dk[c], errors="coerce").values
        na_mis = int(np.sum(np.isnan(a) != np.isnan(b)))
        fin = np.isfinite(a) & np.isfinite(b)
        max_d = float(np.max(np.abs(a[fin] - b[fin]))) if fin.any() else 0.0
        if na_mis > 0 or max_d > 1e-5:
            diffs[c] = (na_mis, max_d)
    assert diffs == {}, f"DuckDB vs pandas feature parity mismatch: {diffs}"

    # Multi-pick callable static_for_day + partitioned Parquet lake roundtrip
    lake = Lake(tmp_path / "lake")
    lake.write_days("arrivals", MAC, arr)
    days = lake.days("arrivals")
    calls = []

    def static_for_day(d: date) -> StaticGTFS:
        calls.append(d)
        return static

    feat_dir = tmp_path / "features"
    man = build_lake_features_duckdb(lake.root, feat_dir, static_for_day, days, ctx=fc, eta_samples=eta,
                                     k_set=(1, 2, 3), min_arrivals=100, prefer_archive=False,
                                     filter_phantoms=False, threads=2)
    assert len(calls) > 0 and any(m.get("rows", 0) > 0 for m in man)
    loaded = load_feature_partitions(feat_dir)
    assert len(loaded) > 1000 and set(FEATURES) <= set(loaded.columns)
    assert loaded["sched_run_sec"].dtype == np.float32


def test_day_bounds_handles_dst_23h_and_25h_days():
    # Spring forward: 2026-03-08 (23 hours = 82800s)
    lo_s, hi_s = tm._day_bounds(date(2026, 3, 8))
    assert hi_s - lo_s == 23 * 3600
    # Fall back: 2026-11-01 (25 hours = 90000s)
    lo_f, hi_f = tm._day_bounds(date(2026, 11, 1))
    assert hi_f - lo_f == 25 * 3600
    # Regular day: 24 hours = 86400s
    lo_n, hi_n = tm._day_bounds(date(2026, 9, 15))
    assert hi_n - lo_n == 24 * 3600


def test_three_way_leak_free_split_and_rolling_windows(static, sim_8d):
    rows = build_features_duckdb(sim_8d.arrivals, static, alerts_df=sim_8d.alerts,
                                 weather_daily=sim_8d.weather_daily, k_set=(1, 2, 3), threads=2)
    gap = 4 * 3600.0
    sp = bm.make_chronological_split(rows, gap_sec=gap)
    assert len(sp.train) > 1000 and len(sp.val) > 500 and len(sp.test) > 1000
    assert float(sp.train["t"].max()) < float(sp.val["t"].min()) - gap + 1e-6
    assert float(sp.val["t"].max()) < float(sp.test["t"].min()) - gap + 1e-6
    assert set(sp.train["trip_key"]).isdisjoint(set(sp.val["trip_key"]))
    assert set(sp.val["trip_key"]).isdisjoint(set(sp.test["trip_key"]))
    assert set(sp.train["trip_key"]).isdisjoint(set(sp.test["trip_key"]))

    # Rolling windows over 60 days
    days60 = [date(2026, 9, 1) + timedelta(days=i) for i in range(60)]
    wins = bm.rolling_windows(days60, n_windows=4, test_days=10, val_days=5, min_train_days=14)
    assert len(wins) == 4
    for w in wins:
        assert w["val_start_ts"] < w["test_start_ts"] < w["test_end_ts"]


def test_cqr_calibration_fixes_collapsed_and_crossed_quantiles():
    rng = np.random.default_rng(7)
    n = 2000
    k = rng.choice([1, 5, 10], size=n)
    y = rng.normal(0, 10.0 * k)
    # Pathological raw predictions: collapsed (width=0) on k=1, crossed on k=10!
    p50 = np.zeros(n)
    p10 = np.where(k == 1, 0.0, np.where(k == 10, 20.0, -5.0 * k))
    p90 = np.where(k == 1, 0.0, np.where(k == 10, -20.0, 5.0 * k))
    by_k, glob = fit_cqr(y[:1000], p10[:1000], p50[:1000], p90[:1000], k[:1000])
    from mta_delay_insights.models.arrival import _apply_cqr_and_monotone
    c10, c50, c90 = _apply_cqr_and_monotone(p10[1000:], p50[1000:], p90[1000:], k[1000:], by_k, glob)
    assert (c10 <= c50).all() and (c50 <= c90).all(), "additive CQR must strictly enforce non-crossing"
    # Even for collapsed k=1 and crossed k=10, out-of-sample coverage hits ~80%!
    for kv in (1, 5, 10):
        m = k[1000:] == kv
        cov = float(np.mean((y[1000:][m] >= c10[m]) & (y[1000:][m] <= c90[m])))
        assert 0.74 <= cov <= 0.86, f"horizon k={kv} coverage {cov:.3f} out of range"


@pytest.mark.parametrize("backend", ["xgboost", "lightgbm", "sklearn"])
def test_pluggable_gbdt_backends_train_calibrate_and_roundtrip(static, sim_8d, tmp_path, backend):
    # Use the active-issue days of sim_8d (first 2 days are zero-issue warmup!)
    t_issue = float(sim_8d.arrivals["arrival_ts"].min()) + 2 * 86400.0
    rows = build_features_duckdb(sim_8d.arrivals[sim_8d.arrivals["arrival_ts"] >= t_issue], static,
                                 alerts_df=sim_8d.alerts, weather_daily=sim_8d.weather_daily,
                                 k_set=(1, 2, 3), threads=2)
    mdl = train_arrival_model(rows, max_iter=60, backend=backend, gap_sec=3600.0, importance=False)
    assert mdl.ready and mdl.backend == backend
    assert mdl.card["status"] == "ok" and mdl.card["n_val"] > 0 and mdl.card["n_test"] > 0
    ev = mdl.card["evaluation"]
    assert ev["crossing_rate"] == 0.0
    assert ev["mae_model"] < ev["mae_schedule"]
    assert 0.65 <= ev["coverage_p10_p90"] <= 0.92
    pred = mdl.predict(rows.tail(30))
    assert (pred["p10"] <= pred["p50"]).all() and (pred["p50"] <= pred["p90"]).all()
    out = tmp_path / f"{backend}.joblib"
    mdl.save(out)
    loaded = ArrivalModel.load(out)
    assert loaded.backend == backend
    assert np.allclose(loaded.predict(rows.tail(10))["p50"], pred["p50"].tail(10))


def test_distilled_compact_gbdt_quantization_accuracy_and_json_roundtrip(static, sim_8d, tmp_path):
    import xgboost as xgb
    rows = build_features_duckdb(sim_8d.arrivals.head(15000), static, alerts_df=sim_8d.alerts,
                                 weather_daily=sim_8d.weather_daily, k_set=(1, 2, 3, 5), threads=2)
    # 1) Direct bit-level quantization parity vs raw XGBoost vector-leaf model
    feats = ["k", "sched_run_sec", "lateness_u", "gap_ahead_sec", "leader_lateness", "hour_sin", "hour_cos"]
    X = rows[feats].astype(np.float32)
    y = rows["delta_sec"].values.astype(float)
    xm = xgb.XGBRegressor(objective="reg:quantileerror", quantile_alpha=np.array([0.1, 0.5, 0.9]),
                          tree_method="hist", multi_strategy="multi_output_tree",
                          n_estimators=25, max_depth=4, learning_rate=0.1, n_jobs=1,
                          early_stopping_rounds=5, random_state=7)
    xm.fit(X.iloc[:8000], y[:8000], eval_set=[(X.iloc[8000:10000], y[8000:10000])], verbose=False)
    compact = export_compact_gbdt(xm, feats, leaf_scale=0.01)
    probe = X.iloc[10000:10200]
    p_xgb = xm.predict(probe)
    p_cmp = eval_compact_gbdt(compact, probe)
    # Within quantization step * n_trees (< 0.15 s) of float32 XGBoost!
    assert np.max(np.abs(p_cmp["p50"].values - p_xgb[:, 1])) < 0.25
    assert (p_cmp["p10"] <= p_cmp["p50"]).all() and (p_cmp["p50"] <= p_cmp["p90"]).all()
    # Single-row dict evaluation equals batch DataFrame evaluation bit-for-bit!
    single = eval_compact_gbdt(compact, probe.iloc[0].to_dict())
    assert abs(single["p50"] - float(p_cmp["p50"].iloc[0])) < 1e-12

    # 2) Full DistilledClientModel train + gzip JSON roundtrip + size budget
    dist = DistilledClientModel.train(rows, max_depth=4, n_estimators=40, gap_sec=3600.0, seed=7)
    assert dist.ready and dist.gzip_bytes() < 500_000
    assert dist.card["evaluation"]["crossing_rate"] == 0.0
    gz_path = tmp_path / "client_gbdt.json.gz"
    dist.save_json(gz_path)
    dist2 = DistilledClientModel.load_json(gz_path)
    # Note: dist2 has no profiles attached; compare with profile columns already filled
    rows_pf = rows.tail(25).copy()
    if dist.profiles is not None and dist.profiles.ready:
        pf = dist.profiles.apply(rows_pf)
        for c in pf.columns:
            rows_pf[c] = pf[c].values
    assert np.allclose(dist.predict(rows_pf)["p50"], dist2.predict(rows_pf)["p50"])


def test_full_three_track_benchmark_harness_and_reports(static, sim_8d, tmp_path):
    eta = _eta_samples(sim_8d.arrivals)
    rows = build_features_duckdb(sim_8d.arrivals, static, alerts_df=sim_8d.alerts,
                                 weather_daily=sim_8d.weather_daily, eta_samples=eta,
                                 k_set=(1, 2, 3, 5), threads=2)
    # Track 1: Archive benchmark with strict 4h gap
    t1, model = bm.run_track1_archive(rows, gap_sec=4 * 3600.0, backend="xgboost", max_iter=50,
                                      n_boot=50, min_k_gate_n=100, seed=7)
    te = t1["test"]
    assert te["n"] > 1000
    assert te["mae"] < te["mae_schedule"]
    assert te["non_crossing_pass"] is True
    assert te["pinball_mean"] > 0 and te["winkler_score"] > 0
    assert te["horizon_monotonicity"]["monotone_rate"] > 0.95
    assert "mae_ci95" in te["bootstrap"] and te["bootstrap"]["mae_ci95"][0] <= te["mae"] <= te["bootstrap"]["mae_ci95"][1]

    # Track 2: Live train-serve parity gate
    t2 = bm.run_track2_parity(sim_8d.arrivals.tail(8000), static, model,
                              alerts_df=sim_8d.alerts, weather_daily=sim_8d.weather_daily,
                              k_set=(1, 2, 3), max_origins=25, parity_tol_sec=0.5)
    assert t2["n_paired"] >= 20 and t2["parity_gate_pass"] is True

    # Track 3: Replay comparing Raw Feed vs client_model vs Server ML vs Distilled Client ML
    dist = DistilledClientModel.train(rows, profiles=model.profiles, max_depth=4, n_estimators=40, gap_sec=4 * 3600.0)
    sp = bm.make_chronological_split(rows, gap_sec=4 * 3600.0)
    cmodel = cm.fit_client_model(eta, sim_8d.arrivals.head(20000), pd.DataFrame(), static)
    t3 = bm.run_track3_replay(sp.test, server_model=model, distilled_model=dist,
                              client_model_dict=cmodel, n_boot=50)
    assert set(t3["models"].keys()) == {"raw_feed", "client_model", "server_ml", "distilled_client_ml"}
    assert t3["models"]["server_ml"]["mae"] < t3["models"]["raw_feed"]["mae"] + 15.0

    # Report generation (JSON + Markdown)
    report = {"track1_archive": t1, "track2_parity": t2, "track3_replay": t3}
    jp, mp = bm.save_benchmark_report(report, tmp_path / "bench")
    assert jp.exists() and mp.exists()
    md = mp.read_text()
    assert "Track 1" in md and "Track 2" in md and "Track 3" in md and "PASS" in md
