"""Comprehensive fast unit tests for Phase 3B R&D stack (research/).

All fixtures are strictly synthetic (never reads data/trips/).
Covers:
  1. research.physics_features (physical track leaders, auto-discovered merges,
     outdoor x weather + CBTC + river crossings, turnaround carry-over, Newell dwells)
  2. research.track_graph_mlx (real Apple MLX GPU forward/backward on Device(gpu, 0),
     strict quantile & horizon monotonicity, .safetensors checkpoint roundtrip)
  3. research.survival_hazard (left-truncated right-censored likelihood, IPCW Brier,
     ECE, Harrell's C-index vs Marginal KM, corrupt 1970/41h & terminal filtering)
  4. research.mondrian_cqr (Mondrian regime CQR + causal delayed-feedback Online ACI)
  5. research.transfer_sim (<0.2ms analytical bimodal CDF + 64-particle shared-track
     queueing rollout with 75s/95s headways & Newell feedback)
  6. research.run_overnight (Teacher->Student <400 KB distillation + report renderer)
"""
from __future__ import annotations

import math
import time
from pathlib import Path

import mlx.core as mx
import numpy as np
import pandas as pd
import pytest

from mta_delay_insights.models.arrival import train_arrival_model
from mta_delay_insights.models.features import ROUTE_CODE, STATE_ONLY_FEATURES
from research.mondrian_cqr import MondrianCQR, OnlineACI, assign_mondrian_groups, simulate_online_aci
from research.physics_features import (
    PHYSICS_FEATURES,
    discover_merge_junctions,
    enrich_features_duckdb,
    load_station_topology,
)
from research.run_overnight import distill_teacher_to_student, render_markdown_report
from research.survival_hazard import (
    DiscreteSurvivalHazardModel,
    MarginalKaplanMeier,
    conditional_survival_summary,
    discrete_hazard_loglik,
    evaluate_survival_model,
    expand_person_period,
    prepare_station_hold_events,
)
from research.track_graph_mlx import (
    TrackGraphConfig,
    benchmark_gpu_throughput,
    load_checkpoint,
    predict_track_graph_mlx,
    save_checkpoint,
    train_track_graph_mlx,
)
from research.transfer_sim import (
    CBTC_MIN_HEADWAY_SEC,
    FIXED_BLOCK_MIN_HEADWAY_SEC,
    ConnectingTrainForecast,
    SharedTrackParticleSimulator,
    analytical_bimodal_transfer,
    deterministic_transfer,
)


# ----------------------------------------------------------------------------- Synthetic Data Helpers

def _make_synthetic_subway_network(n_trips_per_branch: int = 24, seed: int = 42):
    """Build synthetic arrivals, base feature rows, stations, and dwells with known physics.

    Topology:
      - Branch F: F23N (Bk, Viaduct/Outdoor, CBTC) -> A41N (Bk, Subway) -> M1N (M, Subway, MERGE on track T1) -> M2N (M, Subway)
      - Branch G: G23N (Bk, Open Cut/Outdoor, CBTC) -> M1N (M, Subway, MERGE on track T1) -> M2N (M, Subway)
      - Express E: E23N (Bk, Subway) -> M1N (M, Subway, track T3 -- DIFFERENT physical track!) -> M2N (M, Subway, track T3)
      - Inbound F southbound trips turning around at F23 (terminal F23S -> outbound F23N!)
    """
    rng = np.random.default_rng(seed)
    # Use an October wet-leaf timestamp (2026-10-15 08:00 EDT = 1792065600)
    t_base = 1792065600.0

    stations = pd.DataFrame([
        {"gtfs_stop_id": "F23", "structure": "Viaduct", "borough": "Bk", "cbd": False, "daytime_routes": "F G", "complex_id": 10},
        {"gtfs_stop_id": "G23", "structure": "Open Cut", "borough": "Bk", "cbd": False, "daytime_routes": "G", "complex_id": 11},
        {"gtfs_stop_id": "A41", "structure": "Subway", "borough": "Bk", "cbd": False, "daytime_routes": "A C F", "complex_id": 12},
        {"gtfs_stop_id": "E23", "structure": "Subway", "borough": "Bk", "cbd": False, "daytime_routes": "E", "complex_id": 13},
        {"gtfs_stop_id": "M1", "structure": "Subway", "borough": "M", "cbd": True, "daytime_routes": "F G E", "complex_id": 14},
        {"gtfs_stop_id": "M2", "structure": "Subway", "borough": "M", "cbd": True, "daytime_routes": "F G E", "complex_id": 15},
        {"gtfs_stop_id": "O1", "structure": "Open Cut", "borough": "Q", "cbd": False, "daytime_routes": "F", "complex_id": 16},
    ])

    arr_rows = []
    feat_rows = []

    for i in range(n_trips_per_branch):
        t0 = t_base + i * 360.0
        # 1. Inbound southbound F train arriving late at F23S (turns into outbound F_i 300s later!)
        in_lat = 420.0 if (i % 2 == 0) else 30.0
        in_sched_term = t0 - 240.0
        in_act_term = in_sched_term + in_lat
        # Ensure inbound finishes strictly before outbound departs
        out_sched_orig = t0 + 180.0
        out_lat_0 = max(0.0, in_lat - (out_sched_orig - in_sched_term)) + float(rng.normal(20.0, 10.0))
        out_act_orig = max(in_act_term + 120.0, out_sched_orig + out_lat_0)
        out_lat_0 = out_act_orig - out_sched_orig

        arr_rows.append({
            "trip_key": f"IN_F_{i}", "trip_id": f"IN_F_{i}", "route_id": "F", "direction": "S",
            "stop_id": "A41S", "arrival_ts": in_act_term - 180.0, "sched_arrival_ts": in_sched_term - 180.0,
            "lateness_sec": in_lat, "sched_headway_sec": 360.0, "actual_track": "T2", "sched_track": "T2",
            "train_id": f"CONSIST_{i}", "confidence": 0.95,
        })
        arr_rows.append({
            "trip_key": f"IN_F_{i}", "trip_id": f"IN_F_{i}", "route_id": "F", "direction": "S",
            "stop_id": "F23S", "arrival_ts": in_act_term, "sched_arrival_ts": in_sched_term,
            "lateness_sec": in_lat, "sched_headway_sec": 360.0, "actual_track": "T2", "sched_track": "T2",
            "train_id": f"CONSIST_{i}", "confidence": 0.95,
        })

        # 2. Competing G train on branch G23N -> M1N (track T1) -> M2N (track T1)
        g_sched = [t0 + 60.0, t0 + 240.0, t0 + 360.0]
        g_lat = 210.0 if (i % 3 == 0) else 25.0
        g_stops = ["G23N", "M1N", "M2N"]
        for s_idx, sid in enumerate(g_stops):
            arr_rows.append({
                "trip_key": f"G_{i}", "trip_id": f"G_{i}", "route_id": "G", "direction": "N",
                "stop_id": sid, "arrival_ts": g_sched[s_idx] + g_lat + s_idx * 5.0,
                "sched_arrival_ts": g_sched[s_idx], "lateness_sec": g_lat + s_idx * 5.0,
                "sched_headway_sec": 360.0, "actual_track": "T1", "sched_track": "T1",
                "train_id": f"G_TR_{i}", "confidence": 0.95,
            })

        # 3. Express E train on track T3 (should NEVER be treated as physical-track leader of F/G on T1!)
        e_sched = [t0 + 170.0, t0 + 350.0, t0 + 470.0]
        e_lat = 950.0  # Extreme lateness on express track T3
        for s_idx, sid in enumerate(["E23N", "M1N", "M2N"]):
            arr_rows.append({
                "trip_key": f"E_{i}", "trip_id": f"E_{i}", "route_id": "E", "direction": "N",
                "stop_id": sid, "arrival_ts": e_sched[s_idx] + e_lat,
                "sched_arrival_ts": e_sched[s_idx], "lateness_sec": e_lat,
                "sched_headway_sec": 360.0, "actual_track": "T3", "sched_track": "T3",
                "train_id": f"E_TR_{i}", "confidence": 0.95,
            })

        # 4. Outbound F train: F23N -> A41N -> M1N (track T1!) -> M2N (track T1!) -> O1N (Open Cut Outdoor!)
        f_stops = ["F23N", "A41N", "M1N", "M2N", "O1N"]
        f_sched = [out_sched_orig, out_sched_orig + 120.0, out_sched_orig + 270.0, out_sched_orig + 390.0, out_sched_orig + 510.0]
        f_lats = [out_lat_0, out_lat_0 + 15.0, out_lat_0 + 35.0, out_lat_0 + 50.0, out_lat_0 + 70.0]
        f_acts = [s + l for s, l in zip(f_sched, f_lats)]
        for s_idx, sid in enumerate(f_stops):
            arr_rows.append({
                "trip_key": f"F_{i}", "trip_id": f"F_{i}", "route_id": "F", "direction": "N",
                "stop_id": sid, "arrival_ts": f_acts[s_idx], "sched_arrival_ts": f_sched[s_idx],
                "lateness_sec": f_lats[s_idx], "sched_headway_sec": 360.0,
                "actual_track": "T1", "sched_track": "T1", "train_id": f"CONSIST_{i}", "confidence": 0.95,
            })

        # Feature rows for F_i across u -> d pairs
        for u_i in range(len(f_stops) - 1):
            for d_i in range(u_i + 1, len(f_stops)):
                feat_rows.append({
                    "trip_key": f"F_{i}", "route_id": "F", "direction": "N",
                    "u": f_stops[u_i], "d": f_stops[d_i],
                    "t": f_acts[u_i], "t_d": f_acts[d_i], "sched_d": f_sched[d_i],
                    "k": d_i - u_i, "sched_run_sec": f_sched[d_i] - f_sched[u_i],
                    "delta_sec": f_lats[d_i] - f_lats[u_i],
                    "lateness_u": f_lats[u_i], "pos_u": float(u_i),
                    "gap_ahead_sec": 450.0, "sched_headway_sec": 360.0,
                    "snow_cm": 2.5, "precip_hr_mm": 3.0, "precip_3h_mm": 6.0, "temp_c": -1.5,
                    "alert_active": float(i % 4 == 0),
                })

    # Dwells including 1 corrupt 1970 record and 1 corrupt 41h record that MUST be filtered out!
    dwells = pd.DataFrame([
        {"trip_key": "BAD_1970", "route_id": "F", "direction": "N", "stop_id": "F23N",
         "stopped_from_ts": 8_000_000.0, "stopped_to_ts": 8_000_050.0, "dwell_sec": 50.0, "polls": 2.0},
        {"trip_key": "BAD_41H", "route_id": "F", "direction": "N", "stop_id": "F23N",
         "stopped_from_ts": t_base - 200.0, "stopped_to_ts": t_base - 100.0, "dwell_sec": 148_000.0, "polls": 999.0},
        {"trip_key": "GOOD_DW", "route_id": "F", "direction": "N", "stop_id": "F23N",
         "stopped_from_ts": t_base - 120.0, "stopped_to_ts": t_base - 45.0, "dwell_sec": 75.0, "polls": 3.0},
        {"trip_key": "FUTURE_DW", "route_id": "F", "direction": "N", "stop_id": "F23N",
         "stopped_from_ts": t_base + 50_000.0, "stopped_to_ts": t_base + 50_200.0, "dwell_sec": 200.0, "polls": 5.0},
    ])
    return pd.DataFrame(arr_rows), pd.DataFrame(feat_rows), stations, dwells


def _make_synthetic_corridor_df(n_trips: int = 120, max_k: int = 8, seed: int = 7) -> pd.DataFrame:
    """Build a synthetic dense-k feature table with realistic learnable signal for MLX & GBDT tests."""
    rng = np.random.default_rng(seed)
    t0 = 1795000000.0
    stops = [f"S{j:02d}N" for j in range(max_k + 4)]
    rows = []
    for i in range(n_trips):
        tk = f"T{i:04d}"
        rt = "F" if i % 2 == 0 else "A"
        lat_u = float(rng.normal(60.0, 90.0))
        alert = float(i % 5 == 0)
        snow = 3.0 if (i % 7 == 0) else 0.0
        trk_lead_lat = float(rng.normal(80.0, 100.0))
        t_trip = t0 + i * 300.0

        # True per-hop excess driven by alert, snow x outdoor, and track leader
        hop_deltas = []
        for h in range(max_k):
            outdoor_h = 1.0 if h >= max_k // 2 else 0.0
            mu_h = 4.0 + 18.0 * alert + 12.0 * snow * outdoor_h + 0.06 * max(0.0, trk_lead_lat)
            hop_deltas.append(float(rng.normal(mu_h, 12.0 + 6.0 * alert)))

        cum_delta = np.cumsum(hop_deltas)
        u_stop = stops[0]
        for k in range(1, max_k + 1):
            sched_run = 100.0 * k
            d_stop = stops[k]
            frac_out = float(np.mean([1.0 if h >= max_k // 2 else 0.0 for h in range(k)]))
            rows.append({
                "trip_key": tk, "route_id": rt, "direction": "N", "u": u_stop, "d": d_stop,
                "t": t_trip, "t_d": t_trip + sched_run + float(cum_delta[k - 1]),
                "sched_d": t_trip - lat_u + sched_run, "source": "synthetic",
                "delta_sec": float(cum_delta[k - 1]),
                "route_code": float(ROUTE_CODE.get(rt, 0)), "direction_code": 0.0, "cause_code": 0.0,
                "k": k, "sched_run_sec": sched_run, "sched_sec_per_stop": 100.0,
                "log_sched_run": math.log1p(sched_run),
                "lateness_u": lat_u, "mom1": float(rng.normal(0, 15)), "mom3": float(rng.normal(0, 30)),
                "gap_ahead_sec": 360.0 + float(rng.normal(0, 80)), "gap_behind_sec": 360.0,
                "headway_ratio": 1.0, "leader_lateness": trk_lead_lat, "leader_same_route": 1.0,
                "leader_mom1": 0.0, "leader2_lateness": 50.0, "gap_ahead_2": 720.0,
                "sched_headway_sec": 360.0, "seg_recent_excess": float(cum_delta[k - 1] * 0.4),
                "seg_last_excess": float(cum_delta[k - 1] * 0.4), "seg_staleness": 240.0,
                "downstream_recent_excess": float(cum_delta[k - 1] * 0.5),
                "dest_recent_lateness": trk_lead_lat * 0.8, "feed_excess": np.nan,
                "track_changed": 0.0, "reconstructed_track_changed": 0.0,
                "pos_u": 1.0, "stops_to_end": float(max_k + 2), "d_is_last": float(k == max_k),
                "hour_sin": math.sin(2 * math.pi * ((i % 24) / 24.0)),
                "hour_cos": math.cos(2 * math.pi * ((i % 24) / 24.0)),
                "hour": float(i % 24), "dow": 2.0, "daytype": 0.0, "band": 1.0,
                "weekend": 0.0, "peak": 1.0, "holiday": 0.0,
                "prof_seg_excess": np.nan, "prof_route_lateness": np.nan, "sum_k1_prof": np.nan,
                "route_recent_lateness": 40.0 + 60.0 * alert, "net_recent_lateness": 30.0,
                "route_arrivals_30": 18.0, "clim_rate": 0.1,
                "precip_mm": snow * 2.0, "heat": 0.0, "temp_c": -1.0 if snow > 0 else 18.0,
                "precip_hr_mm": snow, "precip_3h_mm": snow * 2.0, "snow_cm": snow, "wind_kmh": 15.0,
                "wcode_group": 0.0, "nws_any": 0.0, "nws_severe": 0.0,
                "alert_active": alert, "planned_active": 0.0, "alert_n": alert,
                "alert_age_min": 15.0 * alert, "net_alert_n": alert * 2.0,
                "venue_event_w": 0.0, "street_event_w": 0.0, "news_w": 0.0,
                # Physics features
                "trk_gap_ahead": 360.0, "trk_leader_lateness": trk_lead_lat,
                "trk_leader_diff_route": float(i % 2), "trk_leader2_lateness": 40.0, "trk_gap_ratio": 1.0,
                "n_merges_ahead": float(k >= 3), "merge_other_max_lateness": 100.0 * alert,
                "merge_other_min_gap": 120.0, "merge_pressure_score": 1.5 * alert,
                "frac_outdoor_ahead": frac_out, "frac_open_cut_ahead": 0.0,
                "n_river_crossings_ahead": float(k >= 2), "cbtc_frac_ahead": 0.5,
                "outdoor_x_snow": frac_out * snow, "outdoor_x_precip": frac_out * snow,
                "outdoor_x_precip_3h": frac_out * snow * 2.0, "outdoor_x_freeze": frac_out * float(snow > 0),
                "outdoor_x_autumn_wet_leaf": 0.0, "open_cut_x_autumn_wet_leaf": 0.0,
                "inbound_lateness": 120.0, "layover_slack": 60.0, "turnaround_excess": 60.0,
                "recent_stop_dwell_sec": 55.0, "dest_recent_dwell_sec": 55.0,
                "headway_excess_sec": 45.0, "station_activity": 2.0, "newell_crowding_pressure": 90.0,
            })
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------------- 1. Physics Features Tests

def test_physics_features_end_to_end_causality_and_topology():
    arr, base, stations, dwells = _make_synthetic_subway_network(n_trips_per_branch=20)

    # 1. Auto-discover merge junctions: (M1N, T1) has incoming branches A41N and G23N; (M1N, T3) has only E23N!
    mj = discover_merge_junctions(arr, min_branch_count=5, min_branch_share=0.05)
    discovered_pairs = set(zip(mj["stop_id"], mj["actual_track"]))
    assert ("M1N", "T1") in discovered_pairs
    assert ("M1N", "T3") not in discovered_pairs
    m1_branches = set(mj[(mj["stop_id"] == "M1N") & (mj["actual_track"] == "T1")]["prev_stop"])
    assert m1_branches == {"A41N", "G23N"}

    # 2. Enrich features
    enr = enrich_features_duckdb(base, arr, stations=stations, dwells_df=dwells, merge_junctions=mj)
    assert len(enr) == len(base)
    for col in PHYSICS_FEATURES:
        assert col in enr.columns, f"missing physics feature {col}"

    # 3. Same-physical-track leader MUST NOT pick up Express E (lateness 950s on track T3)!
    at_m1 = enr[enr["u"] == "M1N"]
    assert len(at_m1) > 0
    assert at_m1["trk_leader_lateness"].dropna().max() < 600.0, "leaked express track T3 leader onto local track T1!"
    # Cross-route same-track follower (F following G on T1) must be detected!
    assert (at_m1["trk_leader_diff_route"] == 1.0).any()

    # 4. Downstream merge-junction pressure along A41N -> M2N (crosses merge M1N!)
    crosses_merge = enr[(enr["u"] == "A41N") & (enr["d"] == "M2N")]
    assert (crosses_merge["n_merges_ahead"] >= 1.0).all()
    assert crosses_merge["merge_other_max_lateness"].notna().any()
    assert (crosses_merge["merge_other_min_gap"].dropna() > 0.0).all(), "strict causality violated on merge gap!"

    # 5. Structure x weather + CBTC + river crossings
    # F23N (Bk, Viaduct, CBTC) -> A41N (Bk, Subway) -> M1N (M, Subway) -> M2N (M) -> O1N (Q, Open Cut Outdoor!)
    f23_to_m1 = enr[(enr["u"] == "F23N") & (enr["d"] == "M1N")]
    assert np.allclose(f23_to_m1["n_river_crossings_ahead"].values, 1.0)
    m2_to_o1 = enr[(enr["u"] == "M2N") & (enr["d"] == "O1N")]
    assert np.allclose(m2_to_o1["frac_outdoor_ahead"].values, 1.0)
    assert np.allclose(m2_to_o1["frac_open_cut_ahead"].values, 1.0)
    assert np.allclose(m2_to_o1["n_river_crossings_ahead"].values, 1.0)
    assert np.allclose(m2_to_o1["outdoor_x_snow"].values, 2.5)
    assert np.allclose(m2_to_o1["outdoor_x_precip_3h"].values, 6.0)
    assert np.allclose(m2_to_o1["outdoor_x_freeze"].values, 1.0)
    assert np.allclose(m2_to_o1["outdoor_x_autumn_wet_leaf"].values, 1.0)
    assert np.allclose(m2_to_o1["open_cut_x_autumn_wet_leaf"].values, 1.0)

    # 6. Terminal turnaround carry-over: check near origin
    orig_rows = enr[enr["pos_u"] <= 3.0]
    assert orig_rows["inbound_lateness"].notna().any()
    assert (orig_rows["turnaround_excess"] >= 0.0).all()

    # 7. Newell dwell-headway crowding: corrupt 1970 (50s), 41h (148000s), and future (200s) dwells excluded!
    early_f23 = enr[(enr["u"] == "F23N") & (enr["t"] < 1792065600.0 + 1000.0)]
    dw_vals = early_f23["recent_stop_dwell_sec"].dropna()
    assert len(dw_vals) > 0
    assert np.allclose(dw_vals.values, 75.0, atol=1e-3), f"corrupt or future dwell leaked: {dw_vals.tolist()}"
    # Trips with positive headway excess (gap > sched_hw) have positive Newell crowding; bunched followers have 0!
    assert (enr["newell_crowding_pressure"] > 0.0).any()
    assert (enr["newell_crowding_pressure"] >= 0.0).all()


# ----------------------------------------------------------------------------- 2. MLX GPU TrackGraphNet Tests

def test_track_graph_mlx_gpu_forward_backward_monotonic_and_checkpoint(tmp_path: Path):
    dev = str(mx.default_device())
    assert "gpu" in dev.lower(), f"Expected Apple MLX GPU device, got {dev}"

    df = _make_synthetic_corridor_df(n_trips=110, max_k=8, seed=11)
    tr = df.iloc[: 70 * 8].reset_index(drop=True)
    va = df.iloc[70 * 8 : 90 * 8].reset_index(drop=True)
    te = df.iloc[90 * 8 :].reset_index(drop=True)

    cfg = TrackGraphConfig(max_k=8, d_model=32, d_stop=8, d_route=8, n_attn_layers=1, n_heads=2, dropout=0.05)
    art = train_track_graph_mlx(tr, va, config=cfg, epochs=4, batch_size=32, lr=3e-3, patience=4, seed=11)
    assert "gpu" in art.device.lower()
    assert len(art.history) >= 1
    assert math.isfinite(art.history[-1]["train_loss"])

    pred = predict_track_graph_mlx(art, te)
    assert len(pred) == len(te)
    assert np.isfinite(pred[["p10", "p50", "p90", "rho_corr"]].values).all()

    # Strict non-crossing guarantee: p10 <= p50 <= p90 everywhere!
    assert (pred["p10"] <= pred["p50"] + 1e-6).all()
    assert (pred["p50"] <= pred["p90"] + 1e-6).all()
    assert ((pred["rho_corr"] > 0.0) & (pred["rho_corr"] < 1.0)).all()

    # Strict arrival-time monotonicity across horizons k=1..8 for every corridor!
    te_chk = te[["trip_key", "u", "k", "sched_d", "lateness_u"]].copy()
    te_chk["eta"] = te_chk["sched_d"] + te_chk["lateness_u"] + pred["p50"].values
    te_chk["width"] = pred["p90"].values - pred["p10"].values
    for (_tk, _u), g in te_chk.groupby(["trip_key", "u"]):
        g = g.sort_values("k")
        assert (np.diff(g["eta"].values) >= -1e-4).all(), "Arrival time decreased along horizon k!"

    # Raw (pre-CQR) width must be strictly monotonically increasing with k by construction!
    pred_raw = predict_track_graph_mlx(art, te, apply_cqr=False)
    te_chk["raw_width"] = pred_raw["p90"].values - pred_raw["p10"].values
    for (_tk, _u), g in te_chk.groupby(["trip_key", "u"]):
        g = g.sort_values("k")
        assert (np.diff(g["raw_width"].values) >= -1e-4).all(), "Raw coherent width was not increasing with k!"

    # Checkpoint .safetensors save/load roundtrip
    ckpt = save_checkpoint(art, tmp_path / "tg_smoke.safetensors")
    assert ckpt.exists()
    loaded = load_checkpoint(ckpt)
    pred2 = predict_track_graph_mlx(loaded, te)
    assert np.allclose(pred["p50"].values, pred2["p50"].values, atol=1e-3)
    assert np.allclose(pred["p10"].values, pred2["p10"].values, atol=1e-3)
    assert np.allclose(pred["p90"].values, pred2["p90"].values, atol=1e-3)

    # GPU throughput micro-benchmark
    bench = benchmark_gpu_throughput(batch_size=64, n_warmup=1, n_iters=3, config=cfg)
    assert "gpu" in bench["device"].lower()
    assert bench["forward_corridors_per_sec"] > 100.0


# ----------------------------------------------------------------------------- 3. Survival Hazard Tests

def test_survival_hazard_left_truncated_right_censored_and_hygiene():
    rng = np.random.default_rng(19)
    n = 900
    # Covariate x0 strongly shifts hazard rate (e.g. severe signal fault vs quick door hold)
    x0 = rng.normal(0.0, 1.0, size=n)
    x1 = rng.binomial(1, 0.4, size=n).astype(float)
    # True exponential clearance time depending on covariates + left truncation at 120s
    rate = np.exp(-6.2 + 0.85 * x0 - 0.6 * x1)  # per-second hazard
    true_dur = 120.0 + rng.exponential(1.0 / rate)
    cens_time = 120.0 + rng.uniform(300.0, 3600.0, size=n)
    obs_dur = np.minimum(true_dur, cens_time)
    event = (true_dur <= cens_time).astype(np.int32)
    # Administrative censoring at 3600s
    event = np.where(obs_dur >= 3600.0, 0, event)
    obs_dur = np.minimum(obs_dur, 3600.0)

    ev_df = pd.DataFrame({
        "start_ts": 1795000000.0 + np.arange(n) * 60.0,
        "entry_sec": np.full(n, 120.0),
        "duration_sec": obs_dur,
        "event": event,
        "x0": x0,
        "x1": x1,
    })

    # Verify person-period expansion exactness & log-likelihood finiteness
    X_pp, b_pp, y_pp, _ = expand_person_period(obs_dur, event, ev_df[["x0", "x1"]].values, bin_sec=60.0, n_bins=60, entry_sec=ev_df["entry_sec"].values)
    assert len(X_pp) == len(b_pp) == len(y_pp)
    assert (b_pp >= 2).all(), "Left truncation at 120s (bin 2) was violated!"
    assert int(y_pp.sum()) == int(event.sum())

    # Evaluate both logistic & lightgbm backends strictly out-of-sample vs Marginal KM
    for backend in ("logistic", "lightgbm"):
        res = evaluate_survival_model(
            ev_df, covariates=["x0", "x1"], bin_sec=60.0, n_bins=60,
            eval_horizons_sec=(300.0, 600.0, 1200.0), backend=backend, seed=19,
        )
        assert res["status"] == "ok"
        assert res["brier_skill_vs_km"] > 0.05, f"{backend} did not beat KM on IPCW Brier: {res}"
        assert res["c_index_model"] > 0.62, f"{backend} C-index too low: {res['c_index_model']}"
        assert res["loglik_per_event_model"] > res["loglik_per_event_km"]

        # Conditional clearance probabilities must be monotonic in horizon & bounded in [0, 1]
        H = res["model"].predict_hazards(ev_df.iloc[:10])
        cs = conditional_survival_summary(H, bin_sec=60.0, elapsed_sec=180.0, horizons_sec=(300.0, 600.0, 1200.0))
        assert (cs["p_clear_300s"] <= cs["p_clear_600s"] + 1e-9).all()
        assert (cs["p_clear_600s"] <= cs["p_clear_1200s"] + 1e-9).all()
        assert (cs["expected_remaining_sec"] > 0.0).all()

    # Verify prepare_station_hold_events excludes 1970 corrupt rows, >2h (41h) rows, and terminals!
    class _FakeStatic:
        def all_trip_terminals(self):
            return {("F", "N", "TERM1N")}

    raw_dwells = pd.DataFrame([
        {"trip_key": "T1", "route_id": "F", "direction": "N", "stop_id": "MID1N", "stopped_from_ts": 8_000_000.0, "dwell_sec": 300.0},
        {"trip_key": "T2", "route_id": "F", "direction": "N", "stop_id": "MID1N", "stopped_from_ts": 1795000000.0, "dwell_sec": 148_000.0},
        {"trip_key": "T3", "route_id": "F", "direction": "N", "stop_id": "TERM1N", "stopped_from_ts": 1795000000.0, "dwell_sec": 400.0},
        {"trip_key": "T4", "route_id": "F", "direction": "N", "stop_id": "MID1N", "stopped_from_ts": 1795000000.0, "dwell_sec": 240.0},
    ])
    cleaned = prepare_station_hold_events(raw_dwells, static=_FakeStatic())
    assert len(cleaned) == 1
    assert cleaned["stop_id"].iloc[0] == "MID1N"


# ----------------------------------------------------------------------------- 4. Mondrian CQR + Online ACI Tests

def test_mondrian_cqr_and_causal_online_aci_handles_storm_shift():
    rng = np.random.default_rng(23)
    n_val, n_te = 600, 1000

    # Validation: calm regime with tight residual scale (~20s) and alert regime with wide scale (~80s)
    def _gen(n: int, t0: float, storm_after: int | None = None):
        k = rng.choice([1, 3, 8, 16], size=n)
        alert = rng.binomial(1, 0.25, size=n).astype(float)
        frac_out = rng.choice([0.0, 0.8], size=n)
        storm = np.zeros(n, dtype=bool)
        if storm_after is not None:
            storm[storm_after:] = True
        snow = np.where(storm, 4.0, 0.0)
        # Raw model severely underestimates spread during alert & snowstorm!
        true_scale = 20.0 + 50.0 * alert + 75.0 * storm * (frac_out > 0.5)
        y = rng.normal(0.0, true_scale)
        p50 = np.zeros(n)
        p10 = np.full(n, -22.0)  # Fixed narrow raw interval -> collapses in alerts & storms!
        p90 = np.full(n, 22.0)
        t = t0 + np.arange(n) * 30.0
        t_d = t + k * 100.0  # Realized strictly later (delayed feedback!)
        df = pd.DataFrame({
            "t": t, "t_d": t_d, "k": k, "delta_sec": y,
            "alert_active": alert, "frac_outdoor_ahead": frac_out,
            "snow_cm": snow, "precip_3h_mm": snow, "temp_c": np.where(storm, -2.0, 15.0),
        })
        pred = pd.DataFrame({"p10": p10, "p50": p50, "p90": p90})
        return df, pred

    val_df, val_pred = _gen(n_val, 1795000000.0, storm_after=None)
    te_df, te_pred = _gen(n_te, 1795100000.0, storm_after=n_te // 2)

    res = simulate_online_aci(val_df, val_pred, te_df, te_pred, alpha=0.20, gamma=0.04, window_size=200, rolling_window=150)
    assert res["status"] == "ok"
    assert res["mondrian_cqr"]["crossing_rate"] == 0.0
    assert res["mondrian_aci"]["crossing_rate"] == 0.0

    # Raw coverage collapses well below 0.80; Mondrian CQR improves alert group; Online ACI adapts to unseen storm shift!
    assert res["raw"]["coverage"] < 0.72
    assert res["mondrian_aci"]["coverage"] > res["raw"]["coverage"] + 0.08
    assert res["mondrian_aci"]["max_coverage_drawdown"] < res["raw"]["max_coverage_drawdown"]
    # Verify ACI actually lowered effective alpha_t during the storm shift
    assert res["mondrian_aci"]["alpha_t_min"] < 0.18


# ----------------------------------------------------------------------------- 5. Bimodal & 64-Particle Transfer Tests

def test_transfer_sim_analytical_speed_accuracy_and_particle_physics():
    # Setup a tight borderline transfer (feeder arrives ~t=1000±60s, walk 60s -> ready ~1060±62s,
    # conn 1 arrives at 1080±40s, conn 2 arrives 420s later at 1500±40s -> classic bimodal catch!)
    feeder_q = (920.0, 1000.0, 1090.0)
    walk_sec = 60.0
    cands = [
        ConnectingTrainForecast("C1", "A", (1030.0, 1080.0, 1130.0), (550.0, 600.0, 660.0), sched_headway_sec=420.0, is_cbtc=False, track_key="A41N:A2"),
        ConnectingTrainForecast("C2", "C", (1450.0, 1500.0, 1550.0), (550.0, 600.0, 660.0), sched_headway_sec=420.0, is_cbtc=False, track_key="A41N:A2"),
        ConnectingTrainForecast("C3", "A", (1870.0, 1920.0, 1970.0), (550.0, 600.0, 660.0), sched_headway_sec=420.0, is_cbtc=False, track_key="A41N:A2"),
    ]

    # 1. Latency check: analytical bimodal MUST run well under 0.5 ms (typically ~0.04 ms)
    t0 = time.perf_counter()
    n_rep = 100
    for _ in range(n_rep):
        ana = analytical_bimodal_transfer(feeder_q, walk_sec, cands, rho_sys=0.25)
    ms_per_call = (time.perf_counter() - t0) * 1000.0 / n_rep
    assert ms_per_call < 0.5, f"Analytical bimodal too slow: {ms_per_call:.3f} ms"

    # 2. Probability and quantile validity
    assert 0.25 < ana["p_catch_first"] < 0.85, f"Expected interior catch prob, got {ana['p_catch_first']}"
    assert math.isclose(sum(ana["catch_probs"]), 1.0, abs_tol=1e-6)
    assert ana["p10"] <= ana["p50"] <= ana["p90"]
    assert ana["bimodal_gap_sec"] > 200.0

    # Deterministic point chaining is overconfident (p_catch_first == 1.0) and blind to the 7-min bimodal tail!
    det = deterministic_transfer(feeder_q, walk_sec, cands)
    assert det["p_catch_first"] == 1.0
    assert ana["p90"] > det["p90"] + 150.0, "Analytical bimodal should capture missed-train p90 tail!"

    # 3. 64-Particle Shared-Track Simulator: verify exact 75s CBTC vs 95s fixed-block physical headway enforcement
    sim = SharedTrackParticleSimulator(n_particles=64, newell_beta=0.10, seed=7)
    for is_cbtc, expected_hw in ((True, CBTC_MIN_HEADWAY_SEC), (False, FIXED_BLOCK_MIN_HEADWAY_SEC)):
        # Two cross-route trains (F and G) scheduled to collide on same physical track at t=1000 and t=1010!
        trains = [
            {"trip_id": "F1", "route_id": "F", "track_key": "F20N:B2", "is_cbtc": is_cbtc,
             "sched_headway_sec": 300.0, "arr_q": (970.0, 1000.0, 1030.0), "n_hops_ahead": 1},
            {"trip_id": "G1", "route_id": "G", "track_key": "F20N:B2", "is_cbtc": is_cbtc,
             "sched_headway_sec": 300.0, "arr_q": (980.0, 1010.0, 1040.0), "n_hops_ahead": 1},
        ]
        out = sim.rollout_corridor(trains)
        gap = out["G1"] - out["F1"]
        assert (gap >= expected_hw - 1e-6).all(), f"Physical headway {expected_hw}s violated: min gap {gap.min()}"

    # 4. Particle transfer simulation agrees closely with analytical bimodal on borderline catch probability
    par = sim.simulate_transfer(feeder_q, walk_sec, cands, seed=7)
    assert abs(par["p_catch_first"] - ana["p_catch_first"]) < 0.15
    assert par["p10"] <= par["p50"] <= par["p90"]


# ----------------------------------------------------------------------------- 6. Distillation & Report Smoke Test

def test_distillation_under_400kb_and_markdown_report():
    df = _make_synthetic_corridor_df(n_trips=120, max_k=8, seed=31)
    tr = df.iloc[: 75 * 8].reset_index(drop=True)
    va = df.iloc[75 * 8 : 95 * 8].reset_index(drop=True)
    te = df.iloc[95 * 8 :].reset_index(drop=True)

    teacher = train_arrival_model(
        tr, val_rows=va, test_rows=te, features=list(STATE_ONLY_FEATURES) + list(PHYSICS_FEATURES),
        backend="xgboost", max_iter=30, max_leaf_nodes=15, min_samples_leaf=10,
        importance=False, seed=31, min_rows=50,
    )
    student, pred_te, meta = distill_teacher_to_student(
        tr, va, te, teacher, max_depth=4, n_estimators=30, min_samples_leaf=10, seed=31,
    )
    assert meta["under_400kb_budget"] is True
    assert meta["gzip_bytes"] < 400_000
    assert len(pred_te) == len(te)
    assert (pred_te["p10"] <= pred_te["p50"] + 1e-6).all()
    assert (pred_te["p50"] <= pred_te["p90"] + 1e-6).all()

    md = render_markdown_report({
        "mode": "quick", "generated_at": "2026-12-05T00:00:00", "total_seconds": 12.3,
        "hardware": {"cpu_count": 30, "mlx_device": "Device(gpu, 0)", "mlx_version": "0.32.5"},
        "windows": [{"name": "quick_2day"}],
        "leaderboard": [{
            "model": "Baseline_XGB", "mae": 45.0, "pinball_mean": 14.0, "winkler": 180.0,
            "coverage_p10_p90": 0.80, "crossing_rate": 0.0, "horizon_monotone_rate": 1.0,
            "fit_seconds": 1.2, "verdict": "BASELINE",
        }],
        "exp6_distillation": meta,
    })
    assert "WhichWay Phase 3B Overnight Auto-Research Report" in md
    assert "Baseline_XGB" in md
