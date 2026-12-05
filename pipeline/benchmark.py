"""Leak-free 3-track benchmark harness for WhichWay arrival prediction models.

Enforces strict chronological splits ``Train -> Val/Cal -> Locked Test`` with >=4h gap buffers
and multi-regime rolling windows across three coupled evaluation tracks:

* **Track 1 (Dense ``k=1..25`` Archive Benchmark):** Point accuracy (MAE, MedAE, p90 |err|, bias,
  Beat-the-Schedule %, Beat-the-Feed %), probabilistic accuracy (overall & per-horizon ``k``
  p10-p90 coverage with ``0.80 ± 0.02`` gate, Pinball Loss, Winkler Score, width monotonicity),
  quantile/horizon monotonicity checks, and day-clustered block bootstrap 95% CIs.
* **Track 2 (Collector Train-Serve Parity Gate):** Scores the candidate model on identical
  collector arrivals through BOTH batch feature construction and the live :class:`LearnedContext`
  serving path, failing the gate if ``|MAE_live - MAE_batch| >= 0.5 s`` and reporting exact
  per-feature diffs.
* **Track 3 (Live Snapshot Replay Comparison):** Compares **Raw MTA Feed**, **`client_model`**,
  **Server ML (`ArrivalModel`)**, and **Distilled Client ML (`DistilledClientModel`)** side by
  side on identical ``(trip_key, stop_id, made_ts)`` evaluation rows.

Outputs structured JSON (``benchmark.json``) and Markdown tables (``benchmark.md``).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from mta_delay_insights.models.arrival import (
    ArrivalModel,
    DistilledClientModel,
    train_arrival_model,
)
from mta_delay_insights.models.context import BANDS, FeatureContext, gtfs_daytype_lookup
from mta_delay_insights.models.features import batch_live_features, build_training_rows
from mta_delay_insights.realtime import client_model as cm
from mta_delay_insights.realtime.learned import LearnedContext
from mta_delay_insights.realtime.status import LiveTrain
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS, direction_from_stop_id
from mta_delay_insights.storage.db import Store

from .features_duckdb import load_feature_partitions
from . import train_model as tm

log = logging.getLogger("benchmark")

DEFAULT_GAP_SEC = 4.0 * 3600.0
LEGACY_K_SET = frozenset({1, 2, 3, 5, 8, 12, 16, 20})
COVERAGE_TARGET = 0.80
COVERAGE_TOL = 0.02
PARITY_TOL_SEC = 0.5


# ----------------------------------------------------------------------------- Splits & Windows

@dataclass
class SplitData:
    train: pd.DataFrame
    val: pd.DataFrame
    test: pd.DataFrame
    val_start_ts: float
    test_start_ts: float
    gap_sec: float


def make_chronological_split(rows: pd.DataFrame, *, test_start_ts: float | None = None,
                             val_start_ts: float | None = None, test_share: float = 0.2,
                             val_share: float = 0.15, gap_sec: float = DEFAULT_GAP_SEC) -> SplitData:
    """Strict leak-free 3-way split ``(train, val, test)`` with >= ``gap_sec`` buffer and zero shared trips."""
    df = rows.sort_values("t").reset_index(drop=True)
    if df.empty:
        return SplitData(df, df, df, 0.0, 0.0, gap_sec)
    if test_start_ts is None:
        cut_idx = max(1, min(len(df) - 1, int(len(df) * (1.0 - test_share))))
        test_start_ts = float(df["t"].iloc[cut_idx])
    test = df[df["t"] >= test_start_ts].copy()
    pre_test = df[df["t"] < test_start_ts - gap_sec].copy()
    if val_start_ts is None:
        if len(pre_test) >= 2:
            v_idx = max(1, min(len(pre_test) - 1, int(len(pre_test) * (1.0 - val_share))))
            val_start_ts = float(pre_test["t"].iloc[v_idx])
        else:
            val_start_ts = float(test_start_ts - gap_sec)
    val = pre_test[pre_test["t"] >= val_start_ts].copy()
    train = pre_test[pre_test["t"] < val_start_ts - gap_sec].copy()

    # Enforce zero trip_key leakage across boundaries (e.g. long trips near gap edge)
    if "trip_key" in df.columns:
        test_trips = set(test["trip_key"].unique())
        val = val[~val["trip_key"].isin(test_trips)].copy()
        val_or_test = test_trips | set(val["trip_key"].unique())
        train = train[~train["trip_key"].isin(val_or_test)].copy()

    # Hard leak assertions
    if len(train) and len(val):
        assert float(train["t"].max()) < float(val["t"].min()) - gap_sec + 1e-6, "train/val gap violated"
    if len(val) and len(test):
        assert float(val["t"].max()) < float(test["t"].min()) - gap_sec + 1e-6, "val/test gap violated"
    if len(train) and len(test):
        assert float(train["t"].max()) < float(test["t"].min()) - gap_sec + 1e-6, "train/test gap violated"
    return SplitData(train.reset_index(drop=True), val.reset_index(drop=True), test.reset_index(drop=True),
                     float(val_start_ts), float(test_start_ts), float(gap_sec))


def rolling_windows(days: list[date], n_windows: int = 4, test_days: int = 14, val_days: int = 7,
                    min_train_days: int = 14) -> list[dict]:
    """Generate evenly spaced chronological rolling evaluation windows across ``days``."""
    uniq = sorted(set(days))
    total = len(uniq)
    need = min_train_days + val_days + test_days
    if total < need:
        return []
    # Anchor windows from earliest feasible test_start to latest feasible test_start
    first_test_idx = min_train_days + val_days
    last_test_idx = total - test_days
    if n_windows <= 1 or first_test_idx >= last_test_idx:
        idxs = [last_test_idx]
    else:
        idxs = sorted(set(int(round(x)) for x in np.linspace(first_test_idx, last_test_idx, n_windows)))
    out = []
    for i, ti in enumerate(idxs):
        test_start = uniq[ti]
        test_end = uniq[min(total - 1, ti + test_days - 1)]
        val_start = uniq[max(0, ti - val_days)]
        out.append({
            "window_id": i + 1,
            "train_start": uniq[0].isoformat(),
            "val_start": val_start.isoformat(),
            "test_start": test_start.isoformat(),
            "test_end": test_end.isoformat(),
            "val_start_ts": tm._day_bounds(val_start)[0],
            "test_start_ts": tm._day_bounds(test_start)[0],
            "test_end_ts": tm._day_bounds(test_end)[1],
        })
    return out


# ----------------------------------------------------------------------------- Metric Suite

def pinball_loss(y: np.ndarray, yhat: np.ndarray, q: float) -> float:
    y = np.asarray(y, dtype=float)
    yhat = np.asarray(yhat, dtype=float)
    m = np.isfinite(y) & np.isfinite(yhat)
    if not m.any():
        return float("nan")
    diff = y[m] - yhat[m]
    return float(np.mean(np.maximum(q * diff, (q - 1.0) * diff)))


def winkler_score(y: np.ndarray, lo: np.ndarray, hi: np.ndarray, alpha: float = 0.2) -> float:
    y = np.asarray(y, dtype=float)
    lo = np.asarray(lo, dtype=float)
    hi = np.asarray(hi, dtype=float)
    m = np.isfinite(y) & np.isfinite(lo) & np.isfinite(hi)
    if not m.any():
        return float("nan")
    yv, lov, hiv = y[m], lo[m], hi[m]
    width = hiv - lov
    pen_lo = (2.0 / alpha) * np.maximum(lov - yv, 0.0)
    pen_hi = (2.0 / alpha) * np.maximum(yv - hiv, 0.0)
    return float(np.mean(width + pen_lo + pen_hi))


def day_bootstrap_ci(y: np.ndarray, pred: np.ndarray, ts: np.ndarray, *,
                     incumbent: np.ndarray | None = None, n_boot: int = 200,
                     seed: int = 42) -> dict:
    """Day-clustered block bootstrap 95% CI on MAE (and paired ΔMAE = cand - incumbent when provided)."""
    y = np.asarray(y, dtype=float)
    pred = np.asarray(pred, dtype=float)
    ts = np.asarray(ts, dtype=float)
    fin = np.isfinite(y) & np.isfinite(pred) & np.isfinite(ts)
    if incumbent is not None:
        inc = np.asarray(incumbent, dtype=float)
        fin &= np.isfinite(inc)
    else:
        inc = None
    if not fin.any():
        return {"n_days": 0, "mae_ci95": [float("nan"), float("nan")]}
    err = np.abs(y[fin] - pred[fin])
    days = pd.to_datetime(ts[fin], unit="s", utc=True).tz_convert(NY_TZ).strftime("%Y-%m-%d").values
    uniq_days, inv = np.unique(days, return_inverse=True)
    n_days = len(uniq_days)
    # Pre-aggregate per-day sum & count for ultra-fast O(n_boot * n_days) resampling!
    day_cnt = np.bincount(inv, minlength=n_days).astype(float)
    day_err = np.bincount(inv, weights=err, minlength=n_days)
    day_inc = np.bincount(inv, weights=np.abs(y[fin] - inc[fin]), minlength=n_days) if inc is not None else None

    if n_days < 2:
        mae = float(err.sum() / len(err))
        out = {"n_days": int(n_days), "mae_ci95": [mae, mae]}
        if day_inc is not None:
            dm = mae - float(day_inc.sum() / day_cnt.sum())
            out["delta_mae_ci95"] = [dm, dm]
        return out

    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n_days, size=(n_boot, n_days))
    tot_n = day_cnt[idx].sum(axis=1)
    boot_mae = day_err[idx].sum(axis=1) / np.maximum(tot_n, 1.0)
    out = {
        "n_days": int(n_days),
        "mae_ci95": [float(np.quantile(boot_mae, 0.025)), float(np.quantile(boot_mae, 0.975))],
    }
    if day_inc is not None:
        boot_inc = day_inc[idx].sum(axis=1) / np.maximum(tot_n, 1.0)
        boot_delta = boot_mae - boot_inc
        out["delta_mae"] = float((day_err.sum() - day_inc.sum()) / day_cnt.sum())
        out["delta_mae_ci95"] = [float(np.quantile(boot_delta, 0.025)), float(np.quantile(boot_delta, 0.975))]
    return out


def check_horizon_monotonicity(rows: pd.DataFrame, p50: np.ndarray) -> dict:
    """Check that predicted arrival times ``sched_d + lateness_u + p50`` are non-decreasing along ``k``."""
    need = {"trip_key", "u", "k", "sched_d", "lateness_u"}
    if rows.empty or not (need <= set(rows.columns)):
        return {"n_pairs": 0, "monotone_rate": float("nan"), "violations": 0}
    tmp = pd.DataFrame({
        "trip_key": rows["trip_key"].values,
        "u": rows["u"].values,
        "k": rows["k"].values.astype(int),
        "eta": rows["sched_d"].values.astype(float) + rows["lateness_u"].values.astype(float) + np.asarray(p50, dtype=float),
    }).sort_values(["trip_key", "u", "k"])
    same = (tmp["trip_key"].values[1:] == tmp["trip_key"].values[:-1]) & (tmp["u"].values[1:] == tmp["u"].values[:-1])
    if not same.any():
        return {"n_pairs": 0, "monotone_rate": 1.0, "violations": 0}
    diff = tmp["eta"].values[1:][same] - tmp["eta"].values[:-1][same]
    viol = int(np.sum(diff < 0.0))
    n_pairs = int(same.sum())
    return {"n_pairs": n_pairs, "monotone_rate": float(1.0 - viol / n_pairs), "violations": viol}


def compute_metrics(rows: pd.DataFrame, pred: pd.DataFrame, *,
                    incumbent_p50: np.ndarray | None = None,
                    coverage_target: float = COVERAGE_TARGET,
                    coverage_tol: float = COVERAGE_TOL,
                    min_k_gate_n: int = 200,
                    n_boot: int = 200, seed: int = 42) -> dict:
    """Compute standardized point, probabilistic, monotonicity, and day-bootstrap CI metrics."""
    if rows.empty or pred.empty:
        return {"n": 0}
    y = rows["delta_sec"].values.astype(float)
    p50 = pred["p50"].values.astype(float)
    has_band = {"p10", "p90"} <= set(pred.columns)
    err = p50 - y
    abs_err = np.abs(err)
    sched_abs = np.abs(y)

    out: dict = {
        "n": int(len(rows)),
        "mae": float(np.nanmean(abs_err)),
        "medae": float(np.nanmedian(abs_err)),
        "p90_abs_err": float(np.nanquantile(abs_err, 0.90)),
        "bias_mean": float(np.nanmean(err)),
        "bias_median": float(np.nanmedian(err)),
        "mae_schedule": float(np.nanmean(sched_abs)),
        "beat_schedule_pct": float(100.0 * np.mean(abs_err < sched_abs)),
    }
    if "seg_recent_excess" in rows.columns:
        out["mae_persistence"] = float(np.nanmean(np.abs(y - rows["seg_recent_excess"].fillna(0.0).values)))

    if "feed_excess" in rows.columns:
        fe = rows["feed_excess"].values.astype(float)
        has_f = np.isfinite(fe) & np.isfinite(y) & np.isfinite(p50)
        if has_f.sum() >= 20:
            f_abs = np.abs(y[has_f] - fe[has_f])
            m_abs = abs_err[has_f]
            out["n_with_feed"] = int(has_f.sum())
            out["mae_feed"] = float(np.mean(f_abs))
            out["mae_model_on_feed"] = float(np.mean(m_abs))
            out["beat_feed_pct"] = float(100.0 * np.mean(m_abs < f_abs))
            out["improvement_vs_feed_pct"] = float(100.0 * (1.0 - out["mae_model_on_feed"] / out["mae_feed"])) if out["mae_feed"] > 0 else None

    if has_band:
        p10 = pred["p10"].values.astype(float)
        p90 = pred["p90"].values.astype(float)
        cov = float(np.mean((y >= p10) & (y <= p90)))
        width = p90 - p10
        crossing = float(np.mean((p10 > p50) | (p50 > p90)))
        pl10 = pinball_loss(y, p10, 0.1)
        pl50 = pinball_loss(y, p50, 0.5)
        pl90 = pinball_loss(y, p90, 0.9)
        out.update({
            "coverage_p10_p90": cov,
            "coverage_overall_pass": bool(abs(cov - coverage_target) <= coverage_tol),
            "width_median_sec": float(np.nanmedian(width)),
            "pinball_p10": pl10, "pinball_p50": pl50, "pinball_p90": pl90,
            "pinball_mean": float((pl10 + pl50 + pl90) / 3.0),
            "winkler_score": winkler_score(y, p10, p90, alpha=0.2),
            "quantile_crossing_rate": crossing,
            "non_crossing_pass": bool(crossing == 0.0),
        })
        if len(width) >= 200:
            qs = np.quantile(width, [0.25, 0.5, 0.75])
            bucket = np.digitize(width, qs)
            wb = [{"bucket": int(b), "n": int((bucket == b).sum()),
                   "width_median": float(np.median(width[bucket == b])),
                   "mae": float(np.mean(abs_err[bucket == b]))}
                  for b in range(4) if (bucket == b).sum() > 0]
            out["calibration_by_width"] = wb
            maes = [x["mae"] for x in wb]
            out["width_monotonic"] = bool(all(a <= b + 1e-6 for a, b in zip(maes, maes[1:])))

    out["horizon_monotonicity"] = check_horizon_monotonicity(rows, p50)

    if "t" in rows.columns:
        inc = incumbent_p50 if incumbent_p50 is not None else np.zeros(len(y))
        out["bootstrap"] = day_bootstrap_ci(y, p50, rows["t"].values, incumbent=inc, n_boot=n_boot, seed=seed)

    # Per-horizon k breakdown + coverage gate (0.80 ± 0.02 per k)
    if "k" in rows.columns:
        by_k = []
        failed_ks = []
        checked_ks = 0
        for k, idx in rows.groupby("k", sort=True).indices.items():
            idx = np.asarray(idx)
            yk, p50k = y[idx], p50[idx]
            row_k = {
                "k": int(k), "n": int(len(idx)),
                "unseen_in_legacy": int(k) not in LEGACY_K_SET,
                "mae": float(np.mean(np.abs(yk - p50k))),
                "medae": float(np.median(np.abs(yk - p50k))),
                "bias": float(np.mean(p50k - yk)),
                "mae_schedule": float(np.mean(np.abs(yk))),
            }
            if has_band:
                p10k, p90k = pred["p10"].values[idx], pred["p90"].values[idx]
                ck = float(np.mean((yk >= p10k) & (yk <= p90k)))
                row_k["coverage"] = ck
                row_k["width_median"] = float(np.median(p90k - p10k))
                row_k["winkler"] = winkler_score(yk, p10k, p90k)
                if len(idx) >= min_k_gate_n:
                    checked_ks += 1
                    ok_k = abs(ck - coverage_target) <= coverage_tol
                    row_k["coverage_gate_pass"] = bool(ok_k)
                    if not ok_k:
                        failed_ks.append(int(k))
            by_k.append(row_k)
        out["by_k"] = by_k
        if has_band:
            out["coverage_gate_k_checked"] = checked_ks
            out["coverage_gate_k_failed"] = failed_ks
            out["coverage_gate_pass"] = bool(out.get("coverage_overall_pass", False) and len(failed_ks) == 0)

        # Explicitly summarize previously unseen legacy horizons (9, 13, 14, 15, 18, 19, 21..25)
        unseen_mask = ~rows["k"].isin(LEGACY_K_SET).values
        if unseen_mask.any():
            out["mae_unseen_legacy_k"] = float(np.mean(abs_err[unseen_mask]))
            out["bias_unseen_legacy_k"] = float(np.median(err[unseen_mask]))
        if (~unseen_mask).any():
            out["mae_seen_legacy_k"] = float(np.mean(abs_err[~unseen_mask]))

    # Slice breakdowns (route, band, weather, alert)
    def _slice(col: str, labels=None, min_n: int = 50):
        if col not in rows.columns:
            return []
        res = []
        for val, idx in rows.groupby(col, sort=True).indices.items():
            if len(idx) < min_n:
                continue
            idx = np.asarray(idx)
            lab = labels[int(val)] if (labels is not None and 0 <= int(val) < len(labels)) else str(val)
            d = {"slice": lab, "n": int(len(idx)), "mae": float(np.mean(abs_err[idx])),
                 "mae_schedule": float(np.mean(sched_abs[idx])), "bias": float(np.mean(err[idx]))}
            if has_band:
                d["coverage"] = float(np.mean((y[idx] >= pred["p10"].values[idx]) & (y[idx] <= pred["p90"].values[idx])))
            res.append(d)
        return res

    out["by_route"] = sorted(_slice("route_id"), key=lambda x: -x["n"])
    out["by_band"] = _slice("band", BANDS)
    if "precip_3h_mm" in rows.columns and rows["precip_3h_mm"].notna().any():
        wet = rows["precip_3h_mm"].fillna(0.0).values > 0.2
        out["by_weather"] = [
            {"slice": lab, "n": int(m.sum()), "mae": float(np.mean(abs_err[m])), "mae_schedule": float(np.mean(sched_abs[m]))}
            for lab, m in (("dry", ~wet), ("wet_last_3h", wet)) if m.sum() >= 30
        ]
    if "alert_active" in rows.columns and rows["alert_active"].notna().any():
        known = rows["alert_active"].notna().values
        act = known & (rows["alert_active"].values == 1.0)
        none = known & (rows["alert_active"].values == 0.0)
        out["by_alert"] = [
            {"slice": lab, "n": int(m.sum()), "mae": float(np.mean(abs_err[m])), "mae_schedule": float(np.mean(sched_abs[m]))}
            for lab, m in (("none", none), ("active", act)) if m.sum() >= 30
        ]
    return out


# ----------------------------------------------------------------------------- Track 1: Dense Archive

def run_track1_archive(rows: pd.DataFrame, *, test_start_ts: float | None = None,
                       val_start_ts: float | None = None, gap_sec: float = DEFAULT_GAP_SEC,
                       backend: str = "auto", max_iter: int = 800, max_leaf_nodes: int = 127,
                       learning_rate: float = 0.1, min_samples_leaf: int = 100,
                       include_feed: bool = False, train_cap: int | None = None,
                       model: ArrivalModel | None = None, incumbent_model: ArrivalModel | None = None,
                       n_boot: int = 200, min_k_gate_n: int = 200, seed: int = 7) -> tuple[dict, ArrivalModel]:
    """Track 1: Strict 3-way chronological benchmark on dense ``k=1..25`` rows."""
    split = make_chronological_split(rows, test_start_ts=test_start_ts, val_start_ts=val_start_ts, gap_sec=gap_sec)
    if model is None:
        model = train_arrival_model(
            split.train, val_rows=split.val, test_rows=split.test, gap_sec=0.0,
            max_iter=max_iter, seed=seed, backend=backend, include_feed=include_feed,
            learning_rate=learning_rate, max_leaf_nodes=max_leaf_nodes,
            min_samples_leaf=min_samples_leaf, train_cap=train_cap, importance=False,
        )
    pred_test = model.predict(split.test)
    pred_val = model.predict(split.val) if len(split.val) else pd.DataFrame(columns=["p10", "p50", "p90"])
    inc_p50 = incumbent_model.predict(split.test)["p50"].values if (incumbent_model is not None and incumbent_model.ready) else None

    metrics_test = compute_metrics(split.test, pred_test, incumbent_p50=inc_p50,
                                   min_k_gate_n=min_k_gate_n, n_boot=n_boot, seed=seed)
    metrics_val = compute_metrics(split.val, pred_val, min_k_gate_n=min_k_gate_n, n_boot=50, seed=seed) if len(split.val) else {"n": 0}
    report = {
        "track": "track1_archive",
        "backend": model.backend,
        "split": {
            "n_train": int(len(split.train)), "n_val": int(len(split.val)), "n_test": int(len(split.test)),
            "gap_sec": float(split.gap_sec),
            "val_start_ts": split.val_start_ts, "test_start_ts": split.test_start_ts,
        },
        "test": metrics_test,
        "val": {"n": metrics_val.get("n", 0), "mae": metrics_val.get("mae"), "coverage_p10_p90": metrics_val.get("coverage_p10_p90")},
    }
    return report, model


# ----------------------------------------------------------------------------- Track 2: Train-Serve Parity Gate

def run_track2_parity(
    arrivals: pd.DataFrame,
    static: StaticGTFS,
    model: ArrivalModel,
    *,
    alerts_df: pd.DataFrame | None = None,
    weather_daily: pd.DataFrame | None = None,
    weather_hourly: pd.DataFrame | None = None,
    events_df: pd.DataFrame | None = None,
    nws_df: pd.DataFrame | None = None,
    climatology: dict | None = None,
    k_set: tuple[int, ...] = (1, 2, 3, 5),
    max_origins: int = 80,
    parity_tol_sec: float = PARITY_TOL_SEC,
    seed: int = 7,
) -> dict:
    """Track 2: Collector Train-Serve Parity Gate.

    Builds batch rows via :func:`build_training_rows` AND live serving rows via :class:`LearnedContext`
    for identical ``(trip_key, u, d)`` observations, checking exact feature parity and asserting
    ``|MAE_live - MAE_batch| < parity_tol_sec`` (default 0.5 s).
    """
    if arrivals is None or arrivals.empty or not model.ready:
        return {"track": "track2_parity", "n_paired": 0, "parity_gate_pass": False, "error": "no data or unready model"}

    cal_dt = gtfs_daytype_lookup(static)
    fc = FeatureContext.build(alerts_df, weather_daily, events_df, nws_df, climatology, weather_hourly,
                              calendar_daytype=cal_dt)
    batch = build_training_rows(arrivals, static, k_set=k_set, ctx=fc)
    if batch.empty:
        return {"track": "track2_parity", "n_paired": 0, "parity_gate_pass": False, "error": "empty batch rows"}

    # Store all arrivals in an in-memory SQLite Store so LearnedContext reads through the exact live DB path
    store = Store(":memory:")
    store.insert_arrivals(arrivals)

    # Index observed stops per trip_key to construct faithful LiveTrain objects at time t = t_u
    a_clean = arrivals[pd.to_numeric(arrivals["confidence"], errors="coerce").fillna(0.0) >= 0.6].drop_duplicates(["trip_key", "stop_id"]).sort_values(["trip_key", "arrival_ts"])
    by_trip = {tk: g for tk, g in a_clean.groupby("trip_key", sort=False)}

    # Sample (trip_key, u, t) origins after a 2h warmup so store's 2h lookback window matches batch
    t_min = float(batch["t"].min()) + 2.0 * 3600.0
    elig = batch[batch["t"] >= t_min]
    if elig.empty:
        elig = batch
    origins = elig[["trip_key", "route_id", "direction", "u", "t"]].drop_duplicates(["trip_key", "u"])
    if len(origins) > max_origins:
        origins = origins.sample(max_origins, random_state=seed).sort_values("t")

    batch_idx_map = batch.set_index(["trip_key", "u", "d"])
    live_rows: list[dict] = []
    batch_matched: list[pd.Series] = []

    for orig in origins.itertuples(index=False):
        tk, rt, dr, u_stop, t_u = orig.trip_key, str(orig.route_id), str(orig.direction), str(orig.u), float(orig.t)
        tg = by_trip.get(tk)
        if tg is None or tg.empty:
            continue
        stops_all = list(zip(tg["stop_id"].astype(str).values, tg["arrival_ts"].values.astype(float)))
        u_pos = next((i for i, (s, _) in enumerate(stops_all) if s == u_stop), None)
        if u_pos is None or u_pos >= len(stops_all) - 1:
            continue
        upcoming = stops_all[u_pos + 1:]
        sd_str, _, trip_id = tk.partition("|")
        from mta_delay_insights.analysis.schedule_match import service_date_of
        sd = service_date_of(t_u, sd_str if sd_str else None)
        tc_val = 0.0
        if "sched_track" in tg.columns and "actual_track" in tg.columns:
            row_u = tg.iloc[u_pos]
            if pd.notna(row_u["sched_track"]) and pd.notna(row_u["actual_track"]):
                tc_val = float(str(row_u["sched_track"]) != str(row_u["actual_track"]))

        train = LiveTrain(
            trip_id=trip_id or tk, route_id=rt, direction=dr or direction_from_stop_id(u_stop),
            start_date=sd_str or None, feed="replay", stops=upcoming,
            next_stop_id=upcoming[0][0], next_eta_ts=upcoming[0][1],
            service_date=sd, started=True, track_changed=tc_val,
        )
        lctx = LearnedContext(model, store, static, now=t_u, alerts_df=alerts_df, weather_daily=weather_daily,
                              events_df=events_df, nws_df=nws_df, climatology=climatology,
                              weather_hourly=weather_hourly)
        # Ensure live alerts cover t_u even if synthetic alerts had no last_seen_ts
        lctx._fctx = fc
        k_targets = [upcoming[k - 1][0] for k in k_set if k <= len(upcoming)]
        for d_stop in k_targets:
            if (tk, u_stop, d_stop) not in batch_idx_map.index:
                continue
            lrow = lctx.state_for(train, d_stop)
            if lrow is None:
                continue
            b_hit = batch_idx_map.loc[(tk, u_stop, d_stop)]
            if isinstance(b_hit, pd.DataFrame):
                b_hit = b_hit.iloc[0]
            live_rows.append(lrow)
            batch_matched.append(b_hit)

    store.close()
    if not live_rows:
        return {"track": "track2_parity", "n_paired": 0, "parity_gate_pass": False, "error": "no paired rows"}

    live_df = batch_live_features(live_rows, fc)
    batch_df = pd.DataFrame(batch_matched).reset_index(drop=True)
    # Restore key columns lost in set_index
    batch_df["trip_key"] = [r.name[0] for r in batch_matched]
    batch_df["u"] = [r.name[1] for r in batch_matched]
    batch_df["d"] = [r.name[2] for r in batch_matched]

    live_p_df = model.with_profiles(live_df)
    batch_p_df = model.with_profiles(batch_df)

    pred_live = model.predict(live_p_df)
    pred_batch = model.predict(batch_p_df)
    y = batch_df["delta_sec"].values.astype(float)

    mae_live = float(np.mean(np.abs(y - pred_live["p50"].values)))
    mae_batch = float(np.mean(np.abs(y - pred_batch["p50"].values)))
    mae_diff = abs(mae_live - mae_batch)
    pred_diff = np.abs(pred_live["p50"].values - pred_batch["p50"].values)

    feat_diffs: dict[str, dict] = {}
    for c in model.features:
        if c not in live_p_df.columns or c not in batch_p_df.columns:
            feat_diffs[c] = {"missing": True}
            continue
        a = pd.to_numeric(live_p_df[c], errors="coerce").values.astype(float)
        b = pd.to_numeric(batch_p_df[c], errors="coerce").values.astype(float)
        na_mis = int(np.sum(np.isnan(a) != np.isnan(b)))
        fin = np.isfinite(a) & np.isfinite(b)
        max_d = float(np.max(np.abs(a[fin] - b[fin]))) if fin.any() else 0.0
        mean_d = float(np.mean(np.abs(a[fin] - b[fin]))) if fin.any() else 0.0
        if na_mis > 0 or max_d > 1e-4:
            feat_diffs[c] = {"na_mismatch": na_mis, "max_abs_diff": round(max_d, 6), "mean_abs_diff": round(mean_d, 6)}

    return {
        "track": "track2_parity",
        "n_paired": int(len(live_df)),
        "mae_batch": mae_batch,
        "mae_live": mae_live,
        "mae_diff_sec": mae_diff,
        "max_pred_diff_sec": float(np.max(pred_diff)),
        "mean_pred_diff_sec": float(np.mean(pred_diff)),
        "parity_tol_sec": float(parity_tol_sec),
        "parity_gate_pass": bool(mae_diff < parity_tol_sec),
        "feature_diffs": feat_diffs,
    }


# ----------------------------------------------------------------------------- Track 3: Snapshot Replay Comparison

def _client_model_predict_rows(rows: pd.DataFrame, client_mdl: dict) -> pd.DataFrame:
    """Apply ``client_model`` calibration + lateness-carry blend to benchmark rows (same math as predict_train)."""
    n = len(rows)
    p10 = np.full(n, np.nan)
    p50 = np.full(n, np.nan)
    p90 = np.full(n, np.nan)
    if n == 0:
        return pd.DataFrame({"p10": p10, "p50": p50, "p90": p90})

    routes = rows["route_id"].astype(str).values
    ks = rows["k"].values.astype(int)
    lat_u = rows["lateness_u"].values.astype(float)
    sched_d = rows["sched_d"].values.astype(float)
    ts = rows["t"].values.astype(float)
    fe = rows["feed_excess"].values.astype(float) if "feed_excess" in rows.columns else np.full(n, np.nan)

    for i in range(n):
        base = sched_d[i] + lat_u[i]
        band = cm.band_at(ts[i])
        carry = cm.carry_at(client_mdl, routes[i], int(ks[i]), band)
        has_feed = np.isfinite(fe[i])
        if has_feed:
            feed_eta = base + fe[i]
            h = max(0.0, feed_eta - ts[i])
            cal = cm.calibration_at(client_mdl, routes[i], h)
            eta_f = feed_eta + float(cal["bias"])
            var_f = max(((float(cal["p90"]) - float(cal["p10"])) / 2.56) ** 2, 1.0)
            lo_f = feed_eta + float(cal["p10"])
            hi_f = feed_eta + float(cal["p90"])
        else:
            eta_f = lo_f = hi_f = np.nan
            var_f = np.nan

        if carry is not None:
            eta_s = sched_d[i] + float(carry["intercept"]) + float(carry["slope"]) * lat_u[i]
            var_s = max(float(carry["resid_std"]) ** 2, 1.0)
            if has_feed:
                w = var_f / (var_f + var_s)
                eta = w * eta_s + (1.0 - w) * eta_f
                sd = math.sqrt(1.0 / (1.0 / var_f + 1.0 / var_s))
                lo, hi = eta - 1.28 * sd, eta + 1.28 * sd
            else:
                eta = eta_s
                sd = math.sqrt(var_s)
                lo, hi = eta - 1.28 * sd, eta + 1.28 * sd
            p50[i] = eta - base
            p10[i] = lo - base
            p90[i] = hi - base
        elif has_feed:
            p50[i] = eta_f - base
            p10[i] = lo_f - base
            p90[i] = hi_f - base
        else:
            p50[i] = 0.0
            p10[i] = -60.0
            p90[i] = 60.0
    return pd.DataFrame({"p10": p10, "p50": p50, "p90": p90}, index=rows.index)


def run_track3_replay(
    rows: pd.DataFrame,
    *,
    server_model: ArrivalModel,
    distilled_model: DistilledClientModel | None = None,
    client_model_dict: dict | None = None,
    n_boot: int = 200,
    seed: int = 7,
) -> dict:
    """Track 3: Head-to-head replay on identical feed-sampled rows comparing:
    Raw Feed vs ``client_model`` vs Server ML (``ArrivalModel``) vs Distilled Client ML."""
    if rows is None or rows.empty:
        return {"track": "track3_replay", "n": 0}
    sub = rows[rows["feed_excess"].notna()].copy() if "feed_excess" in rows.columns else rows.copy()
    if sub.empty:
        sub = rows.copy()
    sub = sub.reset_index(drop=True)
    raw_feed = sub["feed_excess"].values.astype(float) if "feed_excess" in sub.columns and sub["feed_excess"].notna().any() else np.zeros(len(sub))

    models_out: dict[str, dict] = {}
    # 1) Raw Feed
    raw_df = pd.DataFrame({"p10": raw_feed - 60.0, "p50": raw_feed, "p90": raw_feed + 60.0}, index=sub.index)
    models_out["raw_feed"] = compute_metrics(sub, raw_df, incumbent_p50=np.zeros(len(sub)), n_boot=n_boot, seed=seed)

    # 2) client_model (real calibration + lateness carry)
    if client_model_dict:
        cm_pred = _client_model_predict_rows(sub, client_model_dict)
        models_out["client_model"] = compute_metrics(sub, cm_pred, incumbent_p50=raw_feed, n_boot=n_boot, seed=seed)

    # 3) Server ML (ArrivalModel; applies fusion_model if attached and feed present)
    if server_model is not None and server_model.ready:
        srv_pred = server_model.predict(sub)
        fusion = getattr(server_model, "fusion_model", None)
        if fusion is not None and getattr(fusion, "ready", False) and "feed_excess" in sub.columns and sub["feed_excess"].notna().all():
            fdf = fusion.build_features(sub, srv_pred)
            srv_pred = fusion.predict(fdf)
        models_out["server_ml"] = compute_metrics(sub, srv_pred, incumbent_p50=raw_feed, n_boot=n_boot, seed=seed)

    # 4) Distilled Client ML (compact quantized flat-array GBDT)
    if distilled_model is not None and distilled_model.ready:
        dist_pred = distilled_model.predict(sub)
        models_out["distilled_client_ml"] = compute_metrics(sub, dist_pred, incumbent_p50=raw_feed, n_boot=n_boot, seed=seed)
        models_out["distilled_client_ml"]["gzip_bytes"] = distilled_model.gzip_bytes()

    return {"track": "track3_replay", "n": int(len(sub)), "models": models_out}


# ----------------------------------------------------------------------------- Markdown & JSON Reporting

def format_markdown_report(report: dict) -> str:
    """Render structured benchmark JSON into a concise Markdown report."""
    lines = ["# WhichWay Arrival Model — Leak-Free Benchmark Report", ""]
    t1 = report.get("track1_archive")
    if t1 and t1.get("test", {}).get("n"):
        te = t1["test"]
        sp = t1["split"]
        ci = (te.get("bootstrap") or {}).get("mae_ci95", [float("nan"), float("nan")])
        lines += [
            "## Track 1: Dense Archive Benchmark (`k = 1..25`)",
            f"- Backend: `{t1.get('backend')}` | Split: train={sp['n_train']:,}, val={sp['n_val']:,}, test={sp['n_test']:,} (gap={sp['gap_sec']/3600:.1f}h)",
            "",
            "| Metric | Value |",
            "|---|---:|",
            f"| MAE (95% day-bootstrap CI) | **{te['mae']:.2f} s** ([{ci[0]:.2f}, {ci[1]:.2f}]) |",
            f"| MedAE / p90 \\|err\\| | {te['medae']:.2f} s / {te['p90_abs_err']:.1f} s |",
            f"| Bias (mean / median) | {te['bias_mean']:+.2f} s / {te['bias_median']:+.2f} s |",
            f"| Schedule MAE / Beat-Schedule % | {te['mae_schedule']:.2f} s / {te['beat_schedule_pct']:.1f}% |",
            f"| p10-p90 Coverage (gate 0.80 ± 0.02) | **{te.get('coverage_p10_p90', float('nan')):.3f}** (pass={te.get('coverage_gate_pass')}) |",
            f"| Pinball Loss (mean) / Winkler Score | {te.get('pinball_mean', float('nan')):.2f} / {te.get('winkler_score', float('nan')):.1f} |",
            f"| Quantile Crossing / Horizon Monotonicity | {te.get('quantile_crossing_rate', 0.0):.4f} / {te.get('horizon_monotonicity', {}).get('monotone_rate', float('nan')):.4f} |",
            "",
        ]
        if te.get("by_k"):
            lines += ["### Per-Horizon Breakdown", "", "| k | Legacy | n | MAE (s) | Sched (s) | Bias (s) | Cov | Width (s) | Gate |", "|---:|---|---:|---:|---:|---:|---:|---:|---|"]
            for b in te["by_k"]:
                leg = "unseen" if b.get("unseen_in_legacy") else "seen"
                gate = "PASS" if b.get("coverage_gate_pass", True) else "FAIL"
                lines.append(f"| {b['k']} | {leg} | {b['n']:,} | {b['mae']:.2f} | {b['mae_schedule']:.2f} | {b['bias']:+.1f} | {b.get('coverage', float('nan')):.3f} | {b.get('width_median', float('nan')):.0f} | {gate} |")
            lines.append("")

    t2 = report.get("track2_parity")
    if t2:
        lines += [
            "## Track 2: Collector Train-Serve Parity Gate",
            f"- Paired rows: **{t2.get('n_paired', 0):,}** | Batch MAE: `{t2.get('mae_batch', float('nan')):.3f} s` | Live MAE: `{t2.get('mae_live', float('nan')):.3f} s` | |ΔMAE|: **`{t2.get('mae_diff_sec', float('nan')):.4f} s`** (gate `< {t2.get('parity_tol_sec', 0.5)} s` -> **{'PASS' if t2.get('parity_gate_pass') else 'FAIL'}**)",
            f"- Feature diffs (>1e-4 or NaN mismatch): `{len(t2.get('feature_diffs') or {})}`",
            "",
        ]

    t3 = report.get("track3_replay")
    if t3 and t3.get("models"):
        lines += [
            f"## Track 3: Snapshot Replay Comparison (`n = {t3['n']:,}`)",
            "",
            "| Model | MAE (s) | MedAE (s) | Bias (s) | Beat-Feed % | Coverage | Pinball | Winkler |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for name, m in t3["models"].items():
            lines.append(
                f"| {name} | {m.get('mae', float('nan')):.2f} | {m.get('medae', float('nan')):.2f} | {m.get('bias_mean', float('nan')):+.2f} | "
                f"{m.get('beat_feed_pct', float('nan')):.1f}% | {m.get('coverage_p10_p90', float('nan')):.3f} | "
                f"{m.get('pinball_mean', float('nan')):.2f} | {m.get('winkler_score', float('nan')):.1f} |"
            )
        lines.append("")
    return "\n".join(lines)


def save_benchmark_report(report: dict, out_dir: str | Path) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    jp = out / "benchmark.json"
    mp = out / "benchmark.md"
    jp.write_text(json.dumps(report, default=str, indent=1))
    mp.write_text(format_markdown_report(report))
    return jp, mp


# ----------------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run leak-free 3-track arrival model benchmark.")
    ap.add_argument("--features-dir", required=True, help="DuckDB feature Parquet partitions (day=YYYY-MM-DD/rows.parquet)")
    ap.add_argument("--out", default="data/benchmark")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--test-from", default=None)
    ap.add_argument("--val-days", type=int, default=7)
    ap.add_argument("--gap-hours", type=float, default=4.0)
    ap.add_argument("--backend", choices=("auto", "xgboost", "lightgbm", "sklearn"), default="auto")
    ap.add_argument("--max-iter", type=int, default=600)
    ap.add_argument("--train-cap", type=int, default=None)
    ap.add_argument("--rolling-windows", type=int, default=0, help="optional multi-regime rolling windows count")
    ap.add_argument("--distill", action="store_true", help="also benchmark Tier 2 DistilledClientModel")
    ap.add_argument("--client-model", default=None, help="optional path to client_model.json for Track 3")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    first = date.fromisoformat(args.start) if args.start else None
    last = date.fromisoformat(args.end) if args.end else None
    rows = load_feature_partitions(args.features_dir, start=first, end=last)
    if rows.empty:
        log.error("no rows found in %s", args.features_dir)
        return 2

    gap_sec = float(args.gap_hours) * 3600.0
    test_ts = tm._day_bounds(date.fromisoformat(args.test_from))[0] if args.test_from else None
    val_ts = tm._day_bounds(date.fromisoformat(args.test_from) - timedelta(days=args.val_days))[0] if args.test_from else None

    t1, model = run_track1_archive(
        rows, test_start_ts=test_ts, val_start_ts=val_ts, gap_sec=gap_sec,
        backend=args.backend, max_iter=args.max_iter, train_cap=args.train_cap, seed=args.seed,
    )
    report: dict = {"generated_at": time.time(), "track1_archive": t1}

    dist = None
    if args.distill:
        dist = DistilledClientModel.train(rows, profiles=model.profiles, split_ts=test_ts, val_ts=val_ts,
                                          gap_sec=gap_sec, seed=args.seed)
        report["distilled_card"] = dist.card

    cm_dict = json.loads(Path(args.client_model).read_text()) if args.client_model and Path(args.client_model).exists() else None
    split = make_chronological_split(rows, test_start_ts=test_ts, val_start_ts=val_ts, gap_sec=gap_sec)
    report["track3_replay"] = run_track3_replay(split.test, server_model=model, distilled_model=dist,
                                                client_model_dict=cm_dict, seed=args.seed)

    if args.rolling_windows > 0:
        days = sorted(pd.to_datetime(rows["t"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.date.unique())
        wins = rolling_windows(days, n_windows=args.rolling_windows, val_days=args.val_days)
        w_reports = []
        for w in wins:
            sub = rows[rows["t"] < w["test_end_ts"]]
            wr, _ = run_track1_archive(sub, test_start_ts=w["test_start_ts"], val_start_ts=w["val_start_ts"],
                                       gap_sec=gap_sec, backend=args.backend, max_iter=args.max_iter,
                                       train_cap=args.train_cap, seed=args.seed)
            w_reports.append({"window": w, "mae": wr["test"].get("mae"), "coverage": wr["test"].get("coverage_p10_p90"),
                              "coverage_gate_pass": wr["test"].get("coverage_gate_pass")})
        report["rolling_windows"] = w_reports

    jp, mp = save_benchmark_report(report, args.out)
    log.info("benchmark saved to %s and %s", jp, mp)
    print(format_markdown_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
