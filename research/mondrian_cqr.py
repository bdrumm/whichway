"""Mondrian Conformalized Quantile Regression (CQR) + Online Adaptive Conformal Inference (ACI).

1. **Mondrian CQR:** Fits asymmetric two-sided additive conformal offsets ``(d_lo, d_hi)``
   per Mondrian regime ``(horizon_bin, alert_active, adverse_outdoor)`` strictly on Val,
   with hierarchical empirical-Bayes shrinkage for rare regimes and guaranteed non-crossing
   ``p10 <= p50 <= p90``.
2. **Online ACI (Gibbs & Candes 2021):** Adapts the effective miscoverage target
   ``alpha_{t+1} = clip(alpha_t + gamma * (alpha - 1[y_t not in C_t]), alpha_min, alpha_max)``
   with **strictly causal delayed feedback** (observations enter the score buffer and trigger
   alpha updates ONLY once ``t_d <= current_t``!) to guarantee stable coverage across sudden
   distribution shifts (snowstorms, heavy rain, major alert bursts).
"""
from __future__ import annotations

import heapq
import math
from collections import deque
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from pipeline.benchmark import pinball_loss, winkler_score

DEFAULT_HORIZON_BINS: tuple[tuple[int, int, str], ...] = (
    (1, 1, "k=1"),
    (2, 3, "k=2-3"),
    (4, 6, "k=4-6"),
    (7, 12, "k=7-12"),
    (13, 18, "k=13-18"),
    (19, 999, "k=19+"),
)


def assign_horizon_bin(k_vals: np.ndarray, bins: tuple[tuple[int, int, str], ...] = DEFAULT_HORIZON_BINS) -> np.ndarray:
    """Map integer horizon ``k`` to Mondrian horizon bin index ``0..len(bins)-1``."""
    kv = np.asarray(k_vals, dtype=np.int32)
    out = np.full(len(kv), len(bins) - 1, dtype=np.int32)
    for i, (lo, hi, _lab) in enumerate(bins):
        out[(kv >= lo) & (kv <= hi)] = i
    return out


def assign_mondrian_groups(
    df: pd.DataFrame,
    *,
    horizon_bins: tuple[tuple[int, int, str], ...] = DEFAULT_HORIZON_BINS,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extract Mondrian group components ``(horizon_bin, alert_active, adverse_outdoor)``."""
    n = len(df)
    if n == 0:
        z = np.zeros(0, dtype=np.int32)
        return z, z, z

    k = pd.to_numeric(df["k"], errors="coerce").fillna(1).astype(np.int32).values if "k" in df.columns else np.ones(n, dtype=np.int32)
    h_bin = assign_horizon_bin(k, horizon_bins)

    if "alert_active" in df.columns:
        alert = (pd.to_numeric(df["alert_active"], errors="coerce").fillna(0.0).values > 0.5).astype(np.int32)
    else:
        alert = np.zeros(n, dtype=np.int32)

    # Adverse outdoor weather: outdoor exposure AND snow/precip/freezing conditions
    frac_out = pd.to_numeric(df["frac_outdoor_ahead"], errors="coerce").fillna(0.0).values if "frac_outdoor_ahead" in df.columns else np.zeros(n)
    snow = pd.to_numeric(df["snow_cm"], errors="coerce").fillna(0.0).values if "snow_cm" in df.columns else np.zeros(n)
    p3h = pd.to_numeric(df["precip_3h_mm"], errors="coerce").fillna(0.0).values if "precip_3h_mm" in df.columns else (
        pd.to_numeric(df["precip_mm"], errors="coerce").fillna(0.0).values if "precip_mm" in df.columns else np.zeros(n)
    )
    temp = pd.to_numeric(df["temp_c"], errors="coerce").fillna(15.0).values if "temp_c" in df.columns else np.full(n, 15.0)
    adverse_wx = (snow > 0.05) | (p3h > 0.5) | (temp <= 0.0)
    # If station outdoor exposure isn't populated, fall back to adverse weather alone so the regime axis stays active
    if "frac_outdoor_ahead" in df.columns and (frac_out > 0.05).any():
        adv_out = ((frac_out > 0.10) & adverse_wx).astype(np.int32)
    else:
        adv_out = adverse_wx.astype(np.int32)
    return h_bin, alert, adv_out


def group_keys_from_df(df: pd.DataFrame) -> list[tuple[int, int, int]]:
    h, a, o = assign_mondrian_groups(df)
    return list(zip(h.tolist(), a.tolist(), o.tolist()))


def _conformal_quantile(scores: np.ndarray, alpha_tail: float) -> float:
    """Exact finite-sample conformal quantile at level ``1 - alpha_tail``."""
    n = len(scores)
    if n == 0:
        return 0.0
    a = float(np.clip(alpha_tail, 1e-4, 1.0 - 1e-4))
    lvl = min(1.0, math.ceil((n + 1) * (1.0 - a)) / n)
    return float(np.quantile(scores, lvl))


# ----------------------------------------------------------------------------- Static Mondrian CQR

@dataclass
class MondrianCQR:
    """Hierarchical two-sided additive Mondrian CQR across ``(horizon_bin, alert_active, adverse_outdoor)``."""
    alpha: float = 0.20
    min_group_n: int = 50
    prior_n: float = 25.0
    horizon_bins: tuple[tuple[int, int, str], ...] = DEFAULT_HORIZON_BINS

    global_offset: tuple[float, float] = (0.0, 0.0)
    by_h: dict[int, tuple[float, float]] = field(default_factory=dict)
    by_ha: dict[tuple[int, int], tuple[float, float]] = field(default_factory=dict)
    by_group: dict[tuple[int, int, int], tuple[float, float]] = field(default_factory=dict)
    group_counts: dict[tuple[int, int, int], int] = field(default_factory=dict)

    def fit(self, val_df: pd.DataFrame, p10: np.ndarray, p50: np.ndarray, p90: np.ndarray, y: np.ndarray | None = None) -> "MondrianCQR":
        yv = np.asarray(val_df["delta_sec"].values if y is None else y, dtype=np.float64)
        q50 = np.asarray(p50, dtype=np.float64)
        q10 = np.minimum(np.asarray(p10, dtype=np.float64), q50)
        q90 = np.maximum(np.asarray(p90, dtype=np.float64), q50)
        fin = np.isfinite(yv) & np.isfinite(q10) & np.isfinite(q50) & np.isfinite(q90)
        if not fin.any():
            return self

        s_lo = q10[fin] - yv[fin]
        s_hi = yv[fin] - q90[fin]
        h_bin, alert, adv_out = assign_mondrian_groups(val_df.iloc[np.where(fin)[0]], horizon_bins=self.horizon_bins)
        tail = self.alpha / 2.0

        # Level 0: global
        g_lo, g_hi = _conformal_quantile(s_lo, tail), _conformal_quantile(s_hi, tail)
        self.global_offset = (g_lo, g_hi)

        # Level 1: horizon_bin
        self.by_h = {}
        for hb in np.unique(h_bin):
            m = h_bin == hb
            nh = int(m.sum())
            dlo, dhi = _conformal_quantile(s_lo[m], tail), _conformal_quantile(s_hi[m], tail)
            if nh >= self.min_group_n:
                self.by_h[int(hb)] = (dlo, dhi)
            else:
                w = nh / (nh + self.prior_n)
                self.by_h[int(hb)] = (w * dlo + (1.0 - w) * g_lo, w * dhi + (1.0 - w) * g_hi)

        # Level 2: (horizon_bin, alert_active)
        self.by_ha = {}
        for hb in np.unique(h_bin):
            for al in (0, 1):
                m = (h_bin == hb) & (alert == al)
                nha = int(m.sum())
                if nha < 5:
                    continue
                parent = self.by_h.get(int(hb), self.global_offset)
                dlo, dhi = _conformal_quantile(s_lo[m], tail), _conformal_quantile(s_hi[m], tail)
                if nha >= self.min_group_n:
                    self.by_ha[(int(hb), int(al))] = (dlo, dhi)
                else:
                    w = nha / (nha + self.prior_n)
                    self.by_ha[(int(hb), int(al))] = (w * dlo + (1.0 - w) * parent[0], w * dhi + (1.0 - w) * parent[1])

        # Level 3: full Mondrian cell (horizon_bin, alert_active, adverse_outdoor)
        self.by_group = {}
        self.group_counts = {}
        for hb in np.unique(h_bin):
            for al in (0, 1):
                for ao in (0, 1):
                    m = (h_bin == hb) & (alert == al) & (adv_out == ao)
                    ng = int(m.sum())
                    if ng < 5:
                        continue
                    key = (int(hb), int(al), int(ao))
                    self.group_counts[key] = ng
                    parent = self.by_ha.get((int(hb), int(al)), self.by_h.get(int(hb), self.global_offset))
                    dlo, dhi = _conformal_quantile(s_lo[m], tail), _conformal_quantile(s_hi[m], tail)
                    if ng >= self.min_group_n:
                        self.by_group[key] = (dlo, dhi)
                    else:
                        w = ng / (ng + self.prior_n)
                        self.by_group[key] = (w * dlo + (1.0 - w) * parent[0], w * dhi + (1.0 - w) * parent[1])
        return self

    def offset_for(self, key: tuple[int, int, int]) -> tuple[float, float]:
        if key in self.by_group:
            return self.by_group[key]
        ha = (key[0], key[1])
        if ha in self.by_ha:
            return self.by_ha[ha]
        return self.by_h.get(key[0], self.global_offset)

    def apply(self, df: pd.DataFrame, p10: np.ndarray, p50: np.ndarray, p90: np.ndarray) -> pd.DataFrame:
        q50 = np.asarray(p50, dtype=np.float64)
        q10 = np.minimum(np.asarray(p10, dtype=np.float64), q50)
        q90 = np.maximum(np.asarray(p90, dtype=np.float64), q50)
        if len(df) == 0:
            return pd.DataFrame({"p10": q10, "p50": q50, "p90": q90}, index=df.index)
        h_bin, alert, adv_out = assign_mondrian_groups(df, horizon_bins=self.horizon_bins)
        dlo = np.empty(len(df), dtype=np.float64)
        dhi = np.empty(len(df), dtype=np.float64)
        for hb in np.unique(h_bin):
            for al in (0, 1):
                for ao in (0, 1):
                    m = (h_bin == hb) & (alert == al) & (adv_out == ao)
                    if not m.any():
                        continue
                    lo_off, hi_off = self.offset_for((int(hb), int(al), int(ao)))
                    dlo[m] = lo_off
                    dhi[m] = hi_off
        c10 = np.minimum(q10 - dlo, q50)
        c90 = np.maximum(q90 + dhi, q50)
        return pd.DataFrame({"p10": c10, "p50": q50, "p90": c90}, index=df.index)


# ----------------------------------------------------------------------------- Online Adaptive Conformal Inference (ACI)

class OnlineACI:
    """Online Adaptive Conformal Inference (Gibbs & Candes 2021) with per-horizon-regime buffers.

    Update rule upon observing realized error ``err_t = 1[y_t not in [p10_t, p90_t]]``:
        ``alpha_{t+1} = clip(alpha_t + gamma * (alpha - err_t), alpha_min, alpha_max)``
    """

    def __init__(
        self,
        *,
        alpha: float = 0.20,
        gamma: float = 0.02,
        window_size: int = 400,
        alpha_min: float = 0.01,
        alpha_max: float = 0.60,
        min_buffer: int = 25,
    ):
        self.alpha = float(alpha)
        self.gamma = float(gamma)
        self.window_size = int(window_size)
        self.alpha_min = float(alpha_min)
        self.alpha_max = float(alpha_max)
        self.min_buffer = int(min_buffer)
        self.alpha_t: dict[int, float] = {}
        self._buf_lo: dict[int, deque[float]] = {}
        self._buf_hi: dict[int, deque[float]] = {}
        self._global_lo: deque[float] = deque(maxlen=window_size)
        self._global_hi: deque[float] = deque(maxlen=window_size)
        self._global_alpha: float = float(alpha)

    def warm_start(self, val_df: pd.DataFrame, p10: np.ndarray, p50: np.ndarray, p90: np.ndarray, y: np.ndarray | None = None) -> "OnlineACI":
        """Seed rolling score buffers from the chronological validation tail (strictly pre-test)."""
        yv = np.asarray(val_df["delta_sec"].values if y is None else y, dtype=np.float64)
        q50 = np.asarray(p50, dtype=np.float64)
        q10 = np.minimum(np.asarray(p10, dtype=np.float64), q50)
        q90 = np.maximum(np.asarray(p90, dtype=np.float64), q50)
        h_bin, _, _ = assign_mondrian_groups(val_df)
        s_lo = q10 - yv
        s_hi = yv - q90

        # Take tail chronologically
        order = np.argsort(val_df["t"].values) if "t" in val_df.columns else np.arange(len(val_df))
        for i in order[-min(len(order), self.window_size * 4) :]:
            if not (math.isfinite(s_lo[i]) and math.isfinite(s_hi[i])):
                continue
            hb = int(h_bin[i])
            self._buf_lo.setdefault(hb, deque(maxlen=self.window_size)).append(float(s_lo[i]))
            self._buf_hi.setdefault(hb, deque(maxlen=self.window_size)).append(float(s_hi[i]))
            self.alpha_t.setdefault(hb, self.alpha)
            self._global_lo.append(float(s_lo[i]))
            self._global_hi.append(float(s_hi[i]))
        return self

    def current_offsets(self, horizon_bin: int, base_offset: tuple[float, float] = (0.0, 0.0)) -> tuple[float, float]:
        """Compute current adaptive two-sided additive offsets for ``horizon_bin``."""
        a_eff = self.alpha_t.get(horizon_bin, self._global_alpha)
        buf_lo = self._buf_lo.get(horizon_bin)
        buf_hi = self._buf_hi.get(horizon_bin)
        if buf_lo is not None and len(buf_lo) >= self.min_buffer:
            lo_q = _conformal_quantile(np.fromiter(buf_lo, dtype=np.float64), a_eff / 2.0)
            hi_q = _conformal_quantile(np.fromiter(buf_hi, dtype=np.float64), a_eff / 2.0)
            return lo_q, hi_q
        if len(self._global_lo) >= self.min_buffer:
            lo_q = _conformal_quantile(np.fromiter(self._global_lo, dtype=np.float64), a_eff / 2.0)
            hi_q = _conformal_quantile(np.fromiter(self._global_hi, dtype=np.float64), a_eff / 2.0)
            return lo_q, hi_q
        return base_offset

    def update(self, horizon_bin: int, s_lo: float, s_hi: float, miscovered: bool) -> float:
        """Apply Gibbs & Candes ACI step on one realized observation."""
        err = 1.0 if miscovered else 0.0
        cur_a = self.alpha_t.get(horizon_bin, self.alpha)
        nxt_a = float(np.clip(cur_a + self.gamma * (self.alpha - err), self.alpha_min, self.alpha_max))
        self.alpha_t[horizon_bin] = nxt_a
        self._global_alpha = float(np.clip(self._global_alpha + 0.5 * self.gamma * (self.alpha - err), self.alpha_min, self.alpha_max))
        if math.isfinite(s_lo) and math.isfinite(s_hi):
            self._buf_lo.setdefault(horizon_bin, deque(maxlen=self.window_size)).append(float(s_lo))
            self._buf_hi.setdefault(horizon_bin, deque(maxlen=self.window_size)).append(float(s_hi))
            self._global_lo.append(float(s_lo))
            self._global_hi.append(float(s_hi))
        return nxt_a


def _eval_interval_suite(
    df: pd.DataFrame,
    y: np.ndarray,
    p10: np.ndarray,
    p50: np.ndarray,
    p90: np.ndarray,
    *,
    alpha: float = 0.20,
    rolling_window: int = 250,
) -> dict:
    cov_arr = ((y >= p10) & (y <= p90)).astype(np.float64)
    overall_cov = float(np.mean(cov_arr))
    target = 1.0 - alpha
    width = p90 - p10

    # Worst-group Mondrian coverage gap (for groups with >= 30 rows)
    h_bin, alert, adv_out = assign_mondrian_groups(df)
    group_stats = []
    for hb in np.unique(h_bin):
        for al in (0, 1):
            for ao in (0, 1):
                m = (h_bin == hb) & (alert == al) & (adv_out == ao)
                ng = int(m.sum())
                if ng >= 30:
                    cg = float(np.mean(cov_arr[m]))
                    group_stats.append({
                        "group": f"h{int(hb)}_a{int(al)}_o{int(ao)}",
                        "n": ng,
                        "coverage": round(cg, 4),
                        "gap": round(abs(cg - target), 4),
                        "width_median": round(float(np.median(width[m])), 2),
                    })
    worst_gap = max((g["gap"] for g in group_stats), default=abs(overall_cov - target))

    # Adverse regime coverage (alert_active == 1 OR adverse_outdoor == 1)
    stress_mask = (alert == 1) | (adv_out == 1)
    stress_cov = float(np.mean(cov_arr[stress_mask])) if stress_mask.sum() >= 20 else None

    # Rolling chronological coverage stability & max drawdown below target
    if len(cov_arr) >= rolling_window:
        cs = np.concatenate([[0.0], np.cumsum(cov_arr)])
        roll = (cs[rolling_window:] - cs[:-rolling_window]) / float(rolling_window)
        roll_std = float(np.std(roll))
        roll_min = float(np.min(roll))
        max_drawdown = float(max(0.0, target - roll_min))
    else:
        roll_std = 0.0
        roll_min = overall_cov
        max_drawdown = float(max(0.0, target - overall_cov))

    return {
        "n": int(len(y)),
        "coverage": round(overall_cov, 4),
        "coverage_error": round(abs(overall_cov - target), 4),
        "stress_coverage": round(stress_cov, 4) if stress_cov is not None else None,
        "worst_group_gap": round(float(worst_gap), 4),
        "rolling_cov_std": round(roll_std, 4),
        "rolling_cov_min": round(roll_min, 4),
        "max_coverage_drawdown": round(max_drawdown, 4),
        "width_median_sec": round(float(np.median(width)), 2),
        "winkler_score": round(winkler_score(y, p10, p90, alpha=alpha), 3),
        "pinball_mean": round((pinball_loss(y, p10, 0.1) + pinball_loss(y, p50, 0.5) + pinball_loss(y, p90, 0.9)) / 3.0, 3),
        "crossing_rate": round(float(np.mean((p10 > p50) | (p50 > p90))), 6),
        "groups": group_stats,
    }


def simulate_online_aci(
    val_df: pd.DataFrame,
    val_pred: pd.DataFrame,
    test_df: pd.DataFrame,
    test_pred: pd.DataFrame,
    *,
    alpha: float = 0.20,
    gamma: float = 0.025,
    window_size: int = 400,
    update_stride: int = 1,
    rolling_window: int = 250,
    max_stream_rows: int = 50_000,
) -> dict:
    """Chronological simulation comparing Raw, Global CQR, Mondrian CQR, and Mondrian + Online ACI.

    Enforces strictly causal delayed feedback: a test prediction issued at ``t`` only reveals its
    outcome ``y`` to the ACI controller once ``current_t >= t_d`` (destination arrival time).
    """
    if test_df is None or test_df.empty:
        return {"status": "empty"}

    # Sort test stream strictly chronologically by prediction issue time t
    t_col = test_df["t"].values.astype(np.float64) if "t" in test_df.columns else np.arange(len(test_df), dtype=np.float64)
    order = np.argsort(t_col, kind="stable")
    if len(order) > max_stream_rows:
        # Subsample evenly across time while preserving strict chronological order
        pick = np.linspace(0, len(order) - 1, max_stream_rows, dtype=np.int64)
        order = order[pick]
    te = test_df.iloc[order].reset_index(drop=True)
    tp = test_pred.iloc[order].reset_index(drop=True)

    y_te = te["delta_sec"].values.astype(np.float64)
    raw10 = np.minimum(tp["p10"].values.astype(np.float64), tp["p50"].values.astype(np.float64))
    raw50 = tp["p50"].values.astype(np.float64)
    raw90 = np.maximum(tp["p90"].values.astype(np.float64), raw50)

    # 1. Static Global CQR (fitted on Val)
    y_va = val_df["delta_sec"].values.astype(np.float64)
    vp50 = val_pred["p50"].values.astype(np.float64)
    vp10 = np.minimum(val_pred["p10"].values.astype(np.float64), vp50)
    vp90 = np.maximum(val_pred["p90"].values.astype(np.float64), vp50)
    g_lo = _conformal_quantile(vp10 - y_va, alpha / 2.0)
    g_hi = _conformal_quantile(y_va - vp90, alpha / 2.0)
    glob10 = np.minimum(raw10 - g_lo, raw50)
    glob90 = np.maximum(raw90 + g_hi, raw50)

    # 2. Static Mondrian CQR (fitted on Val)
    mcqr = MondrianCQR(alpha=alpha).fit(val_df, vp10, vp50, vp90, y_va)
    m_pred = mcqr.apply(te, raw10, raw50, raw90)

    # 3. Mondrian CQR + Online ACI with strictly causal delayed feedback (t_d <= current_t)
    aci = OnlineACI(alpha=alpha, gamma=gamma, window_size=window_size).warm_start(val_df, vp10, vp50, vp90, y_va)
    h_bin, alert, adv_out = assign_mondrian_groups(te)
    t_issue = te["t"].values.astype(np.float64) if "t" in te.columns else np.arange(len(te), dtype=np.float64)
    t_realize = te["t_d"].values.astype(np.float64) if "t_d" in te.columns else t_issue

    # Cache base Mondrian static offsets per cell; ACI adapts residual offsets on top of base Mondrian
    aci10 = np.empty(len(te), dtype=np.float64)
    aci90 = np.empty(len(te), dtype=np.float64)
    alpha_trace = np.empty(len(te), dtype=np.float64)

    # Re-seed ACI buffers on Mondrian-adjusted residuals so ACI tracks regime-shift residual drift cleanly!
    m_val = mcqr.apply(val_df, vp10, vp50, vp90)
    aci = OnlineACI(alpha=alpha, gamma=gamma, window_size=window_size).warm_start(
        val_df, m_val["p10"].values, m_val["p50"].values, m_val["p90"].values, y_va
    )
    m10 = m_pred["p10"].values
    m90 = m_pred["p90"].values

    # Priority queue of pending delayed outcomes: (realize_ts, idx, h_bin, s_lo, s_hi, miscovered)
    pending: list[tuple[float, int, int, float, float, bool]] = []
    cached_off: dict[int, tuple[float, float]] = {}
    updates_since_refresh = 0

    for i in range(len(te)):
        now_t = t_issue[i]
        # Process all strictly completed trips (realize_ts <= now_t)
        while pending and pending[0][0] <= now_t:
            _, _pi, p_hb, p_slo, p_shi, p_mis = heapq.heappop(pending)
            aci.update(p_hb, p_slo, p_shi, p_mis)
            updates_since_refresh += 1
            if updates_since_refresh >= update_stride:
                cached_off.pop(p_hb, None)
                updates_since_refresh = 0

        hb = int(h_bin[i])
        off = cached_off.get(hb)
        if off is None:
            off = aci.current_offsets(hb, base_offset=(0.0, 0.0))
            cached_off[hb] = off

        p10_i = min(m10[i] - off[0], raw50[i])
        p90_i = max(m90[i] + off[1], raw50[i])
        aci10[i] = p10_i
        aci90[i] = p90_i
        alpha_trace[i] = aci.alpha_t.get(hb, alpha)

        # Enqueue outcome for causal update at realize_ts = t_d
        y_i = y_te[i]
        if math.isfinite(y_i):
            mis = bool((y_i < p10_i) or (y_i > p90_i))
            heapq.heappush(pending, (float(t_realize[i]), i, hb, float(m10[i] - y_i), float(y_i - m90[i]), mis))

    rw = min(rolling_window, max(50, len(te) // 6))
    return {
        "status": "ok",
        "alpha_target": alpha,
        "gamma": gamma,
        "n_val": int(len(val_df)),
        "n_test_stream": int(len(te)),
        "raw": _eval_interval_suite(te, y_te, raw10, raw50, raw90, alpha=alpha, rolling_window=rw),
        "global_cqr": _eval_interval_suite(te, y_te, glob10, raw50, glob90, alpha=alpha, rolling_window=rw),
        "mondrian_cqr": _eval_interval_suite(te, y_te, m10, raw50, m90, alpha=alpha, rolling_window=rw),
        "mondrian_aci": {
            **_eval_interval_suite(te, y_te, aci10, raw50, aci90, alpha=alpha, rolling_window=rw),
            "alpha_t_mean": round(float(np.mean(alpha_trace)), 4),
            "alpha_t_min": round(float(np.min(alpha_trace)), 4),
            "alpha_t_max": round(float(np.max(alpha_trace)), 4),
        },
        "mondrian_model": mcqr,
    }
