"""Statistical significance and rider-impact estimation.

An issue is *significant* when the window differs from the baseline in a way
that is unlikely to be noise (bootstrap CI excludes zero, Mann-Whitney p below
alpha), *material* (effect size, additional platform time in minutes) and
*costly* (riders exposed x extra minutes). The severity score combines the
three on a 0-100 scale so issues at different stations can be ranked.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Sequence

import numpy as np
import pandas as pd
from scipy import stats

from .. import config
from ..sources.gtfs_static import NY_TZ


# Smallest difference that matters in practice; a statistically significant change below
# this is reported as "flat". Keys are metric names, values in the metric's own unit.
MIN_EFFECT: dict[str, float] = {
    "lateness_sec": 20.0, "headway_sec": 15.0, "apt_sec": 15.0, "late_share": 0.02, "gap_share": 0.02,
    "bunching_share": 0.02, "headway_cv": 0.03, "problem_share": 0.02, "service_delivered": 0.02,
    "lateness_median_sec": 20.0, "lateness_mean_sec": 20.0,
}
# Stricter thresholds used when scanning hours of the day (24 x 5 tests invite false positives).
MIN_EFFECT_FOCUS: dict[str, float] = {"apt_sec": 30.0, "late_share": 0.02, "problem_share": 0.03,
                                      "lateness_median_sec": 45.0, "lateness_mean_sec": 45.0}


@dataclass
class Comparison:
    metric: str
    window_value: float
    baseline_value: float
    diff: float
    ci_lo: float
    ci_hi: float
    p_value: float
    effect_size: float          # Cliff's delta, -1..1
    n_window: int
    n_baseline: int
    significant: bool           # statistically (CI excludes 0 and p/q < alpha)
    direction: str              # "worse" | "better" | "flat" (requires significant AND material)
    material: bool = True       # |diff| >= MIN_EFFECT[metric]
    q_value: float | None = None
    fdr_significant: bool | None = None
    block_bootstrap: bool = False
    n_blocks_window: int | None = None
    n_blocks_baseline: int | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def benjamini_hochberg(p_values: Sequence[float] | np.ndarray | pd.Series) -> list[float]:
    """Benjamini-Hochberg step-up FDR adjustment returning q-values aligned to ``p_values``.

    Non-finite or None entries are preserved as ``nan`` and excluded from the test count ``m``.
    """
    raw = [float(p) if (p is not None and np.isfinite(p)) else float("nan") for p in p_values]
    n = len(raw)
    if n == 0:
        return []
    finite_idx = [i for i, p in enumerate(raw) if np.isfinite(p)]
    m = len(finite_idx)
    if m == 0:
        return [float("nan")] * n
    p_arr = np.clip(np.array([raw[i] for i in finite_idx], dtype=float), 0.0, 1.0)
    order = np.argsort(p_arr, kind="mergesort")
    ranked = p_arr[order]
    ranks = np.arange(1, m + 1, dtype=float)
    adj = ranked * (m / ranks)
    adj = np.minimum.accumulate(adj[::-1])[::-1]
    adj = np.clip(adj, 0.0, 1.0)
    q_out = [float("nan")] * n
    for pos, orig_pos in enumerate(order):
        q_out[finite_idx[orig_pos]] = float(adj[pos])
    return q_out


def apply_fdr(comparisons: list[Comparison], alpha: float = 0.05) -> list[Comparison]:
    """Apply Benjamini-Hochberg FDR across ``comparisons`` in place and return them."""
    if not comparisons:
        return comparisons
    q_vals = benjamini_hochberg([c.p_value for c in comparisons])
    for c, q in zip(comparisons, q_vals):
        if np.isfinite(q):
            c.q_value = float(q)
            fdr_sig = bool(c.significant and q < alpha)
        else:
            c.q_value = None
            fdr_sig = False
        c.fdr_significant = fdr_sig
        c.significant = fdr_sig
        if not fdr_sig:
            c.direction = "flat"
    return comparisons


def _normalize_blocks(blocks, n: int) -> np.ndarray | None:
    """Convert service_date / timestamp / cluster labels into string block keys of length ``n``."""
    if blocks is None:
        return None
    arr = np.asarray(blocks, dtype=object)
    if arr.ndim != 1 or len(arr) != n:
        return None
    if len(arr) == 0:
        return np.array([], dtype=object)
    # Detect epoch timestamps (seconds since 1970, >= 1e8) and convert to NY service_date (03:00 rollover)
    try:
        num = pd.to_numeric(pd.Series(arr), errors="coerce")
        if num.notna().all() and float(num.min()) >= 1e8:
            local = pd.to_datetime(num, unit="s", utc=True).dt.tz_convert(NY_TZ) - pd.Timedelta(hours=3)
            return local.dt.strftime("%Y-%m-%d").to_numpy(dtype=object)
    except Exception:
        pass
    out = np.empty(n, dtype=object)
    any_valid = False
    for i, v in enumerate(arr):
        if v is None or (isinstance(v, (float, np.floating)) and np.isnan(v)) or pd.isna(v):
            out[i] = None
        else:
            out[i] = str(v)
            any_valid = True
    return out if any_valid else None


def _resample_side(
    x: np.ndarray,
    blk: np.ndarray | None,
    n_iter: int,
    rng: np.random.Generator,
) -> tuple[np.ndarray, float, float, str, int | None]:
    """Resample one group's mean via day-clustered, moving-block, or IID bootstrap.

    Returns ``(boot_means, analytic_var, df, method, n_blocks)``.
    """
    n = x.size
    if blk is not None:
        valid = np.array([b is not None for b in blk], dtype=bool)
        if valid.all():
            uniq, inv = np.unique(blk.astype(str), return_inverse=True)
            k = len(uniq)
            if k >= 3:
                sums = np.bincount(inv, weights=x, minlength=k).astype(float)
                cnts = np.bincount(inv, minlength=k).astype(float)
                idx = rng.integers(0, k, size=(n_iter, k))
                means = sums[idx].sum(axis=1) / cnts[idx].sum(axis=1)
                mean_x = float(x.mean())
                mean_c = n / k
                u = (sums - mean_x * cnts) / mean_c
                var_c = float(np.sum(u ** 2) / (k * (k - 1)))
                return means, var_c, float(k - 1), "day_cluster", int(k)
            if n >= 8:
                blk_len = min(max(2, int(round(n ** (1.0 / 3.0)))), max(2, n // 4))
                n_draw = int(np.ceil(n / blk_len))
                ext = np.concatenate([x, x[: blk_len - 1]])
                cs = np.concatenate([[0.0], np.cumsum(ext)])
                blk_means = (cs[blk_len:] - cs[:-blk_len]) / float(blk_len)
                idx = rng.integers(0, n, size=(n_iter, n_draw))
                means = blk_means[idx].mean(axis=1)
                var_mb = float(np.var(means, ddof=1))
                df_mb = max(2.0, float(n) / blk_len - 1.0)
                return means, var_mb, df_mb, "moving_block", int(k)
    means = rng.choice(x, (n_iter, n)).mean(axis=1)
    var_iid = float(np.var(x, ddof=1) / n) if n > 1 else 0.0
    return means, var_iid, float(max(1, n - 1)), "iid", None


def _cluster_stats(x: np.ndarray, blk_str: np.ndarray) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Return ``(sums, counts, mean_x, cluster_var)`` for cluster-grouped array ``x``."""
    uniq, inv = np.unique(blk_str, return_inverse=True)
    k = len(uniq)
    sums = np.bincount(inv, weights=x, minlength=k).astype(float)
    cnts = np.bincount(inv, minlength=k).astype(float)
    mean_x = float(x.mean())
    if k < 2:
        return sums, cnts, mean_x, 0.0
    mean_c = float(x.size) / float(k)
    u = (sums - mean_x * cnts) / mean_c
    var_c = float(np.sum(u ** 2) / (k * (k - 1)))
    return sums, cnts, mean_x, var_c


def _try_daytype_stratified_bootstrap(
    a_fin: np.ndarray,
    b_fin: np.ndarray,
    ba: np.ndarray | None,
    bb: np.ndarray | None,
    n_iter: int,
    alpha: float,
    rng: np.random.Generator,
) -> dict | None:
    """Daytype-stratified (weekday vs weekend) day-clustered block bootstrap.

    Eliminates artificial variance from randomly drawing varying weekday/weekend counts
    across a fixed calendar window while preserving full within-day train clustering.
    Activated only when both groups have parseable calendar dates with >= 2 weekday
    clusters and >= 2 weekend clusters.
    """
    if ba is None or bb is None:
        return None
    if any(x is None for x in ba) or any(x is None for x in bb):
        return None
    ba_s = ba.astype(str)
    bb_s = bb.astype(str)
    ua = np.unique(ba_s)
    ub = np.unique(bb_s)
    if len(ua) < 4 or len(ub) < 4:
        return None
    try:
        da_map = {str(s): (pd.Timestamp(str(s)).dayofweek < 5) for s in ua}
        db_map = {str(s): (pd.Timestamp(str(s)).dayofweek < 5) for s in ub}
    except Exception:
        return None
    a_wk_days = [s for s, is_wk in da_map.items() if is_wk]
    a_we_days = [s for s, is_wk in da_map.items() if not is_wk]
    b_wk_days = [s for s, is_wk in db_map.items() if is_wk]
    b_we_days = [s for s, is_wk in db_map.items() if not is_wk]
    if len(a_wk_days) < 2 or len(a_we_days) < 2 or len(b_wk_days) < 2 or len(b_we_days) < 2:
        return None

    ma_wk = np.array([da_map[s] for s in ba_s], dtype=bool)
    mb_wk = np.array([db_map[s] for s in bb_s], dtype=bool)
    w_wk = float(ma_wk.sum()) / float(len(a_fin))
    w_we = 1.0 - w_wk

    sa_wk, ca_wk, m_a_wk, va_wk = _cluster_stats(a_fin[ma_wk], ba_s[ma_wk])
    sa_we, ca_we, m_a_we, va_we = _cluster_stats(a_fin[~ma_wk], ba_s[~ma_wk])
    sb_wk, cb_wk, m_b_wk, vb_wk = _cluster_stats(b_fin[mb_wk], bb_s[mb_wk])
    sb_we, cb_we, m_b_we, vb_we = _cluster_stats(b_fin[~mb_wk], bb_s[~mb_wk])

    ka_wk, ka_we = len(sa_wk), len(sa_we)
    kb_wk, kb_we = len(sb_wk), len(sb_we)

    idx_a_wk = rng.integers(0, ka_wk, size=(n_iter, ka_wk))
    idx_a_we = rng.integers(0, ka_we, size=(n_iter, ka_we))
    idx_b_wk = rng.integers(0, kb_wk, size=(n_iter, kb_wk))
    idx_b_we = rng.integers(0, kb_we, size=(n_iter, kb_we))

    boot_a_wk = sa_wk[idx_a_wk].sum(axis=1) / ca_wk[idx_a_wk].sum(axis=1)
    boot_a_we = sa_we[idx_a_we].sum(axis=1) / ca_we[idx_a_we].sum(axis=1)
    boot_b_wk = sb_wk[idx_b_wk].sum(axis=1) / cb_wk[idx_b_wk].sum(axis=1)
    boot_b_we = sb_we[idx_b_we].sum(axis=1) / cb_we[idx_b_we].sum(axis=1)

    diffs = w_wk * (boot_a_wk - boot_b_wk) + w_we * (boot_a_we - boot_b_we)
    diff = float(w_wk * (m_a_wk - m_b_wk) + w_we * (m_a_we - m_b_we))
    lo = float(np.quantile(diffs, alpha / 2))
    hi = float(np.quantile(diffs, 1 - alpha / 2))

    se_boot = float(np.std(diffs, ddof=1)) if n_iter > 1 else 0.0
    var_strat = (w_wk ** 2) * (va_wk + vb_wk) + (w_we ** 2) * (va_we + vb_we)
    se = max(se_boot, float(np.sqrt(max(0.0, var_strat))))
    df = float(max(2, (ka_wk + kb_wk - 2) + (ka_we + kb_we - 2)))
    if se > 0 and np.isfinite(se):
        p_val = float(2.0 * stats.t.sf(abs(diff) / se, df=df))
    else:
        p_val = 1.0 if diff == 0.0 else 0.0

    return {
        "diff": diff, "ci_lo": lo, "ci_hi": hi, "p_value": p_val, "se": se,
        "block_bootstrap": True, "method": "day_cluster_stratified",
        "n_blocks_a": int(len(ua)), "n_blocks_b": int(len(ub)),
    }


def bootstrap_mean_diff_test(
    a: np.ndarray,
    b: np.ndarray,
    n_iter: int = 2000,
    seed: int = 7,
    alpha: float = 0.05,
    blocks_a: np.ndarray | Sequence | pd.Series | None = None,
    blocks_b: np.ndarray | Sequence | pd.Series | None = None,
) -> dict:
    """Difference in means with Day-Clustered Block Bootstrap CI & cluster-robust p-value.

    When ``blocks_a`` / ``blocks_b`` (e.g. NY ``service_date`` or epoch timestamps) provide
    at least 3 unique clusters per group, resamples whole clusters with replacement (stratified
    by weekday vs weekend when both calendar types have >= 2 clusters per group) so within-day
    autocorrelation does not understate SE. Gracefully falls back to circular moving-block
    bootstrap (<3 days, n>=8) or IID bootstrap (no blocks or tiny synthetic arrays).
    """
    a_raw = np.asarray(a, float)
    b_raw = np.asarray(b, float)
    ma = np.isfinite(a_raw)
    mb = np.isfinite(b_raw)
    a_fin = a_raw[ma]
    b_fin = b_raw[mb]
    if a_fin.size == 0 or b_fin.size == 0:
        return {
            "diff": float("nan"), "ci_lo": float("nan"), "ci_hi": float("nan"),
            "p_value": float("nan"), "se": float("nan"), "block_bootstrap": False,
            "method": "empty", "n_blocks_a": None, "n_blocks_b": None,
        }
    ba = _normalize_blocks(blocks_a, len(a_raw))
    bb = _normalize_blocks(blocks_b, len(b_raw))
    ba = ba[ma] if ba is not None else None
    bb = bb[mb] if bb is not None else None

    rng = np.random.default_rng(seed)
    strat = _try_daytype_stratified_bootstrap(a_fin, b_fin, ba, bb, n_iter, alpha, rng)
    if strat is not None:
        return strat

    means_a, va, dfa, meth_a, ka = _resample_side(a_fin, ba, n_iter, rng)
    means_b, vb, dfb, meth_b, kb = _resample_side(b_fin, bb, n_iter, rng)
    diffs = means_a - means_b
    diff = float(a_fin.mean() - b_fin.mean())
    lo = float(np.quantile(diffs, alpha / 2))
    hi = float(np.quantile(diffs, 1 - alpha / 2))

    used_block = (meth_a != "iid") or (meth_b != "iid")
    se_boot = float(np.std(diffs, ddof=1)) if n_iter > 1 else 0.0
    se_analytic = float(np.sqrt(max(0.0, va + vb)))
    se = max(se_boot, se_analytic) if used_block else se_boot

    # Null-hypothesis pooled cluster degrees of freedom (K_a + K_b - 2): exact under H0 equal
    # variances without collapsing df in half when H1 has zero baseline variance.
    df = max(1.0, float(dfa + dfb))

    if se > 0 and np.isfinite(se):
        p_val = float(2.0 * stats.t.sf(abs(diff) / se, df=df))
    else:
        p_val = 1.0 if diff == 0.0 else 0.0

    return {
        "diff": diff,
        "ci_lo": lo,
        "ci_hi": hi,
        "p_value": p_val,
        "se": se,
        "block_bootstrap": used_block,
        "method": meth_a if meth_a == meth_b else f"{meth_a}/{meth_b}",
        "n_blocks_a": ka,
        "n_blocks_b": kb,
    }


def bootstrap_mean_diff(
    a: np.ndarray,
    b: np.ndarray,
    n_iter: int = 2000,
    seed: int = 7,
    alpha: float = 0.05,
    blocks_a: np.ndarray | Sequence | pd.Series | None = None,
    blocks_b: np.ndarray | Sequence | pd.Series | None = None,
) -> tuple[float, float, float]:
    res = bootstrap_mean_diff_test(a, b, n_iter=n_iter, seed=seed, alpha=alpha,
                                   blocks_a=blocks_a, blocks_b=blocks_b)
    return res["diff"], res["ci_lo"], res["ci_hi"]


def cliffs_delta(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, float); b = np.asarray(b, float)
    a = a[np.isfinite(a)]; b = b[np.isfinite(b)]
    if a.size == 0 or b.size == 0:
        return float("nan")
    # Vectorised for moderate sizes; subsample very large inputs.
    if a.size * b.size > 4_000_000:
        rng = np.random.default_rng(1)
        a = rng.choice(a, min(a.size, 2000), replace=False)
        b = rng.choice(b, min(b.size, 2000), replace=False)
    gt = (a[:, None] > b[None, :]).mean()
    lt = (a[:, None] < b[None, :]).mean()
    return float(gt - lt)


def mann_whitney_p(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, float); b = np.asarray(b, float)
    a = a[np.isfinite(a)]; b = b[np.isfinite(b)]
    if a.size < 2 or b.size < 2:
        return float("nan")
    if np.all(a == a[0]) and np.all(b == b[0]) and a[0] == b[0]:
        return 1.0
    return float(stats.mannwhitneyu(a, b, alternative="two-sided").pvalue)


def compare_metric(
    metric: str,
    window: np.ndarray,
    baseline: np.ndarray,
    higher_is_worse: bool = True,
    defaults: config.AnalysisDefaults = config.DEFAULTS,
    min_effect: dict[str, float] | None = None,
    blocks_window: np.ndarray | Sequence | pd.Series | None = None,
    blocks_baseline: np.ndarray | Sequence | pd.Series | None = None,
) -> Comparison:
    w_raw = np.asarray(window, float); b_raw = np.asarray(baseline, float)
    mw = np.isfinite(w_raw); mb = np.isfinite(b_raw)
    w = w_raw[mw]; b = b_raw[mb]
    res = bootstrap_mean_diff_test(
        w_raw, b_raw, n_iter=defaults.bootstrap_iterations, alpha=defaults.alpha,
        blocks_a=blocks_window, blocks_b=blocks_baseline,
    )
    diff, lo, hi = res["diff"], res["ci_lo"], res["ci_hi"]
    used_block = bool(res["block_bootstrap"])
    p = res["p_value"] if used_block else mann_whitney_p(w, b)
    d = cliffs_delta(w, b)
    sig = bool(np.isfinite(lo) and np.isfinite(hi) and (lo > 0 or hi < 0) and (np.isnan(p) or p < defaults.alpha)
               and w.size >= defaults.min_samples and b.size >= defaults.min_samples)
    thresholds = min_effect if min_effect is not None else MIN_EFFECT
    material = bool(np.isfinite(diff) and abs(diff) >= thresholds.get(metric, 0.0))
    if not sig or not material or not np.isfinite(diff) or diff == 0:
        direction = "flat"
    else:
        direction = "worse" if (diff > 0) == higher_is_worse else "better"
    return Comparison(
        metric=metric,
        window_value=float(w.mean()) if w.size else float("nan"),
        baseline_value=float(b.mean()) if b.size else float("nan"),
        diff=diff, ci_lo=lo, ci_hi=hi,
        p_value=p, effect_size=d, n_window=int(w.size), n_baseline=int(b.size),
        significant=sig, direction=direction, material=material,
        block_bootstrap=used_block,
        n_blocks_window=res["n_blocks_a"],
        n_blocks_baseline=res["n_blocks_b"],
    )


@dataclass
class RiderImpact:
    """Extra time riders spend because of the issue, per day, in the hours considered.

    ``passenger_minutes_per_day`` = additional platform time (APT, from headway
    irregularity) + additional train time (ATT, from lateness), each multiplied
    by the riders exposed in that hour. Signed hourly deltas are summed across
    hours before clipping negative net impact to zero, preventing strictly
    positive bias under zero-mean noise.
    """
    riders_per_day_exposed: float
    extra_wait_min_per_rider: float
    passenger_minutes_per_day: float
    passenger_hours_per_day: float
    hours_considered: list[int]
    ridership_source: str
    apt_passenger_minutes_per_day: float = 0.0
    att_passenger_minutes_per_day: float = 0.0
    net_passenger_minutes_per_day: float = 0.0
    net_apt_passenger_minutes_per_day: float = 0.0
    net_att_passenger_minutes_per_day: float = 0.0

    def as_dict(self) -> dict:
        return asdict(self)


def rider_impact(window_profile: pd.DataFrame, baseline_profile: pd.DataFrame,
                 riders_per_hour: pd.DataFrame | None, hours: list[int] | None = None,
                 route_share: float = 1.0) -> RiderImpact:
    """Convert the APT & ATT change (window - baseline) per hour into passenger-minutes per day.

    Sums **signed** hourly deltas across the considered hours BEFORE clipping negative
    net impact to 0, eliminating strictly positive bias under zero-mean noise.
    """
    if window_profile.empty:
        return RiderImpact(0, 0, 0, 0, [], "none")
    hrs = hours or sorted(window_profile["hour"].unique().tolist())
    wp = window_profile[window_profile["hour"].isin(hrs)]
    bp = baseline_profile[baseline_profile["hour"].isin(hrs)] if not baseline_profile.empty else baseline_profile

    def delta_of(metric: str) -> pd.Series:
        w = wp.groupby("hour")[metric].mean()
        if bp.empty:
            return w.fillna(0.0)
        b = bp.groupby("hour")[metric].mean().reindex(w.index)
        return (w - b).fillna(0.0)

    d_apt = delta_of("apt_sec")
    d_att = delta_of("lateness_mean_sec")
    if riders_per_hour is not None and not riders_per_hour.empty:
        rph = riders_per_hour.groupby("hour")["riders_per_hour"].mean().reindex(d_apt.index).fillna(0) * route_share
        src = "hourly_ridership"
    else:
        rph = pd.Series(1000.0 * route_share, index=d_apt.index)  # conservative placeholder
        src = "placeholder_1000_per_hour"
    net_apt_min = float((d_apt / 60.0 * rph).sum())
    net_att_min = float((d_att / 60.0 * rph).sum())
    net_pax_min = net_apt_min + net_att_min
    apt_min = max(0.0, net_apt_min)
    att_min = max(0.0, net_att_min)
    pax_min = max(0.0, net_pax_min)
    riders = float(rph.sum())
    return RiderImpact(
        riders_per_day_exposed=riders,
        extra_wait_min_per_rider=float(pax_min / riders) if riders > 0 else 0.0,
        passenger_minutes_per_day=pax_min, passenger_hours_per_day=pax_min / 60.0,
        hours_considered=[int(h) for h in hrs], ridership_source=src,
        apt_passenger_minutes_per_day=apt_min, att_passenger_minutes_per_day=att_min,
        net_passenger_minutes_per_day=net_pax_min,
        net_apt_passenger_minutes_per_day=net_apt_min,
        net_att_passenger_minutes_per_day=net_att_min,
    )


def severity_score(comparisons: list[Comparison], impact: RiderImpact | None) -> tuple[float, dict]:
    """0-100 severity: 35% calibrated statistical confidence (-log10(q)/4), 25% effect size,
    40% practical magnitude (extra platform wait + extra lateness in minutes, saturating at
    3 min, scaled by rider exposure)."""
    if not comparisons:
        return 0.0, {}
    worse = [c for c in comparisons if c.direction == "worse"]
    q_vals = [
        (c.q_value if (c.q_value is not None and np.isfinite(c.q_value)) else c.p_value)
        for c in worse
    ]
    q_vals = [float(q) for q in q_vals if q is not None and np.isfinite(q)]
    if worse and q_vals:
        q_min = min(q_vals)
        conf = float(min(1.0, max(0.0, -np.log10(max(q_min, 1e-6)) / 4.0)))
    else:
        q_min = float("nan")
        conf = 0.0
    eff = max((min(abs(c.effect_size), 1.0) for c in worse if np.isfinite(c.effect_size)), default=0.0) if worse else 0.0
    apt = next((c for c in comparisons if c.metric == "apt_sec"), None)
    lat = next((c for c in comparisons if c.metric == "lateness_sec"), None)
    apt_min = max(apt.diff, 0) / 60.0 if apt and np.isfinite(apt.diff) else 0.0
    lat_min = max(lat.diff, 0) / 60.0 if lat and np.isfinite(lat.diff) else 0.0
    magnitude = min((apt_min + lat_min) / 3.0, 1.0)
    exposure = 1.0
    if impact and impact.riders_per_day_exposed > 0 and impact.ridership_source == "hourly_ridership":
        exposure = min(1.0, 0.5 + impact.riders_per_day_exposed / 40000.0)
    score = 100.0 * (0.35 * conf + 0.25 * eff + 0.40 * magnitude * exposure)
    parts = {"confidence": round(conf, 3), "effect": round(eff, 3),
             "magnitude": round(magnitude, 3), "exposure": round(exposure, 3)}
    if np.isfinite(q_min):
        parts["q_min"] = round(q_min, 6)
    return round(float(score), 1), parts


def severity_label(score: float) -> str:
    if score >= 70:
        return "critical"
    if score >= 45:
        return "high"
    if score >= 25:
        return "moderate"
    if score > 0:
        return "low"
    return "none"
