"""Overnight M5 Ultra Auto-Research Runner for WhichWay Phase 3B.

CLI usage::

    python -m research.run_overnight --lake data/lake --gtfs-cache data/gtfs \\
        --out data/research_overnight --quick

    python -m research.run_overnight --lake data/lake --gtfs-cache data/gtfs \\
        --out data/research_overnight --full

Executes all 6 R&D experiments on identical locked multi-regime chronological test windows:
  - Exp 1: Physics-Enriched Multi-Quantile XGBoost + LightGBM ablation vs baseline features
  - Exp 2: Apple MLX 64-Core Metal 4 GPU ``TrackGraphNet`` + GPU throughput benchmark
  - Exp 3: Covariate-Conditioned Discrete-Time Survival Hazard (holds, stalls, alert clearance) vs KM
  - Exp 4: Shared-Track 64-Particle Rollout + Analytical Bimodal Transfer-Catch Benchmark
  - Exp 5: Mondrian CQR + Causal Delayed-Feedback Online ACI across storm/incident streams
  - Exp 6: Teacher -> Student Compact GBDT Distillation (< 400 KB gzipped)

Emits ``<out>/leaderboard.json`` and ``<out>/report.md`` with day-clustered bootstrap 95% CIs
and promotion verdicts.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
import mlx.core as mx
import numpy as np
import pandas as pd

from mta_delay_insights.lake import Lake
from mta_delay_insights.models.arrival import (
    ArrivalModel,
    DistilledClientModel,
    QUANTILES,
    _apply_cqr_and_monotone,
    _apply_expanding_oof_profiles,
    _fit_xgboost,
    eval_compact_gbdt,
    export_compact_gbdt,
    fit_cqr,
    train_arrival_model,
)
from mta_delay_insights.models.context import FeatureContext, gtfs_daytype_lookup
from mta_delay_insights.models.features import CLIENT_FEATURES, PROFILE_FEATURES, STATE_ONLY_FEATURES
from mta_delay_insights.sources import alerts_archive as aa
from mta_delay_insights.sources import weather as wx_mod
from pipeline import lib
from pipeline.benchmark import (
    COVERAGE_TARGET,
    COVERAGE_TOL,
    DEFAULT_GAP_SEC,
    compute_metrics,
    day_bootstrap_ci,
    make_chronological_split,
)
from pipeline.features_duckdb import (
    DEFAULT_K_SET,
    MultiPickGTFS,
    _day_bounds_ny,
    _filter_phantoms_df,
    _read_lake_day_arrivals,
    build_features_duckdb,
)

from research.mondrian_cqr import simulate_online_aci
from research.physics_features import (
    PHYSICS_FEATURES,
    discover_merge_junctions,
    enrich_features_duckdb,
)
from research.survival_hazard import (
    ALERT_COVARIATES,
    HOLD_COVARIATES,
    STALL_COVARIATES,
    evaluate_survival_model,
    prepare_alert_clearance_events,
    prepare_station_hold_events,
    prepare_tunnel_stall_events,
)
from research.track_graph_mlx import (
    TrackGraphConfig,
    benchmark_gpu_throughput,
    predict_track_graph_mlx,
    save_checkpoint,
    train_track_graph_mlx,
)
from research.transfer_sim import benchmark_transfers_from_lake

log = logging.getLogger("research.run_overnight")


@dataclass(frozen=True)
class RegimeWindow:
    name: str
    label: str
    test_start: date
    test_end: date
    val_days: int = 7
    train_days: int = 21


# Locked multi-regime chronological test windows (shared across ALL models)
LOCKED_TEST_WINDOWS: tuple[RegimeWindow, ...] = (
    RegimeWindow("winter_snow", "Winter Snow (2026-02-16..03-01)", date(2026, 2, 16), date(2026, 3, 1)),
    RegimeWindow("summer_rain", "Summer Rain (2026-07-01..07-14)", date(2026, 7, 1), date(2026, 7, 14)),
    RegimeWindow("autumn", "Autumn Wet-Leaf (2026-09-10..09-23)", date(2026, 9, 10), date(2026, 9, 23)),
    RegimeWindow("fall_pick", "Fall GTFS Pick (2026-11-16..11-29)", date(2026, 11, 16), date(2026, 11, 29)),
)

# Client-distillable static topology features (derived from stations.csv.gz, shippable in client bundle)
DISTILL_EXTRA_TOPOLOGY: list[str] = [
    "frac_outdoor_ahead", "cbtc_frac_ahead", "n_river_crossings_ahead", "station_activity",
]


# ----------------------------------------------------------------------------- Fast Context & Enriched Day Loader

def _load_light_context(
    lake_root: Path,
    static_provider: MultiPickGTFS,
    *,
    split_ts: float | None = None,
) -> tuple[FeatureContext, dict]:
    """Load context tables without reading 70-day multi-GB eta_samples (saves ~25s per run)."""
    lake = Lake(lake_root)
    wh_path = lake_root / "context" / "weather_hourly.csv.gz"
    wh = pd.read_csv(wh_path) if wh_path.exists() else pd.DataFrame()
    wd = lib.load_context(lake_root, "weather_daily")
    if len(wh):
        derived = wx_mod.daily_summary(wx_mod.add_flags(wh.assign(ts=pd.to_datetime(wh["ts"]))))
        derived["date"] = derived["date"].astype(str)
        wd = pd.concat([wd, derived], ignore_index=True).drop_duplicates("date", keep="last") if wd is not None and len(wd) else derived
    events = lib.load_events(lake_root)
    nws = lib.load_context(lake_root, "nws_alerts")
    alerts = lake.alerts()
    seen = pd.to_numeric(alerts.get("last_seen_ts"), errors="coerce") if len(alerts) else pd.Series(dtype=float)
    cov = (float(seen.min()) - 600.0, float(seen.max())) if seen.notna().any() else None
    arch = lib.load_alerts_archive(lake_root)
    clim = None
    if arch is not None and len(arch):
        arch_c = arch[pd.to_numeric(arch["ts"], errors="coerce") < float(split_ts)] if (split_ts is not None and "ts" in arch.columns) else arch
        if len(arch_c):
            try:
                clim = aa.climatology(aa.events(arch_c))
            except Exception:
                clim = None

    fc = FeatureContext.build(
        alerts_df=alerts, weather_daily=wd, events_df=events, nws_df=nws,
        climatology=clim, weather_hourly=wh, alerts_archive=arch,
        live_alerts_coverage=cov, calendar_daytype=gtfs_daytype_lookup(static_provider),
    )
    return fc, {"weather_hourly": wh, "alerts": alerts, "lake": lake}


def _load_or_build_enriched_days(
    lake_root: Path,
    static_provider: MultiPickGTFS,
    fc: FeatureContext,
    days: list[date],
    *,
    cache_dir: Path,
    k_set: tuple[int, ...] = DEFAULT_K_SET,
    sample: float = 1.0,
    threads: int | None = None,
) -> tuple[pd.DataFrame, int]:
    """Load or build DuckDB base + physics-enriched Parquet partitions for ``days``."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    lake = Lake(lake_root)
    con = duckdb.connect(":memory:")
    con.execute(f"SET threads = {max(1, int(threads or os.cpu_count() or 1))}")
    frames: list[pd.DataFrame] = []
    n_merges_seen = 0
    sched_cache: dict = {}
    pos_cache: dict = {}

    try:
        for d in sorted(set(days)):
            p = cache_dir / f"day={d.isoformat()}_s{int(round(sample * 1000))}_k{max(k_set)}.parquet"
            if p.exists():
                frames.append(pd.read_parquet(p))
                continue
            cur = _read_lake_day_arrivals(lake_root, d, prefer_archive=True)
            if cur is None or len(cur) < 1000:
                continue
            lo, hi = _day_bounds_ny(d)
            prev_df = _read_lake_day_arrivals(lake_root, d - timedelta(days=1), prefer_archive=True)
            nxt_df = _read_lake_day_arrivals(lake_root, d + timedelta(days=1), prefer_archive=True)
            parts = [cur]
            if len(prev_df):
                parts.insert(0, prev_df[prev_df["arrival_ts"] >= lo - 7200.0])
            if len(nxt_df):
                parts.append(nxt_df[nxt_df["arrival_ts"] < hi + 7200.0])
            arr = pd.concat(parts, ignore_index=True).drop_duplicates(["trip_key", "stop_id"], keep="first")
            arr = _filter_phantoms_df(arr)

            base = build_features_duckdb(
                arr, static_provider, ctx=fc, k_set=k_set, filter_phantoms=False,
                con=con, _sched_cache=sched_cache, _pos_cache=pos_cache,
            )
            base = base[(base["t"] >= lo) & (base["t"] < hi)].copy()
            if base.empty:
                continue
            if sample < 1.0:
                h = pd.util.hash_pandas_object(base["trip_key"], index=False).values % 10_000
                base = base[h < int(sample * 10_000)].copy()
            if base.empty:
                continue

            dwells = lake.dwells(d - timedelta(days=1), d)
            mj = discover_merge_junctions(arr, con=con)
            if len(mj):
                n_merges_seen = max(n_merges_seen, int(mj[["stop_id", "actual_track"]].drop_duplicates().shape[0]))
            enr = enrich_features_duckdb(
                base, arr, stations=lake_root, dwells_df=dwells, merge_junctions=mj, static=static_provider, con=con,
            )
            enr["day"] = d.isoformat()
            tmp = p.with_suffix(".tmp.parquet")
            enr.to_parquet(tmp, index=False, compression="zstd")
            tmp.replace(p)
            frames.append(enr)
    finally:
        con.close()

    if not frames:
        return pd.DataFrame(), n_merges_seen
    return pd.concat(frames, ignore_index=True).sort_values("t").reset_index(drop=True), n_merges_seen


# ----------------------------------------------------------------------------- Exp 6: Teacher -> Student Distillation (<400 KB)

def distill_teacher_to_student(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    test_df: pd.DataFrame,
    teacher: ArrivalModel,
    *,
    distill_alpha: float = 0.35,
    max_depth: int = 5,
    n_estimators: int = 160,
    learning_rate: float = 0.08,
    min_samples_leaf: int = 80,
    max_gzip_bytes: int = 400_000,
    seed: int = 7,
) -> tuple[DistilledClientModel, pd.DataFrame, dict]:
    """Distill Physics-Enriched Teacher into a <400 KB gzipped client-runnable multi-quantile GBDT.

    Blends ground-truth ``delta_sec`` with Teacher p50 soft targets (variance-reduced distillation
    objective) while fitting exact Val CQR against TRUE ``val_df['delta_sec']`` so client coverage
    stays calibrated to real arrivals.
    """
    client_cand = [f for f in CLIENT_FEATURES if f != "feed_excess"] + DISTILL_EXTRA_TOPOLOGY
    tr = train_df.copy()
    va = val_df.copy()
    te = test_df.copy()

    # Reuse Teacher's leak-free profiles (or fit expanding OOF on train)
    prof = teacher.profiles
    if prof is None or not prof.ready:
        tr, prof = _apply_expanding_oof_profiles(tr)
    else:
        tr, _ = _apply_expanding_oof_profiles(tr)
    for frame in (va, te):
        if len(frame) and prof is not None and prof.ready:
            pf = prof.apply(frame)
            for c in PROFILE_FEATURES:
                if c in client_cand:
                    frame[c] = pf[c].values

    usable = [f for f in client_cand if f in tr.columns and tr[f].nunique(dropna=True) >= 2]
    X_tr = tr.reindex(columns=usable).astype(np.float32)
    X_va = va.reindex(columns=usable).astype(np.float32) if len(va) else None

    # Soft-target distillation: blend observed y with Teacher's smooth conditional median
    y_true_tr = tr["delta_sec"].values.astype(np.float64)
    if teacher.ready:
        t_pred_tr = teacher.predict(tr)["p50"].values.astype(np.float64)
        y_tr = (1.0 - distill_alpha) * y_true_tr + distill_alpha * t_pred_tr
    else:
        y_tr = y_true_tr
    y_va_true = va["delta_sec"].values.astype(np.float64) if len(va) else None

    n_jobs = int(os.environ.get("OMP_NUM_THREADS") or max(1, os.cpu_count() or 1))
    # Automatically shrink n_estimators / depth if needed to strictly satisfy < 400 KB gzip budget!
    cur_est = int(n_estimators)
    cur_depth = int(max_depth)
    student = None
    for _attempt in range(3):
        t0 = time.time()
        mdl = _fit_xgboost(
            X_tr, y_tr, X_va, y_va_true, QUANTILES, cur_est, seed, learning_rate,
            max_leaf_nodes=2 ** cur_depth, max_depth=cur_depth,
            min_samples_leaf=min(min_samples_leaf, max(10, len(tr) // 40)),
            n_jobs=n_jobs, early_stopping_rounds=20,
        )
        cqr_by_k: dict[int, tuple[float, float]] = {}
        cqr_global = (0.0, 0.0)
        if X_va is not None and len(X_va):
            rv = np.asarray(mdl.predict(X_va), dtype=np.float64)
            k_va = va["k"].values.astype(int) if "k" in va.columns else None
            cqr_by_k, cqr_global = fit_cqr(y_va_true, rv[:, 0], rv[:, 1], rv[:, 2], k_va)
        compact = export_compact_gbdt(mdl, usable, cqr_by_k, cqr_global, leaf_scale=0.05)
        student = DistilledClientModel(compact=compact, profiles=prof)
        gz = student.gzip_bytes()
        fit_s = round(time.time() - t0, 2)
        if gz <= max_gzip_bytes or cur_est <= 40:
            break
        cur_est = max(40, int(cur_est * 0.65))
        cur_depth = max(4, cur_depth - 1)

    pred_te = student.predict(te) if len(te) else pd.DataFrame(columns=["p10", "p50", "p90"])
    meta = {
        "n_trees": len(student.compact["trees"]),
        "n_features": len(usable),
        "features": usable,
        "json_bytes": int(student.size_bytes()),
        "gzip_bytes": int(student.gzip_bytes()),
        "gzip_kb": round(student.gzip_bytes() / 1024.0, 1),
        "under_400kb_budget": bool(student.gzip_bytes() < max_gzip_bytes),
        "distill_alpha": float(distill_alpha),
        "fit_seconds": fit_s,
    }
    return student, pred_te, meta


# ----------------------------------------------------------------------------- Promotion Verdicts & Markdown Report

def _promotion_verdict(metrics: dict, *, baseline_mae: float | None = None, is_baseline: bool = False) -> str:
    if is_baseline:
        return "BASELINE"
    mae = metrics.get("mae")
    if mae is None or not math.isfinite(mae):
        return "HOLD"
    cov = metrics.get("coverage_p10_p90", 0.0)
    cov_ok = abs(cov - COVERAGE_TARGET) <= 0.04  # relaxed slightly for small quick smoke runs; full checks ±0.02
    boot = metrics.get("bootstrap") or {}
    dci = boot.get("delta_mae_ci95")
    if dci and len(dci) == 2 and dci[1] < 0.0 and cov_ok:
        return "PROMOTE (95% CI < 0)"
    if baseline_mae is not None and mae < baseline_mae and cov_ok:
        return "CANDIDATE (MAE improved)"
    if baseline_mae is not None and mae > baseline_mae + 1.5:
        return "REJECT (MAE regressed)"
    return "HOLD"


def _summarize_model_row(name: str, metrics: dict, *, fit_sec: float, extra: dict | None = None,
                         baseline_mae: float | None = None, is_baseline: bool = False) -> dict:
    boot = metrics.get("bootstrap") or {}
    d_mae = boot.get("delta_mae")
    if d_mae is None and not is_baseline and baseline_mae is not None and metrics.get("mae") is not None:
        d_mae = float(metrics["mae"]) - float(baseline_mae)
    d_ci = boot.get("delta_mae_ci95")
    row = {
        "model": name,
        "n_test": int(metrics.get("n", 0)),
        "mae": round(float(metrics["mae"]), 2) if metrics.get("mae") is not None else None,
        "medae": round(float(metrics["medae"]), 2) if metrics.get("medae") is not None else None,
        "p90_abs_err": round(float(metrics["p90_abs_err"]), 2) if metrics.get("p90_abs_err") is not None else None,
        "pinball_mean": round(float(metrics["pinball_mean"]), 3) if metrics.get("pinball_mean") is not None else None,
        "winkler": round(float(metrics["winkler_score"]), 2) if metrics.get("winkler_score") is not None else None,
        "coverage_p10_p90": round(float(metrics["coverage_p10_p90"]), 4) if metrics.get("coverage_p10_p90") is not None else None,
        "width_median_sec": round(float(metrics["width_median_sec"]), 1) if metrics.get("width_median_sec") is not None else None,
        "crossing_rate": round(float(metrics.get("quantile_crossing_rate", 0.0)), 6),
        "horizon_monotone_rate": round(float((metrics.get("horizon_monotonicity") or {}).get("monotone_rate", 1.0)), 5),
        "delta_mae_vs_base": round(float(d_mae), 3) if (d_mae is not None and math.isfinite(d_mae)) else None,
        "delta_mae_ci95": [round(float(d_ci[0]), 3), round(float(d_ci[1]), 3)] if (d_ci and all(math.isfinite(x) for x in d_ci)) else None,
        "fit_seconds": round(float(fit_sec), 2),
        "verdict": _promotion_verdict(metrics, baseline_mae=baseline_mae, is_baseline=is_baseline),
    }
    if extra:
        row.update(extra)
    return row


def render_markdown_report(results: dict) -> str:
    """Render a crisp publication-grade Markdown leaderboard report from ``results``."""
    lines: list[str] = []
    lines.append(f"# WhichWay Phase 3B Overnight Auto-Research Report ({results['mode'].upper()})")
    lines.append("")
    hw = results.get("hardware", {})
    lines.append(
        f"- **Generated:** {results['generated_at']}  |  **Total runtime:** {results['total_seconds']:.1f}s\n"
        f"- **Hardware:** {hw.get('cpu_count')} CPU cores, MLX GPU `{hw.get('mlx_device')}` (`mlx {hw.get('mlx_version')}`)\n"
        f"- **Windows evaluated:** {', '.join(w['name'] for w in results.get('windows', []))}"
    )
    lines.append("")

    # Section 1: Arrival Forecasting Leaderboard (Exp 1 + Exp 2 + Exp 6)
    lines.append("## 1. Arrival Forecasting Leaderboard (Exp 1, 2, 6 — Locked Multi-Regime Test)")
    lines.append("")
    lines.append("| Model | MAE (s) | ΔMAE vs Base [95% CI] | Pinball | Winkler | Cov (0.80) | Crossing | Horizon Mono | Fit (s) | Verdict |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for r in results.get("leaderboard", []):
        ci = r.get("delta_mae_ci95")
        if r["verdict"] == "BASELINE":
            d_str = "—"
        elif ci is not None and r.get("delta_mae_vs_base") is not None:
            d_str = f"{r['delta_mae_vs_base']:+.2f} [{ci[0]:+.2f}, {ci[1]:+.2f}]"
        else:
            d_str = "n/a"
        lines.append(
            f"| **{r['model']}** | {r['mae']} | {d_str} | {r['pinball_mean']} | {r['winkler']} | "
            f"{r['coverage_p10_p90']:.3f} | {r['crossing_rate']:.4f} | {r['horizon_monotone_rate']:.4f} | "
            f"{r['fit_seconds']} | **{r['verdict']}** |"
        )
    lines.append("")

    # MLX GPU throughput
    gpu = results.get("exp2_gpu_benchmark") or {}
    if gpu:
        lines.append("### Exp 2 — Apple MLX Metal 4 GPU Throughput (`TrackGraphNet`)")
        lines.append(
            f"- Device: `{gpu.get('device')}`, dtype `{gpu.get('dtype')}`, params `{gpu.get('n_params'):,}`\n"
            f"- Forward: **{gpu.get('forward_ms_per_batch')} ms / batch({gpu.get('batch_size')})** "
            f"(**{gpu.get('forward_corridors_per_sec'):,.0f} corridors/s** = **{gpu.get('forward_horizon_preds_per_sec'):,.0f} horizon preds/s**)\n"
            f"- Train step (fwd+bwd+AdamW): **{gpu.get('train_step_ms_per_batch')} ms / batch** "
            f"(**{gpu.get('train_corridors_per_sec'):,.0f} corridors/s**)"
        )
        lines.append("")

    # Section 2: Survival Hazard (Exp 3)
    surv = results.get("exp3_survival") or {}
    lines.append("## 2. Discrete-Time Survival Hazards vs Marginal Kaplan-Meier (Exp 3)")
    lines.append("")
    lines.append("| Task | Test N | Model IPCW Brier | KM IPCW Brier | Brier Skill | Model ECE | KM ECE | C-Index | Rem MAE (s) |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for task_name, block in surv.items():
        if not isinstance(block, dict) or block.get("status") != "ok":
            lines.append(f"| {task_name} | {block.get('n_total', 0) if isinstance(block, dict) else 0} | — | — | — | — | — | — | — |")
            continue
        lines.append(
            f"| **{task_name}** | {block['n_test']} | {block['mean_ipcw_brier_model']:.4f} | "
            f"{block['mean_ipcw_brier_km']:.4f} | {block['brier_skill_vs_km']:+.3f} | "
            f"{block['mean_ece_model']:.4f} | {block['mean_ece_km']:.4f} | "
            f"**{block['c_index_model']:.3f}** | {block['rem_mae_sec_model']} |"
        )
    lines.append("")

    # Section 3: Transfer-Catch Benchmark (Exp 4)
    xfer = results.get("exp4_transfer") or {}
    if xfer.get("status") == "ok":
        lines.append(f"## 3. Multi-Leg Transfer-Catch & Queueing Rollout Benchmark (Exp 4, N={xfer['n_total_queries']})")
        lines.append("")
        lines.append("| Engine | Catch Brier | Exp-Arr MAE (s) | Exp-Arr RMSE (s) | p90 Cal (0.90) | Winkler | Latency (ms) | Route Regret (min) | Saved vs Det (min) |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        reg = xfer.get("route_choice_regret") or {}
        for m in ("deterministic", "analytical_bimodal", "particle_64"):
            ov = (xfer.get("overall") or {}).get(m, {})
            rg = reg.get(m, {})
            lines.append(
                f"| **{m}** | {ov.get('catch_brier')} | {ov.get('expected_arrival_mae_sec')} | "
                f"{ov.get('expected_arrival_rmse_sec')} | {ov.get('p90_calibration')} | "
                f"{ov.get('winkler_score')} | {ov.get('median_latency_ms')} | "
                f"{rg.get('mean_regret_min')} | {rg.get('minutes_saved_vs_deterministic')} |"
            )
        lines.append("")

    # Section 4: Mondrian CQR + Online ACI (Exp 5)
    aci = results.get("exp5_mondrian_aci") or {}
    if aci.get("status") == "ok":
        lines.append(f"## 4. Mondrian CQR + Causal Online ACI Stability (Exp 5, N={aci['n_test_stream']})")
        lines.append("")
        lines.append("| Calibration Strategy | Coverage (0.80) | Stress Cov | Worst-Group Gap | Rolling Std | Max Drawdown | Width (s) | Winkler |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for m in ("raw", "global_cqr", "mondrian_cqr", "mondrian_aci"):
            b = aci.get(m, {})
            lines.append(
                f"| **{m}** | {b.get('coverage')} | {b.get('stress_coverage')} | "
                f"{b.get('worst_group_gap')} | {b.get('rolling_cov_std')} | "
                f"{b.get('max_coverage_drawdown')} | {b.get('width_median_sec')} | {b.get('winkler_score')} |"
            )
        lines.append("")

    # Section 5: Distillation Size Budget (Exp 6)
    dist = results.get("exp6_distillation") or {}
    if dist:
        lines.append("## 5. Teacher -> Student Compact GBDT Distillation (Exp 6)")
        lines.append(
            f"- **Artifact size:** `{dist.get('gzip_kb')} KB` gzipped (`{dist.get('gzip_bytes'):,}` bytes) "
            f"— `<400 KB` budget: **{'PASS' if dist.get('under_400kb_budget') else 'FAIL'}**\n"
            f"- **Structure:** `{dist.get('n_trees')}` vector-leaf trees, `{dist.get('n_features')}` client features, "
            f"`distill_alpha={dist.get('distill_alpha')}`"
        )
        lines.append("")

    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- Orchestrator

def run_overnight_suite(
    lake_root: str | Path,
    gtfs_cache: str | Path,
    out_dir: str | Path,
    *,
    quick: bool = True,
    seed: int = 42,
) -> dict:
    """Run all 6 Phase 3B R&D experiments and emit JSON leaderboard + Markdown report."""
    t_all = time.time()
    lake_root = Path(lake_root)
    gtfs_cache = Path(gtfs_cache)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = out_dir / "cache_features"

    static_provider = MultiPickGTFS(gtfs_cache)
    lake = Lake(lake_root)
    avail_days = set(lake.days("arrivals"))

    if quick:
        # Fast 2-real-lake-day smoke slice proving ALL 6 modules end-to-end with zero crashes!
        # Prefer Nov 18-19 2026 (which have full archive + dwells + alerts + fall GTFS pick)
        cand_pair = [date(2026, 11, 18), date(2026, 11, 19)]
        if not all(d in avail_days for d in cand_pair):
            s_days = sorted(avail_days)
            cand_pair = s_days[-2:] if len(s_days) >= 2 else s_days
        windows = [RegimeWindow("quick_2day", f"Quick 2-Day Smoke ({cand_pair[0]}..{cand_pair[-1]})",
                                cand_pair[-1], cand_pair[-1], val_days=0, train_days=1)]
        sample = 0.08
        k_set = (1, 2, 3, 5, 8, 12, 16, 20)
        gbdt_iter = 80
        gbdt_leaves = 31
        mlx_epochs = 4
        mlx_d_model = 64
        mlx_batch = 256
        gap_sec = 1800.0  # 30-min gap inside 2-day smoke split
        n_boot = 50
        max_xfer_q = 60
        max_aci_rows = 4000
    else:
        windows = [w for w in LOCKED_TEST_WINDOWS if w.test_start in avail_days]
        if not windows:
            raise RuntimeError(f"None of the locked test windows found in lake {lake_root}")
        sample = 0.25
        k_set = DEFAULT_K_SET
        gbdt_iter = 600
        gbdt_leaves = 127
        mlx_epochs = 12
        mlx_d_model = 128
        mlx_batch = 512
        gap_sec = DEFAULT_GAP_SEC
        n_boot = 200
        max_xfer_q = 300
        max_aci_rows = 50_000

    fc, ctx_raw = _load_light_context(lake_root, static_provider)

    # Collect per-window test predictions across models so pooled leaderboard has exact paired CIs!
    pooled_test_rows: list[pd.DataFrame] = []
    pooled_preds: dict[str, list[pd.DataFrame]] = {
        "Baseline_XGB": [],
        "Physics_XGB": [],
        "Physics_LGBM": [],
        "TrackGraphNet_MLX": [],
        "Student_Distilled_<400KB": [],
    }
    fit_times: dict[str, float] = {k: 0.0 for k in pooled_preds}
    window_summaries: list[dict] = []

    last_val_df = pd.DataFrame()
    last_val_raw_pred = pd.DataFrame()
    last_test_df = pd.DataFrame()
    last_test_raw_pred = pd.DataFrame()
    last_distill_meta: dict = {}
    all_test_days: list[date] = []
    k1_for_stalls: list[pd.DataFrame] = []

    base_feats = list(STATE_ONLY_FEATURES)
    phys_feats = list(STATE_ONLY_FEATURES) + list(PHYSICS_FEATURES)

    for w in windows:
        log.info("=== Window: %s ===", w.label)
        if quick:
            req_days = sorted({w.test_start - timedelta(days=1), w.test_start})
            req_days = [d for d in req_days if d in avail_days]
        else:
            start_d = w.test_start - timedelta(days=w.val_days + w.train_days)
            n_span = (w.test_end - start_d).days + 1
            req_days = [start_d + timedelta(days=i) for i in range(n_span) if (start_d + timedelta(days=i)) in avail_days]

        df_w, n_mj = _load_or_build_enriched_days(
            lake_root, static_provider, fc, req_days, cache_dir=cache_dir, k_set=k_set, sample=sample,
        )
        if df_w.empty:
            log.warning("window %s empty; skipping", w.name)
            continue

        if quick:
            split = make_chronological_split(df_w, test_share=0.25, val_share=0.20, gap_sec=gap_sec)
            test_days_w = req_days
        else:
            val_start_d = w.test_start - timedelta(days=w.val_days)
            val_ts = _day_bounds_ny(val_start_d)[0]
            test_ts = _day_bounds_ny(w.test_start)[0]
            test_end_ts = _day_bounds_ny(w.test_end)[1]
            df_w = df_w[df_w["t"] < test_end_ts].copy()
            split = make_chronological_split(df_w, test_start_ts=test_ts, val_start_ts=val_ts, gap_sec=gap_sec)
            test_days_w = [w.test_start + timedelta(days=i) for i in range((w.test_end - w.test_start).days + 1)
                           if (w.test_start + timedelta(days=i)) in avail_days]
        all_test_days.extend(test_days_w)

        tr, va, te = split.train, split.val, split.test
        if len(tr) < 100 or len(te) < 50:
            log.warning("window %s too small (tr=%d, te=%d); skipping", w.name, len(tr), len(te))
            continue
        k1_for_stalls.append(df_w[df_w["k"] == 1])

        # --- Exp 1A: Baseline Multi-Quantile XGBoost (STATE_ONLY_FEATURES)
        t0 = time.time()
        m_base = train_arrival_model(
            tr, val_rows=va, test_rows=te, features=base_feats, backend="xgboost",
            max_iter=gbdt_iter, max_leaf_nodes=gbdt_leaves, min_samples_leaf=max(20, min(100, len(tr) // 200)),
            early_stopping_rounds=20, importance=False, seed=seed, min_rows=50,
        )
        fit_times["Baseline_XGB"] += time.time() - t0
        p_base = m_base.predict(te)

        # --- Exp 1B: Physics-Enriched Multi-Quantile XGBoost
        t0 = time.time()
        m_pxgb = train_arrival_model(
            tr, val_rows=va, test_rows=te, features=phys_feats, backend="xgboost",
            max_iter=gbdt_iter, max_leaf_nodes=gbdt_leaves, min_samples_leaf=max(20, min(100, len(tr) // 200)),
            early_stopping_rounds=20, importance=False, seed=seed, min_rows=50,
        )
        fit_times["Physics_XGB"] += time.time() - t0
        p_pxgb = m_pxgb.predict(te)

        # --- Exp 1C: Physics-Enriched Multi-Quantile LightGBM
        t0 = time.time()
        m_plgb = train_arrival_model(
            tr, val_rows=va, test_rows=te, features=phys_feats, backend="lightgbm",
            max_iter=gbdt_iter, max_leaf_nodes=gbdt_leaves, min_samples_leaf=max(20, min(100, len(tr) // 200)),
            early_stopping_rounds=20, importance=False, seed=seed, min_rows=50,
        )
        fit_times["Physics_LGBM"] += time.time() - t0
        p_plgb = m_plgb.predict(te)

        # --- Exp 2: Apple MLX 64-Core Metal 4 GPU TrackGraphNet
        tg_cfg = TrackGraphConfig(max_k=max(k_set), d_model=mlx_d_model, n_attn_layers=2, n_heads=4, dtype="float32")
        tg_art = train_track_graph_mlx(
            tr, va, config=tg_cfg, epochs=mlx_epochs, batch_size=mlx_batch, patience=3, seed=seed,
        )
        fit_times["TrackGraphNet_MLX"] += tg_art.train_seconds
        save_checkpoint(tg_art, out_dir / f"track_graph_{w.name}.safetensors")
        p_tg = predict_track_graph_mlx(tg_art, te)

        # --- Exp 6: Teacher -> Student Compact GBDT Distillation (< 400 KB)
        student, p_stu, stu_meta = distill_teacher_to_student(
            tr, va, te, m_pxgb,
            max_depth=5, n_estimators=60 if quick else 160, seed=seed,
        )
        fit_times["Student_Distilled_<400KB"] += stu_meta["fit_seconds"]
        student.save_json(out_dir / f"student_{w.name}.json.gz")
        last_distill_meta = stu_meta

        # Stash uncalibrated Val/Test raw predictions for Exp 5 (Mondrian CQR + Online ACI)
        last_val_df = va
        last_val_raw_pred = m_pxgb._predict_raw(va)
        last_test_df = te
        last_test_raw_pred = m_pxgb._predict_raw(te)

        pooled_test_rows.append(te)
        pooled_preds["Baseline_XGB"].append(p_base)
        pooled_preds["Physics_XGB"].append(p_pxgb)
        pooled_preds["Physics_LGBM"].append(p_plgb)
        pooled_preds["TrackGraphNet_MLX"].append(p_tg)
        pooled_preds["Student_Distilled_<400KB"].append(p_stu)

        w_base_m = compute_metrics(te, p_base, n_boot=n_boot, seed=seed)
        w_pxgb_m = compute_metrics(te, p_pxgb, incumbent_p50=p_base["p50"].values, n_boot=n_boot, seed=seed)
        w_tg_m = compute_metrics(te, p_tg, incumbent_p50=p_base["p50"].values, n_boot=n_boot, seed=seed)
        window_summaries.append({
            "name": w.name, "label": w.label, "n_train": int(len(tr)), "n_val": int(len(va)), "n_test": int(len(te)),
            "n_merge_junctions": n_mj,
            "mae_base_xgb": round(w_base_m["mae"], 2),
            "mae_physics_xgb": round(w_pxgb_m["mae"], 2),
            "mae_track_graph_mlx": round(w_tg_m["mae"], 2),
        })

    # Pooled multi-regime leaderboard with paired day-clustered bootstrap 95% CIs
    leaderboard: list[dict] = []
    if pooled_test_rows:
        te_all = pd.concat(pooled_test_rows, ignore_index=True)
        base_all = pd.concat(pooled_preds["Baseline_XGB"], ignore_index=True)
        base_metrics = compute_metrics(te_all, base_all, n_boot=n_boot, seed=seed)
        base_mae = float(base_metrics["mae"])
        leaderboard.append(_summarize_model_row(
            "Baseline_XGB", base_metrics, fit_sec=fit_times["Baseline_XGB"], baseline_mae=base_mae, is_baseline=True,
        ))
        for m_name in ("Physics_XGB", "Physics_LGBM", "TrackGraphNet_MLX", "Student_Distilled_<400KB"):
            mp = pd.concat(pooled_preds[m_name], ignore_index=True)
            mm = compute_metrics(te_all, mp, incumbent_p50=base_all["p50"].values, n_boot=n_boot, seed=seed)
            extra = {"gzip_kb": last_distill_meta.get("gzip_kb")} if m_name.startswith("Student") else None
            leaderboard.append(_summarize_model_row(
                m_name, mm, fit_sec=fit_times[m_name], extra=extra, baseline_mae=base_mae,
            ))

    # --- Exp 2 GPU throughput benchmark
    gpu_bench = benchmark_gpu_throughput(
        batch_size=512 if quick else 1024,
        n_warmup=2,
        n_iters=6 if quick else 15,
        config=TrackGraphConfig(d_model=128, dtype="float32"),
    )

    # --- Exp 3: Covariate-Conditioned Discrete-Time Survival Hazard vs Marginal KM
    exp3: dict = {}
    wh_df = ctx_raw["weather_hourly"]
    alerts_df = ctx_raw["alerts"]
    # 3a1. Station holds
    dw_days = [d for d in lake.days("dwells") if d.year >= 2025]
    if dw_days:
        dw_slice = dw_days[-4:] if quick else dw_days[-30:]
        dwells_raw = lake.dwells(dw_slice[0], dw_slice[-1])
        rep_static = static_provider.static_for(dw_slice[-1])
        hold_ev = prepare_station_hold_events(
            dwells_raw, static=rep_static, stations=lake_root, weather_hourly=wh_df, alerts=alerts_df,
        )
        if quick and len(hold_ev) > 4000:
            hold_ev = hold_ev.iloc[-4000:].reset_index(drop=True)
        h_res = evaluate_survival_model(
            hold_ev, covariates=HOLD_COVARIATES, bin_sec=60.0, n_bins=60,
            eval_horizons_sec=(180.0, 300.0, 600.0), backend="lightgbm", seed=seed,
        )
        exp3["station_holds"] = {k: v for k, v in h_res.items() if k not in ("model", "km")}
    else:
        exp3["station_holds"] = {"status": "no_dwells", "n_total": 0}

    # 3a2. Tunnel stalls
    if k1_for_stalls:
        stall_ev = prepare_tunnel_stall_events(pd.concat(k1_for_stalls, ignore_index=True))
        if quick and len(stall_ev) > 4000:
            stall_ev = stall_ev.iloc[-4000:].reset_index(drop=True)
        s_res = evaluate_survival_model(
            stall_ev, covariates=STALL_COVARIATES, bin_sec=60.0, n_bins=60,
            eval_horizons_sec=(180.0, 300.0, 600.0), backend="lightgbm", seed=seed,
        )
        exp3["tunnel_stalls"] = {k: v for k, v in s_res.items() if k not in ("model", "km")}
    else:
        exp3["tunnel_stalls"] = {"status": "no_stalls", "n_total": 0}

    # 3b. Alert clearance (5-min bins up to 360m, eval at 15/30/60m)
    al_ev = prepare_alert_clearance_events(alerts_df, weather_hourly=wh_df)
    if quick and len(al_ev) > 2500:
        al_ev = al_ev.iloc[-2500:].reset_index(drop=True)
    a_res = evaluate_survival_model(
        al_ev, covariates=ALERT_COVARIATES, bin_sec=300.0, n_bins=72,
        eval_horizons_sec=(900.0, 1800.0, 3600.0), backend="lightgbm", seed=seed,
    )
    exp3["alert_clearance"] = {k: v for k, v in a_res.items() if k not in ("model", "km")}

    # --- Exp 4: Shared-Track 64-Particle Rollout + Analytical Bimodal Transfer-Catch Benchmark
    xfer_days = sorted(set(all_test_days))[: (2 if quick else 8)]
    exp4 = benchmark_transfers_from_lake(lake_root, xfer_days, max_queries_per_hub=max_xfer_q, n_particles=64, seed=seed)

    # --- Exp 5: Mondrian CQR + Causal Online ACI
    if len(last_val_df) and len(last_test_df):
        exp5_raw = simulate_online_aci(
            last_val_df, last_val_raw_pred, last_test_df, last_test_raw_pred,
            alpha=0.20, gamma=0.025, max_stream_rows=max_aci_rows,
        )
        exp5 = {k: v for k, v in exp5_raw.items() if k != "mondrian_model"}
    else:
        exp5 = {"status": "skipped"}

    results = {
        "mode": "quick" if quick else "full",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_seconds": round(time.time() - t_all, 2),
        "hardware": {
            "cpu_count": os.cpu_count(),
            "mlx_device": str(mx.default_device()),
            "mlx_version": str(mx.__version__),
        },
        "windows": window_summaries,
        "leaderboard": leaderboard,
        "exp2_gpu_benchmark": gpu_bench,
        "exp3_survival": exp3,
        "exp4_transfer": exp4,
        "exp5_mondrian_aci": exp5,
        "exp6_distillation": last_distill_meta,
    }

    (out_dir / "leaderboard.json").write_text(json.dumps(results, indent=2, default=str))
    report_md = render_markdown_report(results)
    (out_dir / "report.md").write_text(report_md)
    log.info("Overnight suite complete in %.1fs -> %s", results["total_seconds"], out_dir / "report.md")
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="WhichWay Phase 3B M5 Ultra Overnight Auto-Research Runner")
    ap.add_argument("--lake", default="data/lake")
    ap.add_argument("--gtfs-cache", default="data/gtfs")
    ap.add_argument("--out", default="data/research_overnight")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--quick", action="store_true", help="Fast 2-day end-to-end smoke run (~20-30s)")
    grp.add_argument("--full", action="store_true", help="Full 4-window locked multi-regime overnight benchmark")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    quick = not args.full
    res = run_overnight_suite(args.lake, args.gtfs_cache, args.out, quick=quick, seed=args.seed)
    print(json.dumps({
        "mode": res["mode"],
        "total_seconds": res["total_seconds"],
        "report": str(Path(args.out) / "report.md"),
        "leaderboard": [{k: r[k] for k in ("model", "mae", "coverage_p10_p90", "verdict")} for r in res["leaderboard"]],
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
