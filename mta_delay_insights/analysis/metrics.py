"""Station x line service-quality metrics.

For a stream of arrivals at one platform we compute, per (service date, hour):

* lateness against the schedule (median, p90, share >= threshold),
* headway regularity **per route** (a local and an express service that share a
  platform are not interchangeable, so their headways are measured separately):
  mean, coefficient of variation, bunching and gap shares,
* expected platform wait for a randomly arriving rider ``E[h^2] / (2 E[h])``
  and the *additional platform time* (APT) versus the scheduled wait, which is
  the MTA's own customer-facing measure,
* service delivered (observed trains / scheduled trains),
* prediction volatility (how far ETAs drifted while the train approached).

Every arrival is also flagged (``is_late``, ``is_gap``, ``is_bunched``,
``problem``) so the attribution lenses can reason about individual events.
The reference headway for the flags is the *scheduled headway of the matched
trip*, so schedule transitions (e.g. 6 -> 10 minute headways at 22:00) do not
register as gaps.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .. import config
from ..sources.gtfs_static import NY_TZ

PROFILE_COLUMNS = [
    "service_date", "hour", "n_actual", "n_sched", "service_delivered", "lateness_median_sec",
    "lateness_mean_sec", "lateness_p90_sec", "late_share", "headway_mean_sec", "headway_cv", "sched_headway_sec",
    "bunching_share", "gap_share", "max_gap_sec", "expected_wait_sec", "sched_expected_wait_sec",
    "apt_sec", "pred_drift_mean_sec", "problem_share", "bucket_start_ts",
]


def expected_wait(headways: pd.Series | np.ndarray) -> float:
    h = np.asarray(headways, dtype=float)
    h = h[np.isfinite(h) & (h > 0)]
    if h.size == 0:
        return float("nan")
    return float((h ** 2).sum() / (2.0 * h.sum()))


def local_hour(ts: pd.Series) -> pd.Series:
    return pd.to_datetime(ts, unit="s", utc=True).dt.tz_convert(NY_TZ).dt.hour


def flag_arrivals(arrivals: pd.DataFrame, sched_counts: pd.DataFrame | None = None,
                  defaults: config.AnalysisDefaults = config.DEFAULTS) -> pd.DataFrame:
    """Add per-route headway, headway ratio, leader info and problem flags to matched arrivals."""
    a = arrivals.sort_values("arrival_ts").copy()
    a["hour"] = local_hour(a["arrival_ts"])
    local = pd.to_datetime(a["arrival_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ)
    a["bucket_start_ts"] = local.dt.floor("h").map(lambda t: t.timestamp())
    if "service_date" not in a:
        a["service_date"] = pd.to_datetime(a["arrival_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.date
    a["route_id"] = a["route_id"].astype(str)
    # Headways are measured within a service day: the first train of the day has no headway
    # (the overnight gap is scheduled, not a service failure).
    a["headway_sec"] = a.groupby(["stop_id", "route_id", "service_date"])["arrival_ts"].diff()
    # Leader in the combined stream (any route): used by the merge lens.
    a["leader_route"] = a.groupby(["stop_id", "service_date"])["route_id"].shift(1)
    a["gap_to_leader_sec"] = a.groupby(["stop_id", "service_date"])["arrival_ts"].diff()
    if "sched_headway_sec" not in a:
        a["sched_headway_sec"] = np.nan
    fallback = a.groupby(["route_id", "hour"])["headway_sec"].transform("median")
    a["ref_headway_sec"] = a["sched_headway_sec"].astype(float).fillna(fallback)
    a["headway_ratio"] = a["headway_sec"] / a["ref_headway_sec"]
    a["is_late"] = a["lateness_sec"].fillna(0) >= defaults.late_threshold_sec
    a["is_gap"] = a["headway_ratio"].fillna(1.0) >= defaults.gap_ratio
    a["is_bunched"] = a["headway_ratio"].fillna(1.0) <= defaults.bunching_ratio
    a["problem"] = a["is_late"] | a["is_gap"]
    return a


def _route_sched_weight_map(
    flagged: pd.DataFrame,
    sched_counts: pd.DataFrame | None = None,
    route_sched: pd.DataFrame | None = None,
) -> pd.DataFrame | None:
    """Return per-(service_date, hour, route_id) scheduled count table if available."""
    src = route_sched
    if src is None and sched_counts is not None and not sched_counts.empty:
        if {"service_date", "hour", "route_id", "n_sched"} <= set(sched_counts.columns):
            src = sched_counts
    if src is not None and not src.empty and {"service_date", "hour", "route_id", "n_sched"} <= set(src.columns):
        rs = src[["service_date", "hour", "route_id", "n_sched"]].copy()
        rs["route_id"] = rs["route_id"].astype(str)
        rs["hour"] = rs["hour"].astype(int)
        rs = rs.groupby(["service_date", "hour", "route_id"], sort=False)["n_sched"].sum().reset_index()
        return rs.rename(columns={"n_sched": "_explicit_n_sched"})
    if "route_n_sched" in flagged.columns:
        rs = flagged.groupby(["service_date", "hour", "route_id"], sort=False)["route_n_sched"].median().reset_index()
        rs["route_id"] = rs["route_id"].astype(str)
        return rs.rename(columns={"route_n_sched": "_explicit_n_sched"})
    return None


def _attach_route_weights(
    agg: pd.DataFrame,
    flagged: pd.DataFrame,
    sched_counts: pd.DataFrame | None = None,
    route_sched: pd.DataFrame | None = None,
) -> pd.Series:
    """Scheduled service weight per (service_date, hour, route_id) to prevent Simpson's paradox.

    Priority: explicit per-route ``n_sched`` > inferred ``3600 / sched_headway_sec`` > observed ``n``.
    """
    a = agg.copy()
    a["route_id"] = a["route_id"].astype(str)
    w = pd.Series(np.nan, index=a.index, dtype=float)
    rs = _route_sched_weight_map(flagged, sched_counts=sched_counts, route_sched=route_sched)
    if rs is not None and not rs.empty:
        m = a[["service_date", "hour", "route_id"]].merge(rs, on=["service_date", "hour", "route_id"], how="left")
        exp = pd.to_numeric(m["_explicit_n_sched"], errors="coerce").to_numpy(dtype=float)
        w = pd.Series(np.where(np.isfinite(exp) & (exp > 0), exp, np.nan), index=a.index, dtype=float)
    if w.isna().any() and "sched_hw_med" in a.columns:
        shw = pd.to_numeric(a["sched_hw_med"], errors="coerce")
        inferred = np.where(np.isfinite(shw) & (shw > 0), 3600.0 / shw, np.nan)
        w = w.fillna(pd.Series(inferred, index=a.index, dtype=float))
    w = w.fillna(a["n"].astype(float))
    return w.clip(lower=1e-9)


def _route_bucket_stats(
    flagged: pd.DataFrame,
    sched_counts: pd.DataFrame | None = None,
    route_sched: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Per (service_date, hour, route) headway statistics, weighted by scheduled service per route."""
    keys = ["service_date", "hour", "route_id"]
    hw = flagged["headway_sec"]
    sched_hw = flagged["sched_headway_sec"].astype(float) if "sched_headway_sec" in flagged.columns else pd.Series(np.nan, index=flagged.index)
    tmp = flagged.assign(
        _hw=hw,
        _hw2=hw ** 2,
        _has=hw.notna().astype(int),
        _ref=flagged["ref_headway_sec"],
        _shw=sched_hw,
    )
    agg = tmp.groupby(keys, sort=False).agg(
        n=("_has", "size"),
        n_hw=("_has", "sum"),
        hw_sum=("_hw", "sum"),
        hw2_sum=("_hw2", "sum"),
        hw_mean=("_hw", "mean"),
        hw_std=("_hw", lambda x: x.std(ddof=0)),
        ref_med=("_ref", "median"),
        sched_hw_med=("_shw", "median"),
    ).reset_index()
    agg = agg[agg["n_hw"] > 0].copy()
    if agg.empty:
        return pd.DataFrame(columns=["service_date", "hour", "expected_wait_sec", "sched_expected_wait_sec", "headway_mean_sec", "headway_cv"])
    agg["ew"] = agg["hw2_sum"] / (2.0 * agg["hw_sum"])
    agg["cv"] = np.where((agg["n_hw"] > 1) & (agg["hw_mean"] > 0), agg["hw_std"] / agg["hw_mean"], 0.0)
    agg = agg[np.isfinite(agg["ew"]) & np.isfinite(agg["ref_med"])].copy()
    if agg.empty:
        return pd.DataFrame(columns=["service_date", "hour", "expected_wait_sec", "sched_expected_wait_sec", "headway_mean_sec", "headway_cv"])
    w = _attach_route_weights(agg, flagged, sched_counts=sched_counts, route_sched=route_sched)
    out = pd.DataFrame({
        "service_date": agg["service_date"], "hour": agg["hour"],
        "_w": w, "_ew": w * agg["ew"], "_sew": w * agg["ref_med"] / 2.0, "_hm": w * agg["hw_mean"], "_cv": w * agg["cv"],
    }).groupby(["service_date", "hour"], sort=False).sum().reset_index()
    out["expected_wait_sec"] = out["_ew"] / out["_w"]
    out["sched_expected_wait_sec"] = out["_sew"] / out["_w"]
    out["headway_mean_sec"] = out["_hm"] / out["_w"]
    out["headway_cv"] = out["_cv"] / out["_w"]
    return out[["service_date", "hour", "expected_wait_sec", "sched_expected_wait_sec", "headway_mean_sec", "headway_cv"]]


def _weighted_route_agg(ragg: pd.DataFrame, col: str) -> pd.Series:
    """Weighted average of ``col`` across routes within (service_date, hour) using ``_w``."""
    v = pd.to_numeric(ragg[col], errors="coerce")
    w = ragg["_w"].where(v.notna(), 0.0)
    num = (v.fillna(0.0) * w).groupby([ragg["service_date"], ragg["hour"]], sort=False).sum()
    den = w.groupby([ragg["service_date"], ragg["hour"]], sort=False).sum()
    return num / den.replace(0.0, np.nan)


def hourly_profile(flagged: pd.DataFrame, sched_counts: pd.DataFrame | None = None,
                   defaults: config.AnalysisDefaults = config.DEFAULTS,
                   route_sched: pd.DataFrame | None = None) -> pd.DataFrame:
    """Aggregate flagged arrivals into the per (service_date, hour) profile (vectorised).

    Multi-route platforms weight per-route expected wait, lateness, and problem shares by
    scheduled service weight (``n_sched`` when available, else ``3600 / sched_headway_sec``)
    so a route that cancels most of its trains cannot vanish from platform severity.
    """
    if flagged.empty:
        return pd.DataFrame(columns=PROFILE_COLUMNS)
    f = flagged
    if "pred_drift_sec" not in f:
        f = f.assign(pred_drift_sec=np.nan)
    if "bucket_start_ts" not in f:
        f = f.assign(bucket_start_ts=np.nan)
    if "sched_headway_sec" not in f:
        f = f.assign(sched_headway_sec=np.nan)
    keys = ["service_date", "hour"]
    rkeys = ["service_date", "hour", "route_id"]
    ragg = f.groupby(rkeys, sort=False).agg(
        n=("arrival_ts", "size"),
        lateness_median_sec=("lateness_sec", "median"),
        lateness_mean_sec=("lateness_sec", "mean"),
        lateness_p90_sec=("lateness_sec", lambda x: x.quantile(0.9) if x.notna().any() else np.nan),
        late_share=("is_late", "mean"),
        sched_headway_sec=("ref_headway_sec", "median"),
        sched_hw_med=("sched_headway_sec", "median"),
        bunching_share=("is_bunched", "mean"),
        gap_share=("is_gap", "mean"),
        max_gap_sec=("headway_sec", "max"),
        pred_drift_mean_sec=("pred_drift_sec", "mean"),
        problem_share=("problem", "mean"),
        bucket_start_ts=("bucket_start_ts", "min"),
    ).reset_index()
    ragg["_w"] = _attach_route_weights(ragg, f, sched_counts=sched_counts, route_sched=route_sched)

    base = ragg.groupby(keys, sort=False).agg(
        n_actual=("n", "sum"),
        max_gap_sec=("max_gap_sec", "max"),
        bucket_start_ts=("bucket_start_ts", "min"),
    )
    for col in ("lateness_median_sec", "lateness_mean_sec", "lateness_p90_sec", "late_share",
                "sched_headway_sec", "bunching_share", "gap_share", "pred_drift_mean_sec", "problem_share"):
        base[col] = _weighted_route_agg(ragg, col)
    prof = base.reset_index()

    prof = prof.merge(_route_bucket_stats(f, sched_counts=sched_counts, route_sched=route_sched), on=keys, how="left")
    if sched_counts is not None and not sched_counts.empty:
        if "route_id" in sched_counts.columns:
            sc_plat = sched_counts.groupby(keys, sort=False)["n_sched"].sum().reset_index()
        else:
            sc_plat = sched_counts[["service_date", "hour", "n_sched"]]
        prof = prof.merge(sc_plat, on=keys, how="left")
    elif route_sched is not None and not route_sched.empty and "n_sched" in route_sched.columns:
        sc_plat = route_sched.groupby(keys, sort=False)["n_sched"].sum().reset_index()
        prof = prof.merge(sc_plat, on=keys, how="left")
    else:
        prof["n_sched"] = np.nan
    prof["hour"] = prof["hour"].astype(int)
    prof["n_actual"] = prof["n_actual"].astype(int)
    prof["service_delivered"] = prof["n_actual"] / prof["n_sched"]
    prof["apt_sec"] = prof["expected_wait_sec"] - prof["sched_expected_wait_sec"]
    return prof[PROFILE_COLUMNS].sort_values(["service_date", "hour"]).reset_index(drop=True)


def merge_intervals(intervals: list[tuple[float, float]] | None) -> list[tuple[float, float]]:
    """Merge overlapping or touching ``(start, end)`` spans into sorted disjoint intervals."""
    if not intervals:
        return []
    out: list[tuple[float, float]] = []
    for a, b in sorted((float(a), float(b)) for a, b in intervals if b > a):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def apply_coverage(prof: pd.DataFrame, intervals: list[tuple[float, float]] | None, min_fraction: float = 0.5) -> pd.DataFrame:
    """Scale scheduled counts by the share of each hour that was actually observed.

    Chunked collection (e.g. hourly jobs polling for 50 minutes) sees only part of
    each hour; without this, service_delivered under-counts and every partial hour
    looks like missing trains. Overlapping intervals (e.g. multiple feeds polled in
    parallel) are merged first so one partial window is never double-counted.
    Buckets covered less than ``min_fraction`` get NaN.
    """
    if prof.empty or not intervals:
        return prof
    iv = merge_intervals(intervals)
    if not iv:
        return prof
    frac = []
    for start in prof["bucket_start_ts"]:
        if start is None or not np.isfinite(start):
            frac.append(1.0)
            continue
        end = start + 3600.0
        cov = sum(max(0.0, min(end, b) - max(start, a)) for a, b in iv)
        frac.append(min(1.0, cov / 3600.0))
    out = prof.copy()
    out["coverage_fraction"] = frac
    eff = out["n_sched"] * out["coverage_fraction"]
    out["service_delivered"] = np.where(out["coverage_fraction"] >= min_fraction, out["n_actual"] / eff.replace(0, np.nan), np.nan)
    return out


def summarize_profile(prof: pd.DataFrame) -> dict:
    """Sample-weighted headline numbers for a set of profile rows.

    Uses coverage-adjusted expected scheduled trains ``(n_sched * coverage_fraction).sum()``
    when ``coverage_fraction`` is present, eliminating downward bias on partial-hour polls.
    """
    if prof.empty:
        return {}
    w = prof["n_actual"].astype(float)

    def wmean(col):
        v = prof[col].astype(float)
        m = v.notna() & w.notna()
        return float((v[m] * w[m]).sum() / w[m].sum()) if w[m].sum() > 0 else float("nan")

    n_sched = pd.to_numeric(prof["n_sched"], errors="coerce") if "n_sched" in prof.columns else pd.Series(np.nan, index=prof.index)
    if "coverage_fraction" in prof.columns:
        cov = pd.to_numeric(prof["coverage_fraction"], errors="coerce")
        valid = n_sched.notna() & cov.notna() & (cov > 0)
        if "service_delivered" in prof.columns and prof["service_delivered"].notna().any():
            valid = valid & prof["service_delivered"].notna()
        eff_sched = float((n_sched[valid] * cov[valid]).sum())
        obs_act = float(w[valid].sum())
        service_delivered = float(obs_act / eff_sched) if eff_sched > 0 else float("nan")
    else:
        valid = n_sched.notna() & (n_sched > 0)
        tot_sched = float(n_sched[valid].sum())
        service_delivered = float(w[valid].sum() / tot_sched) if tot_sched > 0 else float("nan")

    return {
        "arrivals": int(w.sum()),
        "service_delivered": service_delivered,
        "late_share": wmean("late_share"),
        "lateness_median_sec": wmean("lateness_median_sec"),
        "lateness_mean_sec": wmean("lateness_mean_sec"),
        "gap_share": wmean("gap_share"),
        "bunching_share": wmean("bunching_share"),
        "headway_cv": wmean("headway_cv"),
        "sched_headway_sec": wmean("sched_headway_sec"),
        "expected_wait_sec": wmean("expected_wait_sec"),
        "apt_sec": wmean("apt_sec"),
        "problem_share": wmean("problem_share"),
        "pred_drift_mean_sec": wmean("pred_drift_mean_sec"),
    }
