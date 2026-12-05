"""Production tests for 27 physics features, TrackGraphModel (MLX / NumPy / ONNX / FP16),
Val-only CQR, live LearnedContext parity, Stage 2 fusion, train_track_graph CLI, and bundle integration."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import onnx
from onnx.reference import ReferenceEvaluator
import pandas as pd
import pytest

from mta_delay_insights import synthetic
from mta_delay_insights.models import (
    PHYSICS_FEATURES,
    LiveFeedFusionModel,
    TrackGraphConfig,
    TrackGraphModel,
    discover_merge_junctions,
    load_fp16_bundle,
    verify_fp16_binary,
)
from mta_delay_insights.models.features import batch_live_features
from mta_delay_insights.models.track_graph import (
    TRACK_GRAPH_FP16_MAGIC,
    build_corridor_sequences,
    extract_numpy_weights,
    forward_numpy,
)
from mta_delay_insights.realtime.learned import LearnedContext
from mta_delay_insights.realtime.status import LiveTrain
from mta_delay_insights.sources.gtfs_static import NY_TZ
from mta_delay_insights.storage.db import Store
from pipeline import bundle as bd
from pipeline.features_duckdb import build_features_duckdb
from pipeline.train_track_graph import train_and_evaluate_track_graph
from tests.conftest import START


def _make_stations_df(static) -> pd.DataFrame:
    """Synthetic station topology table covering every stop in the mini GTFS."""
    stops = sorted({s[:-1] if len(s) >= 2 and s[-1] in ("N", "S") else s for s in static.stops["stop_id"].astype(str)})
    rows = []
    for i, sid in enumerate(stops):
        # Mix Subway / Elevated / Open Cut and boroughs to test outdoor, open-cut, and river crossings
        struct = "Open Cut" if i % 5 == 0 else ("Elevated" if i % 3 == 0 else "Subway")
        boro = "M" if i < len(stops) // 2 else "Bx"
        routes = "6 4" if i % 2 == 0 else "6"
        rows.append({
            "gtfs_stop_id": sid,
            "structure": struct,
            "daytime_routes": routes,
            "borough": boro,
            "complex_id": f"C{i // 2}",
            "cbd": i < 3,
        })
    return pd.DataFrame(rows)


def _make_weather_hourly(start_ts: float, n_hours: int = 120) -> pd.DataFrame:
    """Synthetic autumn freezing + rain + snow hourly weather to activate all 6 weather x outdoor terms."""
    ts_list = [datetime.fromtimestamp(start_ts + h * 3600.0, NY_TZ) for h in range(-2, n_hours)]
    return pd.DataFrame({
        "ts": ts_list,
        "temp_c": [-2.0 if h % 2 == 0 else 8.0 for h in range(len(ts_list))],
        "precip_mm": [2.5 if h % 3 == 0 else 0.0 for h in range(len(ts_list))],
        "snow_cm": [1.5 if h % 4 == 0 else 0.0 for h in range(len(ts_list))],
        "wind_kmh": [15.0] * len(ts_list),
        "weather_code": [71 if h % 4 == 0 else 61 for h in range(len(ts_list))],
    })


def _sim_with_physics(static, days: int = 4):
    # Use October so autumn_wet_leaf is active when precip_3h > 0
    sc_start = START
    sc = synthetic.Scenario("tg_prod", sc_start, sc_start + timedelta(days=1), sc_start + timedelta(days=days),
                            issues=list(synthetic.SCENARIOS["mixed"]), directions=("N",))
    sim = synthetic.simulate(static, sc)
    arr = sim.arrivals.copy()
    # Attach realistic physical tracks (local M1 vs express M3) and train_ids
    arr["actual_track"] = np.where(arr["route_id"].astype(str) == "4", "M3", "M1")
    arr["sched_track"] = arr["actual_track"]
    arr["train_id"] = "T" + (pd.factorize(arr["trip_key"])[0] % 40).astype(str)

    # Shift timestamps into October of same year? No, keep GTFS-valid dates and also test explicit autumn weather separately.
    stations_df = _make_stations_df(static)
    t0 = float(arr["arrival_ts"].min())
    wh_df = _make_weather_hourly(t0, n_hours=days * 24 + 12)
    # Build synthetic completed dwells (including a corrupt 1970 record and a >2h stuck record that MUST be filtered)
    sids = arr["stop_id"].unique().tolist()
    dw_rows = []
    for i in range(60):
        st_from = t0 + 1200.0 + i * 900.0
        dw_rows.append({
            "trip_key": f"dw_{i}", "route_id": "6", "direction": "N",
            "stop_id": sids[i % len(sids)], "stopped_from_ts": st_from,
            "stopped_to_ts": st_from + 45.0 + (i % 5) * 15.0,
            "dwell_sec": 45.0 + (i % 5) * 15.0, "polls": 3,
        })
    # Corrupt records that clean_dwells_df must reject
    dw_rows.append({"trip_key": "bad_1970", "route_id": "6", "direction": "N", "stop_id": sids[0],
                    "stopped_from_ts": 100.0, "stopped_to_ts": 150.0, "dwell_sec": 50.0, "polls": 2})
    dw_rows.append({"trip_key": "bad_41h", "route_id": "6", "direction": "N", "stop_id": sids[0],
                    "stopped_from_ts": t0 + 500.0, "stopped_to_ts": t0 + 150_000.0, "dwell_sec": 149_500.0, "polls": 90})
    dwells_df = pd.DataFrame(dw_rows)
    return sim, arr, stations_df, wh_df, dwells_df


def test_physics_features_offline_duckdb_flag_and_nan_fallback(static):
    sim, arr, stations_df, wh_df, dwells_df = _sim_with_physics(static, days=2)

    # Default physics=False preserves backward-compatible column schema
    base_only = build_features_duckdb(arr, static, weather_hourly=wh_df, k_set=(1, 2, 3), physics=False)
    assert len(base_only) > 100
    for c in PHYSICS_FEATURES:
        assert c not in base_only.columns

    # Create a real merge junction at Grand Central (631N) where route 4 (from 635N) and route 6 (from 632N) share track M1
    arr_m = arr.copy()
    arr_m.loc[(arr_m["stop_id"] == "631N"), "actual_track"] = "M1"
    mj = discover_merge_junctions(arr_m, min_branch_count=3, min_branch_share=0.05)
    assert not mj.empty and "631N" in set(mj["stop_id"]), "expected auto-discovered merge junction at 631N"

    enriched = build_features_duckdb(
        arr_m, static, weather_hourly=wh_df, k_set=(1, 2, 3),
        physics=True, stations=stations_df, dwells_df=dwells_df, merge_junctions=mj,
    )
    assert len(enriched) == len(base_only)
    assert len(PHYSICS_FEATURES) == 27
    for c in PHYSICS_FEATURES:
        assert c in enriched.columns, f"missing physics feature {c}"

    # Physical track leaders & cross-route followers populated at shared merge track
    assert enriched["trk_gap_ahead"].notna().mean() > 0.5
    at_merge = enriched[enriched["u"] == "631N"]
    assert (at_merge["trk_leader_diff_route"] == 1.0).any(), "expected cross-route same-track followers at 631N"
    assert (enriched["n_merges_ahead"] >= 1.0).any()
    assert enriched["merge_other_max_lateness"].notna().any()
    assert (enriched["merge_pressure_score"] > 0.0).any()

    # Topology & weather interactions
    assert (enriched["frac_outdoor_ahead"] > 0.0).any()
    assert (enriched["frac_open_cut_ahead"] > 0.0).any()
    assert (enriched["n_river_crossings_ahead"] > 0.0).any()
    assert (enriched["outdoor_x_snow"] > 0.0).any()
    assert (enriched["outdoor_x_freeze"] > 0.0).any()

    # Origin gating on terminal turnaround (pos_u > 3 must have NaN inbound_lateness and 0.0 turnaround_excess)
    far = enriched[enriched["pos_u"] > 3.0]
    if len(far):
        assert far["inbound_lateness"].isna().all()
        assert (far["turnaround_excess"] == 0.0).all()

    # Corrupt dwells rejected: max recent_stop_dwell_sec <= 3600s
    assert enriched["recent_stop_dwell_sec"].dropna().max() < 200.0
    assert (enriched["newell_crowding_pressure"] >= 0.0).all()

    # Graceful NaN fallback when stations=None and actual_track/sched_track are absent
    arr_notrk = arr.drop(columns=["actual_track", "sched_track"]).copy()
    fb = build_features_duckdb(arr_notrk, static, weather_hourly=wh_df, k_set=(1, 2), physics=True, stations=None)
    assert fb["trk_gap_ahead"].isna().all()
    assert fb["frac_outdoor_ahead"].isna().all()
    assert fb["outdoor_x_snow"].isna().all()
    assert fb["station_activity"].isna().all()


def test_live_learned_physics_parity_and_nan_fallbacks(static):
    sim, arr, stations_df, wh_df, dwells_df = _sim_with_physics(static, days=2)
    arr_m = arr.copy()
    arr_m.loc[arr_m["stop_id"] == "631N", "actual_track"] = "M1"
    mj = discover_merge_junctions(arr_m, min_branch_count=3, min_branch_share=0.05)

    # Offline DuckDB + physics reference rows
    off = build_features_duckdb(
        arr_m, static, alerts_df=sim.alerts, weather_daily=sim.weather_daily, weather_hourly=wh_df,
        k_set=(1, 2, 3), physics=True, stations=stations_df, dwells_df=dwells_df, merge_junctions=mj,
    )
    # Pick a route 6 trip that traverses 631N (merge junction) with recent history
    a6 = arr_m[arr_m["route_id"].astype(str) == "6"].sort_values(["trip_key", "arrival_ts"])
    cand_tks = a6["trip_key"].unique()
    tk = cand_tks[len(cand_tks) // 2]
    g = a6[a6["trip_key"] == tk].sort_values("arrival_ts").reset_index(drop=True)
    sd_str, _, trip_id = tk.partition("|")
    sd = datetime.strptime(sd_str, "%Y%m%d").date()

    # Anchor at stop index 2 (has upstream history & traverses 631N downstream)
    u_idx = 2
    u_stop = str(g.iloc[u_idx]["stop_id"])
    now = float(g.iloc[u_idx]["arrival_ts"])
    upcoming = [(str(r.stop_id), float(r.arrival_ts)) for r in g.iloc[u_idx + 1 :].itertuples(index=False)]
    train = LiveTrain(
        trip_id=trip_id, route_id="6", direction="N", start_date=sd_str, feed="1234567S",
        stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
        service_date=sd, started=True, train_id=str(g.iloc[0]["train_id"]),
    )

    store = Store(":memory:")
    # Strictly causal store: only arrivals <= now!
    store.insert_arrivals(arr_m[arr_m["arrival_ts"] <= now])
    store.insert_dwells(dwells_df[dwells_df["stopped_to_ts"] <= now])

    from mta_delay_insights.models import ArrivalModel
    lctx = LearnedContext(
        ArrivalModel(), store, static, now=now,
        alerts_df=sim.alerts, weather_daily=sim.weather_daily, weather_hourly=wh_df,
        stations=stations_df, merge_junctions=mj,
    )
    live_rows = [lctx.state_for(train, upcoming[k - 1][0]) for k in (1, 2, 3)]
    assert all(r is not None for r in live_rows)
    live_df = batch_live_features(live_rows, lctx.fctx)

    off_sub = off[(off["trip_key"] == tk) & (off["u"] == u_stop) & (off["k"].isin([1, 2, 3]))].sort_values("k").reset_index(drop=True)
    live_df = live_df.sort_values("k").reset_index(drop=True)
    assert len(off_sub) == len(live_df) == 3

    # Exact train-serve parity across physics features!
    check_cols = [
        "trk_gap_ahead", "trk_leader_lateness", "trk_leader_diff_route", "trk_leader2_lateness", "trk_gap_ratio",
        "n_merges_ahead", "merge_other_max_lateness", "merge_other_min_gap", "merge_pressure_score",
        "frac_outdoor_ahead", "frac_open_cut_ahead", "n_river_crossings_ahead", "cbtc_frac_ahead",
        "outdoor_x_snow", "outdoor_x_precip", "outdoor_x_precip_3h", "outdoor_x_freeze",
        "outdoor_x_autumn_wet_leaf", "open_cut_x_autumn_wet_leaf",
        "recent_stop_dwell_sec", "dest_recent_dwell_sec", "headway_excess_sec",
        "station_activity", "newell_crowding_pressure",
    ]
    for c in check_cols:
        lv = live_df[c].to_numpy(dtype=float)
        ov = off_sub[c].to_numpy(dtype=float)
        both_nan = np.isnan(lv) & np.isnan(ov)
        both_fin = np.isfinite(lv) & np.isfinite(ov)
        assert np.all(both_nan | both_fin), f"NaN mismatch on {c}: live={lv} vs off={ov}"
        if both_fin.any():
            max_d = float(np.max(np.abs(lv[both_fin] - ov[both_fin])))
            assert max_d < 1e-3, f"Train-serve skew on {c}: max_diff={max_d} live={lv} off={ov}"

    # Graceful NaN fallback when stations=None and tracks are missing
    store2 = Store(":memory:")
    arr_notrk = arr_m[arr_m["arrival_ts"] <= now].copy()
    arr_notrk["actual_track"] = None
    arr_notrk["sched_track"] = None
    store2.insert_arrivals(arr_notrk)
    lctx_fb = LearnedContext(ArrivalModel(), store2, static, now=now, stations=None)
    row_fb = lctx_fb.state_for(train, upcoming[0][0])
    df_fb = batch_live_features([row_fb], lctx_fb.fctx)
    assert np.isnan(df_fb["trk_gap_ahead"].iloc[0])
    assert np.isnan(df_fb["frac_outdoor_ahead"].iloc[0])
    assert np.isnan(df_fb["outdoor_x_snow"].iloc[0])
    assert np.isnan(df_fb["station_activity"].iloc[0])
    store.close()
    store2.close()


def test_track_graph_mlx_numpy_onnx_fp16_parity_cqr_and_live_serving(static, tmp_path):
    sim, arr, stations_df, wh_df, dwells_df = _sim_with_physics(static, days=4)
    rows = build_features_duckdb(
        arr, static, alerts_df=sim.alerts, weather_daily=sim.weather_daily, weather_hourly=wh_df,
        k_set=(1, 2, 3, 4, 5), physics=True, stations=stations_df, dwells_df=dwells_df,
    )
    rows = rows.sort_values("t").reset_index(drop=True)
    n = len(rows)
    tr = rows.iloc[: int(n * 0.60)].copy()
    va = rows.iloc[int(n * 0.65) : int(n * 0.80)].copy()
    te = rows.iloc[int(n * 0.85) :].copy()

    cfg = TrackGraphConfig(max_k=5, d_model=32, d_stop=8, d_route=8, n_attn_layers=2, n_heads=4, dropout=0.05)
    model = TrackGraphModel.train(tr, va, config=cfg, epochs=3, batch_size=128, patience=3, seed=7)
    assert model.ready and model.backend == "mlx"
    assert model.cqr_by_k, "Val-only horizon-exact CQR must be fitted"
    assert "feed_excess" not in model.features

    # 1. Exact MLX vs Pure-NumPy parity (< 1e-3s!) + zero quantile crossing
    te_sample = te.head(120).copy()
    p_mlx = model.predict(te_sample, exact_fp32=True)
    p_np = model.predict_numpy(te_sample)
    assert (p_mlx["p10"] <= p_mlx["p50"]).all() and (p_mlx["p50"] <= p_mlx["p90"]).all()
    assert (p_np["p10"] <= p_np["p50"]).all() and (p_np["p50"] <= p_np["p90"]).all()
    max_diff_np = max(float((p_mlx[c] - p_np[c]).abs().max()) for c in ("p10", "p50", "p90"))
    assert max_diff_np < 1e-3, f"MLX vs NumPy diff {max_diff_np} >= 1e-3s"

    # 2. ONNX export + onnx.checker.check_model + ReferenceEvaluator numerical parity
    onnx_path = tmp_path / "tg.onnx"
    model.export_onnx(onnx_path, verify=True)
    proto = onnx.load(str(onnx_path))
    onnx.checker.check_model(proto, full_check=True)

    df_prof = model.with_profiles(te_sample.head(30))
    ds, _, _ = build_corridor_sequences(
        df_prof, model.vocab, max_k=model.config.max_k,
        state_scaler=model.state_scaler, hop_scaler=model.hop_scaler, fit_scalers=False,
    )
    vm = ds.valid_mask()
    sess = ReferenceEvaluator(str(onnx_path))
    o_p10, o_p50, o_p90, o_rho = sess.run(None, {
        "train_state": ds.train_state,
        "hop_feats": ds.hop_feats,
        "origin_stop_id": ds.origin_stop_id.astype(np.int64),
        "hop_stop_ids": ds.hop_stop_ids.astype(np.int64),
        "route_dir_id": ds.route_dir_id.astype(np.int64),
        "sched_hop_sec": ds.sched_hop_sec,
        "valid_mask": vm,
    })
    n_p10, n_p50, n_p90, n_rho = forward_numpy(
        model.weights, model.config, ds.train_state, ds.hop_feats,
        ds.origin_stop_id, ds.hop_stop_ids, ds.route_dir_id, ds.sched_hop_sec, vm,
    )
    assert float(np.max(np.abs(o_p50 - n_p50))) < 1e-3
    assert float(np.max(np.abs(o_p10 - n_p10))) < 1e-3
    assert float(np.max(np.abs(o_p90 - n_p90))) < 1e-3

    # 3. Compact FP16 flat-weight binary export + magic header verify + < 0.05s parity vs FP32 MLX
    fp16_dir = tmp_path / "fp16"
    bin_path, meta_path = model.export_fp16_bundle(fp16_dir)
    assert bin_path.read_bytes()[:8] == TRACK_GRAPH_FP16_MAGIC
    ok, msg = verify_fp16_binary(bin_path, meta_path)
    assert ok, msg
    m16 = load_fp16_bundle(fp16_dir)
    assert m16.ready and m16.backend == "numpy_fp16" and m16.mlx_model is None
    p_16 = m16.predict(te_sample)
    max_diff_16 = max(float((p_mlx[c] - p_16[c]).abs().max()) for c in ("p10", "p50", "p90"))
    assert max_diff_16 < 0.05, f"MLX vs FP16 diff {max_diff_16} >= 0.05s"

    # Full default-size d_model=128 model FP16 weight size check (~1.1 MB)
    from mta_delay_insights.models.track_graph import TrackGraphNet, write_fp16_weights
    import mlx.core as mx
    full_cfg = TrackGraphConfig()
    full_net = TrackGraphNet(full_cfg)
    mx.eval(full_net.parameters())
    _, full_fmt = write_fp16_weights(extract_numpy_weights(full_net), tmp_path / "full_fp16.bin")
    assert 800_000 <= full_fmt["total_bytes"] <= 1_500_000, f"unexpected full FP16 size: {full_fmt['total_bytes']}"

    # 4. Save / Load round-trip (MLX and CPU-only modes)
    save_dir = tmp_path / "saved_tg"
    model.save(save_dir, export_onnx=True, export_fp16=True)
    m_reloaded = TrackGraphModel.load(save_dir, prefer_mlx=True)
    m_cpu = TrackGraphModel.load(save_dir, prefer_mlx=False)
    assert (m_reloaded.predict(te_sample, exact_fp32=True)["p50"] - p_mlx["p50"]).abs().max() < 1e-4
    assert (m_cpu.predict(te_sample)["p50"] - p_mlx["p50"]).abs().max() < 0.05

    # 5. Live serving in LearnedContext (with calibrated feed blend AND Stage 2 LiveFeedFusionModel!)
    store = Store(":memory:")
    store.insert_arrivals(arr)
    store.insert_dwells(dwells_df)
    a6 = arr[arr["route_id"].astype(str) == "6"].sort_values(["trip_key", "arrival_ts"])
    tk = a6["trip_key"].unique()[len(a6["trip_key"].unique()) // 2]
    g = a6[a6["trip_key"] == tk].sort_values("arrival_ts")
    sd_str, _, trip_id = tk.partition("|")
    sd = datetime.strptime(sd_str, "%Y%m%d").date()
    now = float(g.iloc[1]["arrival_ts"])
    upcoming = [(str(r.stop_id), float(r.arrival_ts)) for r in g.iloc[2:6].itertuples(index=False)]
    live_tr = LiveTrain(
        trip_id=trip_id, route_id="6", direction="N", start_date=sd_str, feed="1234567S",
        stops=upcoming, next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
        service_date=sd, started=True,
    )
    lctx = LearnedContext(
        m16, store, static, now=now, alerts_df=sim.alerts,
        weather_daily=sim.weather_daily, weather_hourly=wh_df, stations=stations_df,
    )
    preds_live = lctx.predict_many(live_tr, [s for s, _ in upcoming], feed_spread=120.0, feed_bias=10.0)
    assert len(preds_live) == len(upcoming)
    for _sid, r in preds_live.items():
        assert r["blended"] is True and r["lo_ts"] <= r["eta_ts"] <= r["hi_ts"]

    # Attach Stage 2 LiveFeedFusionModel onto TrackGraphModel
    rng = np.random.default_rng(1)
    tr_feed = tr.copy()
    tr_feed["feed_excess"] = tr_feed["delta_sec"] + rng.normal(0, 15, len(tr_feed))
    fm = LiveFeedFusionModel.train(tr_feed, model, n_estimators=25, seed=1)
    assert fm.ready
    model.fusion_model = fm
    lctx_f = LearnedContext(
        model, store, static, now=now, alerts_df=sim.alerts,
        weather_daily=sim.weather_daily, weather_hourly=wh_df, stations=stations_df,
    )
    pf = lctx_f.predict(live_tr, upcoming[0][0], feed_spread=120.0)
    assert pf is not None and pf["blended"] is True and pf["lo_ts"] <= pf["eta_ts"] <= pf["hi_ts"]
    store.close()


def test_train_track_graph_pipeline_and_bundle_integration(static, tmp_path, monkeypatch):
    from tests.test_lake import make_lake

    sim, arr, stations_df, wh_df, dwells_df = _sim_with_physics(static, days=4)
    rows = build_features_duckdb(
        arr, static, alerts_df=sim.alerts, weather_daily=sim.weather_daily, weather_hourly=wh_df,
        k_set=(1, 2, 3), physics=True, stations=stations_df, dwells_df=dwells_df,
    )
    tg_out = tmp_path / "tg_artifacts"
    cfg = TrackGraphConfig(max_k=3, d_model=24, d_stop=8, d_route=8, n_attn_layers=1, n_heads=4)
    mdl = train_and_evaluate_track_graph(
        rows, out_dir=tg_out, config=cfg, epochs=2, batch_size=128,
        export_onnx=True, export_fp16=True, seed=7, n_boot=50,
    )
    for fn in ("track_graph.safetensors", "track_graph.meta.json", "track_graph.onnx", "track_graph_fp16.bin", "track_graph.card.json"):
        assert (tg_out / fn).exists(), f"missing exported artifact {fn}"
    card = json.loads((tg_out / "track_graph.card.json").read_text())
    assert card["status"] == "ok" and card["evaluation"]["crossing_rate"] == 0.0
    assert "by_k" in card["evaluation"] and "mae_ci95" in card["day_clustered_ci"]
    assert card["parity"]["mlx_vs_numpy_max_abs_sec"] < 1e-3
    assert card["parity"]["mlx_vs_fp16_max_abs_sec"] < 0.05

    # Integrate into pipeline/bundle.py + private_findings() magic header validation
    lk_root = tmp_path / "lk"
    lk_root.mkdir()
    lake, _, _, _, _, _ = make_lake(static, lk_root, monkeypatch)
    card_arr = {"status": "ok", "trained_at": "2026-10-08", "n_train": 100, "evaluation": {"mae_model": 55.0, "mae_schedule": 85.0, "coverage_p10_p90": 0.80}}
    (tmp_path / "card.json").write_text(json.dumps(card_arr))
    delay_doc = {
        "generated_at": 1.0,
        "lifetime": {"all": {"survival": [1.0, 0.5]}},
        "hazard_model": {
            "version": 1, "type": "discrete_logistic_hazard", "bin_sec": 300.0, "n_bins": 4,
            "covariates": ["cause_signal"], "alpha": [-2.0, -1.8, -1.6, -1.5], "beta": [0.8],
            "x_mean": [0.5], "x_std": [0.5], "n_train": 100, "n_events": 80,
        },
        "holdout": {"hazard_model": {"c_index": 0.78, "by_horizon": {"30": {"brier": 0.12, "ece": 0.04}}}},
    }
    (tmp_path / "delay.json").write_text(json.dumps(delay_doc))
    bundle_out = tmp_path / "bundle_tg"
    m = bd.build(
        lake, static, bundle_out, days=10, carry_rows=50_000,
        now=datetime(2026, 10, 31, 12, 0, tzinfo=NY_TZ),
        delay_model=tmp_path / "delay.json", arrival_card=tmp_path / "card.json",
        track_graph_dir=tg_out,
    )
    assert {"track_graph.card.json", "track_graph.meta.json", "track_graph_fp16.bin"} <= set(m["files"])
    assert "track_graph" in m["models"] and m["models"]["track_graph"]["has_fp16"] is True
    assert "hazard_model" in m["models"] and m["models"]["hazard_model"]["holdout_c_index"] == 0.78
    assert bd.private_findings(bundle_out) == []
    ok_g, fails_g = bd.gate(bundle_out, min_routes=1, require_weekend_bands=False, min_coverage=0.0, max_coverage=1.0)
    assert ok_g, fails_g

    # Any other .bin file is STILL rejected by private_findings!
    (bundle_out / "other.bin").write_bytes(TRACK_GRAPH_FP16_MAGIC + b"\x01\x00\x00\x00\x01\x00\x00\x00\x00\x00")
    assert any("other.bin: not a JSON table" in x for x in bd.private_findings(bundle_out))
    (bundle_out / "other.bin").unlink()

    # Corrupt/tampered track_graph_fp16.bin magic header is rejected!
    orig_bytes = (bundle_out / "track_graph_fp16.bin").read_bytes()
    (bundle_out / "track_graph_fp16.bin").write_bytes(b"BADMAGIC" + orig_bytes[8:])
    assert any("invalid track_graph_fp16 binary" in x for x in bd.private_findings(bundle_out))


def test_train_track_graph_cli_from_parquet_partitions(static, tmp_path):
    from pipeline.train_track_graph import main as tg_main

    sim, arr, stations_df, wh_df, dwells_df = _sim_with_physics(static, days=4)
    rows = build_features_duckdb(
        arr, static, alerts_df=sim.alerts, weather_daily=sim.weather_daily, weather_hourly=wh_df,
        k_set=(1, 2, 3), physics=True, stations=stations_df, dwells_df=dwells_df,
    )
    rows["day"] = pd.to_datetime(rows["t"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.strftime("%Y-%m-%d")
    feat_dir = tmp_path / "features"
    days_sorted = sorted(rows["day"].unique())
    assert len(days_sorted) >= 3
    for d_str in days_sorted:
        p = feat_dir / f"day={d_str}" / "rows.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        rows[rows["day"] == d_str].to_parquet(p, index=False)

    out_dir = tmp_path / "cli_out"
    rc = tg_main([
        "--lake", str(tmp_path / "missing_lake"),
        "--features-dir", str(feat_dir),
        "--out", str(out_dir),
        "--start", days_sorted[0],
        "--end", days_sorted[-1],
        "--test-from", days_sorted[-1],
        "--val-days", "1",
        "--max-k", "3",
        "--d-model", "24",
        "--n-attn-layers", "1",
        "--epochs", "2",
        "--batch-size", "128",
        "--export-onnx",
        "--export-fp16",
    ])
    assert rc == 0
    for fn in ("track_graph.safetensors", "track_graph.meta.json", "track_graph.onnx", "track_graph_fp16.bin", "track_graph.card.json"):
        assert (out_dir / fn).exists(), f"CLI did not write {fn}"
    card = json.loads((out_dir / "track_graph.card.json").read_text())
    assert card["status"] == "ok" and card["n_physics_features"] >= 15

