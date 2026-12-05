"""Can the feed see a delay before the MTA posts it? Slowdown episodes from the arrivals (consecutive trains losing
time on the same segment, as realtime/incidents.py watches for), matched to the delay alerts that followed, or
did not: how often an alert follows such a slowdown and how soon, how often a slowdown leads nowhere, and how often
an alert had a visible slowdown ahead of it. The tables feed the pre-warning in realtime/delay_service.py and the
app's DelayModel.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from ..realtime.client_model import BAND_NAMES, band_at, band_of_hour
from ..sources.gtfs_static import NY_TZ
from .metrics import merge_intervals

BIN_SEC = 300
WINDOW_SEC = 1200
MIN_TRAINS = 2
MIN_LOSS_SEC = 120.0
MIN_SHARE = 0.6
LOSS_BINS = [(120, 180, "2-3 min"), (180, 300, "3-5 min"), (300, 1e9, "5 min+")]
SHRINK_K = 20.0

# Standardized-residual Page CUSUM & multi-signal fusion defaults
MIN_SIGMA_SEC = 30.0
PRIOR_SIGMA_SEC = 40.0
CUSUM_DRIFT_K = 0.75
CUSUM_THRESHOLD_H = 4.0
Z_TRAIN_THRESHOLD = 1.5
HOLD_MIN_SEC = 120.0
OPEN_HEADWAY_RATIO_MIN = 1.5


def _bands_for_ts(ts: pd.Series | np.ndarray) -> np.ndarray:
    """Vectorized NY time-band lookup matching ``band_at``."""
    arr = np.asarray(ts, dtype=float)
    if arr.size == 0:
        return np.array([], dtype=object)
    loc = pd.to_datetime(arr, unit="s", utc=True).tz_convert(NY_TZ)
    hrs = loc.hour.to_numpy(dtype=int)
    wds = loc.dayofweek.to_numpy(dtype=int)
    idx = np.where(
        wds >= 5,
        np.where((hrs >= 7) & (hrs <= 21), 5, 6),
        np.where(hrs < 6, 0, np.where(hrs <= 9, 1, np.where(hrs <= 15, 2, np.where(hrs <= 19, 3, 4)))),
    )
    names = np.asarray(BAND_NAMES, dtype=object)
    return names[idx]


def _clean_track_val(v) -> str | None:
    if v is None or (isinstance(v, (float, np.floating)) and np.isnan(v)) or pd.isna(v):
        return None
    s = str(v).strip()
    return None if (not s or s.lower() in ("nan", "none")) else s


def segment_losses(matched: pd.DataFrame) -> pd.DataFrame:
    """Per train and stop, the time lost since the previous stop: lateness here less lateness there."""
    base_cols = ["route_id", "direction", "prev_stop", "stop_id", "arrival_ts", "delta", "trip_key", "band"]
    if matched is None or matched.empty:
        return pd.DataFrame(columns=base_cols)
    m = matched.dropna(subset=["lateness_sec"]).copy()
    m = m[(m["lateness_sec"] > -600) & (m["lateness_sec"] < 7200)]
    if m.empty:
        return pd.DataFrame(columns=base_cols)
    m = m.sort_values(["trip_key", "arrival_ts"])
    g = m.groupby("trip_key")
    m["prev_stop"] = g["stop_id"].shift(1)
    m["prev_lat"] = g["lateness_sec"].shift(1)
    m["prev_ts"] = g["arrival_ts"].shift(1)
    m = m.dropna(subset=["prev_stop"])
    m = m[(m["arrival_ts"] - m["prev_ts"] > 0) & (m["arrival_ts"] - m["prev_ts"] < 1800)]
    m["delta"] = m["lateness_sec"] - m["prev_lat"]
    m["route_id"] = m["route_id"].astype(str)
    m["band"] = _bands_for_ts(m["arrival_ts"].to_numpy(dtype=float))
    cols = list(base_cols)
    for extra in ("actual_track", "sched_headway_sec"):
        if extra in m.columns:
            cols.append(extra)
    return m[cols].reset_index(drop=True)


def fit_segment_baselines(
    losses: pd.DataFrame,
    min_n: int = 10,
    min_sigma_sec: float = MIN_SIGMA_SEC,
    prior_sigma_sec: float = PRIOR_SIGMA_SEC,
) -> dict:
    """Robust per-(segment x hour-band) baseline ``(mu, sigma)`` via median and 1.4826 * MAD.

    Falls back hierarchically: ``(route, dir, prev, stop, band)`` -> ``(route, dir, prev, stop)``
    -> ``(route, band)`` -> global prior ``(0.0, prior_sigma_sec)``. Every sigma is floored at
    ``min_sigma_sec`` (30s) so zero-jitter segments never blow up z-scores.
    """
    out: dict = {"by_seg_band": {}, "by_seg": {}, "by_route_band": {}, "prior": (0.0, float(max(prior_sigma_sec, min_sigma_sec)))}
    if losses is None or losses.empty:
        return out
    df = losses.copy()
    if "band" not in df.columns:
        df["band"] = _bands_for_ts(df["arrival_ts"].to_numpy(dtype=float))

    def _rob(vals: np.ndarray) -> tuple[float, float]:
        med = float(np.median(vals))
        mad = float(np.median(np.abs(vals - med)))
        sig = max(1.4826 * mad, float(min_sigma_sec))
        return med, sig

    for key, g in df.groupby(["route_id", "direction", "prev_stop", "stop_id", "band"], sort=False):
        if len(g) >= min_n:
            out["by_seg_band"][key] = _rob(g["delta"].to_numpy(dtype=float))
    for key, g in df.groupby(["route_id", "direction", "prev_stop", "stop_id"], sort=False):
        if len(g) >= min_n:
            out["by_seg"][key] = _rob(g["delta"].to_numpy(dtype=float))
    for key, g in df.groupby(["route_id", "band"], sort=False):
        if len(g) >= min_n:
            out["by_route_band"][key] = _rob(g["delta"].to_numpy(dtype=float))
    return out


def lookup_segment_baseline(
    baselines: dict | None,
    route: str,
    direction: str,
    prev_stop: str,
    stop_id: str,
    band: str,
    min_sigma_sec: float = MIN_SIGMA_SEC,
    prior_sigma_sec: float = PRIOR_SIGMA_SEC,
) -> tuple[float, float]:
    """Hierarchical lookup of ``(mu, max(sigma, min_sigma_sec))``."""
    if not baselines:
        return 0.0, float(max(prior_sigma_sec, min_sigma_sec))
    sb = baselines.get("by_seg_band") or {}
    seg = baselines.get("by_seg") or {}
    rb = baselines.get("by_route_band") or {}
    prior = baselines.get("prior") or (0.0, float(max(prior_sigma_sec, min_sigma_sec)))
    r = str(route)
    hit = sb.get((r, direction, prev_stop, stop_id, band))
    if hit is None:
        hit = seg.get((r, direction, prev_stop, stop_id))
    if hit is None:
        hit = rb.get((r, band))
    if hit is None:
        hit = prior
    return float(hit[0]), float(max(hit[1], min_sigma_sec))


def standardize_losses(
    losses: pd.DataFrame,
    baselines: dict | None = None,
    min_sigma_sec: float = MIN_SIGMA_SEC,
    prior_sigma_sec: float = PRIOR_SIGMA_SEC,
    min_history_hours: float = 6.0,
    min_history_n: int = 20,
) -> pd.DataFrame:
    """Compute segment x hour-band standardized residual z-scores ``(delta - mu) / max(sigma, 30s)``.

    When ``baselines`` is omitted, self-fits robust baselines ONLY on segments with at least
    ``min_history_hours`` of span and ``min_history_n`` observations so a short live slice
    never absorbs an active incident into its own baseline.
    """
    if losses is None or losses.empty:
        out = pd.DataFrame(columns=list(losses.columns) + ["band", "baseline_mu", "baseline_sigma", "z_score"] if losses is not None else [])
        return out
    df = losses.copy()
    if "band" not in df.columns:
        df["band"] = _bands_for_ts(df["arrival_ts"].to_numpy(dtype=float))
    base = baselines
    if base is None:
        span = float(df["arrival_ts"].max() - df["arrival_ts"].min()) if len(df) else 0.0
        if span >= min_history_hours * 3600.0 and len(df) >= min_history_n:
            # Keep only segments with sufficient history for self-fitting
            seg_cols = ["route_id", "direction", "prev_stop", "stop_id"]
            seg_span = df.groupby(seg_cols)["arrival_ts"].transform(lambda x: x.max() - x.min())
            seg_n = df.groupby(seg_cols)["arrival_ts"].transform("size")
            hist = df[(seg_span >= min_history_hours * 3600.0) & (seg_n >= min_history_n)]
            base = fit_segment_baselines(hist, min_n=10, min_sigma_sec=min_sigma_sec, prior_sigma_sec=prior_sigma_sec)
        else:
            base = {"by_seg_band": {}, "by_seg": {}, "by_route_band": {}, "prior": (0.0, float(max(prior_sigma_sec, min_sigma_sec)))}

    mus = np.empty(len(df), dtype=float)
    sigs = np.empty(len(df), dtype=float)
    for i, (r, d, p, s, b) in enumerate(zip(df["route_id"], df["direction"], df["prev_stop"], df["stop_id"], df["band"])):
        mu, sig = lookup_segment_baseline(base, r, d, p, s, b, min_sigma_sec=min_sigma_sec, prior_sigma_sec=prior_sigma_sec)
        mus[i] = mu
        sigs[i] = sig
    df["baseline_mu"] = mus
    df["baseline_sigma"] = sigs
    df["z_score"] = (df["delta"].to_numpy(dtype=float) - mus) / np.maximum(sigs, float(min_sigma_sec))
    return df


def page_cusum(
    z: np.ndarray,
    ts: np.ndarray | None = None,
    k_drift: float = CUSUM_DRIFT_K,
    reset_gap_sec: float = WINDOW_SEC * 1.5,
) -> tuple[np.ndarray, np.ndarray]:
    """Two-sided Page CUSUM detector on standardized residuals ``z``.

    Upper (slowdown): ``S+_t = max(0, S+_{t-1} + z_t - k_drift)``
    Lower (recovery): ``S-_t = max(0, S-_{t-1} - z_t - k_drift)``
    Resets across service gaps larger than ``reset_gap_sec``.
    """
    z_arr = np.asarray(z, dtype=float)
    n = z_arr.size
    s_pos = np.zeros(n, dtype=float)
    s_neg = np.zeros(n, dtype=float)
    if n == 0:
        return s_pos, s_neg
    ts_arr = np.asarray(ts, dtype=float) if ts is not None else None
    sp = 0.0
    sn = 0.0
    for i in range(n):
        if i > 0 and ts_arr is not None and (ts_arr[i] - ts_arr[i - 1]) > reset_gap_sec:
            sp = 0.0
            sn = 0.0
        zi = z_arr[i]
        if not np.isfinite(zi):
            sp = 0.0
            sn = 0.0
        else:
            sp = max(0.0, sp + zi - k_drift)
            sn = max(0.0, sn - zi - k_drift)
        s_pos[i] = sp
        s_neg[i] = sn
    return s_pos, s_neg


def slowdown_episodes(
    losses: pd.DataFrame,
    window_sec: float = WINDOW_SEC,
    min_trains: int = MIN_TRAINS,
    min_loss_sec: float = MIN_LOSS_SEC,
    min_share: float = MIN_SHARE,
    bin_sec: int = BIN_SEC,
    baselines: dict | None = None,
    k_drift: float = CUSUM_DRIFT_K,
    h_threshold: float = CUSUM_THRESHOLD_H,
    z_train: float = Z_TRAIN_THRESHOLD,
    holds: pd.DataFrame | None = None,
    open_headways: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Maximal runs of five-minute bins on one segment detected via standardized segment x hour-band
    residual z-scores and 2-sided Page CUSUM, fused with optional live holds, open headway ratios,
    and cross-route corroboration on the same physical track."""
    cols = [
        "route_id", "direction", "from_stop", "to_stop", "start_ts", "end_ts", "onset_ts",
        "n_bins", "peak_loss_sec", "peak_n_slow", "peak_n", "band",
        "peak_z", "cusum_z", "cusum_neg", "fused_score", "corroborated_routes", "has_hold", "open_headway_ratio",
    ]
    if losses is None or losses.empty:
        return pd.DataFrame(columns=cols)

    df = standardize_losses(losses, baselines=baselines)
    df = df.sort_values(["route_id", "direction", "prev_stop", "stop_id", "arrival_ts"]).reset_index(drop=True)
    has_track_col = "actual_track" in df.columns
    if has_track_col:
        df["_trk"] = [_clean_track_val(v) for v in df["actual_track"]]
    else:
        df["_trk"] = None

    # Pre-compute 2-sided Page CUSUM per segment and track-level slow events for cross-route corroboration
    seg_data: list[tuple[tuple, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
    # track_slow_events[(prev, stop, trk)] -> list of (ts, route_id)
    track_slow_events: dict[tuple[str, str, str], list[tuple[float, str]]] = {}

    for seg_key, g in df.groupby(["route_id", "direction", "prev_stop", "stop_id"], sort=False):
        if len(g) < min_trains and (holds is None or holds.empty):
            continue
        ts = g["arrival_ts"].to_numpy(dtype=float)
        delta = g["delta"].to_numpy(dtype=float)
        z = g["z_score"].to_numpy(dtype=float)
        trks = g["_trk"].to_numpy(dtype=object)
        s_pos, s_neg = page_cusum(z, ts, k_drift=k_drift, reset_gap_sec=window_sec * 1.5)
        seg_data.append((seg_key, ts, delta, z, s_pos, s_neg, trks, g["band"].to_numpy(dtype=object)))
        route, _, prev, stop = seg_key
        elev = (s_pos >= 2.0) | (z >= z_train)
        if elev.any():
            for ti, trk_i in zip(ts[elev], trks[elev]):
                if trk_i is not None:
                    track_slow_events.setdefault((prev, stop, trk_i), []).append((float(ti), str(route)))

    # Index optional live holds by (route_id, stop_id) -> sorted (ts, dwell_sec)
    holds_by_rs: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}
    if holds is not None and not holds.empty:
        h_ts_col = "stopped_from_ts" if "stopped_from_ts" in holds.columns else ("arrival_ts" if "arrival_ts" in holds.columns else "ts")
        h_dur_col = "dwell_sec" if "dwell_sec" in holds.columns else "hold_sec"
        if h_ts_col in holds.columns and h_dur_col in holds.columns and "route_id" in holds.columns and "stop_id" in holds.columns:
            hf = holds[pd.to_numeric(holds[h_dur_col], errors="coerce") >= HOLD_MIN_SEC].copy()
            for (r, s), gh in hf.groupby(["route_id", "stop_id"], sort=False):
                order = np.argsort(gh[h_ts_col].to_numpy(dtype=float))
                holds_by_rs[(str(r), str(s))] = (gh[h_ts_col].to_numpy(dtype=float)[order],
                                                 pd.to_numeric(gh[h_dur_col], errors="coerce").to_numpy(dtype=float)[order])

    # Index optional open headway ratios by (route_id, stop_id) -> sorted (ts, ratio)
    hw_by_rs: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}
    if open_headways is not None and not open_headways.empty:
        if {"route_id", "stop_id", "ts", "open_headway_ratio"} <= set(open_headways.columns):
            for (r, s), ghw in open_headways.groupby(["route_id", "stop_id"], sort=False):
                order = np.argsort(ghw["ts"].to_numpy(dtype=float))
                hw_by_rs[(str(r), str(s))] = (ghw["ts"].to_numpy(dtype=float)[order],
                                              pd.to_numeric(ghw["open_headway_ratio"], errors="coerce").to_numpy(dtype=float)[order])

    rows = []
    for (route, direction, prev, stop), ts, delta, z, s_pos, s_neg, trks, _ in seg_data:
        slow = (z >= z_train) & (delta > 0.0)
        has_any_hold = ((str(route), prev) in holds_by_rs) or ((str(route), stop) in holds_by_rs)
        if slow.sum() < min_trains and not (has_any_hold and slow.sum() >= 1):
            continue
        if s_pos.max() < h_threshold * 0.5 and not has_any_hold:
            continue

        cum_slow = np.concatenate([[0], np.cumsum(slow)])
        cum_delta_slow = np.concatenate([[0.0], np.cumsum(np.where(slow, delta, 0.0))])
        t0 = np.floor(ts[0] / bin_sec) * bin_sec + bin_sec
        edges = np.arange(t0, ts[-1] + bin_sec, bin_sec)
        if edges.size == 0:
            continue
        hi = np.searchsorted(ts, edges, side="right")
        lo = np.searchsorted(ts, edges - window_sec, side="right")
        n = hi - lo
        ns = cum_slow[hi] - cum_slow[lo]

        n_edges = len(edges)
        cusum_bin = np.zeros(n_edges, dtype=float)
        cusum_neg_bin = np.zeros(n_edges, dtype=float)
        peak_z_bin = np.zeros(n_edges, dtype=float)
        fused_bin = np.zeros(n_edges, dtype=float)
        hold_flag_bin = np.zeros(n_edges, dtype=bool)
        hw_ratio_bin = np.full(n_edges, np.nan, dtype=float)
        corrob_bin: list[list[str]] = [[] for _ in range(n_edges)]

        # Pre-gather same-track other-route slow timestamps for tracks present on this segment
        seg_tracks = {t for t in trks if t is not None}
        other_track_ts: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        for trk_i in seg_tracks:
            ev_list = [(ti, ri) for ti, ri in track_slow_events.get((prev, stop, trk_i), []) if ri != str(route)]
            if ev_list:
                ev_list.sort(key=lambda x: x[0])
                other_track_ts[trk_i] = (np.array([x[0] for x in ev_list], dtype=float),
                                         np.array([x[1] for x in ev_list], dtype=object))

        for k in range(n_edges):
            if hi[k] <= lo[k]:
                continue
            l_i, h_i = int(lo[k]), int(hi[k])
            cp = float(np.max(s_pos[l_i:h_i]))
            cn = float(np.max(s_neg[l_i:h_i]))
            pz = float(np.max(z[l_i:h_i]))
            cusum_bin[k] = cp
            cusum_neg_bin[k] = cn
            peak_z_bin[k] = pz

            z_hold = 0.0
            for st_chk in (prev, stop):
                hb = holds_by_rs.get((str(route), st_chk))
                if hb is not None:
                    hts, hdur = hb
                    j0 = np.searchsorted(hts, edges[k] - window_sec, side="right")
                    j1 = np.searchsorted(hts, edges[k], side="right")
                    if j1 > j0:
                        mh = float(np.max(hdur[j0:j1]))
                        if mh >= HOLD_MIN_SEC:
                            hold_flag_bin[k] = True
                            z_hold = max(z_hold, min(6.0, max(0.0, (mh - 90.0) / 45.0)))

            z_hw = 0.0
            hwb = hw_by_rs.get((str(route), stop))
            if hwb is not None:
                wts, wrat = hwb
                j0 = np.searchsorted(wts, edges[k] - window_sec, side="right")
                j1 = np.searchsorted(wts, edges[k], side="right")
                if j1 > j0:
                    mr = float(np.max(wrat[j0:j1]))
                    hw_ratio_bin[k] = mr
                    if mr >= OPEN_HEADWAY_RATIO_MIN:
                        z_hw = min(5.0, (mr - OPEN_HEADWAY_RATIO_MIN) * 2.0)

            cor_routes: set[str] = set()
            if other_track_ts:
                win_trks = {t for t in trks[l_i:h_i] if t is not None}
                for trk_i in win_trks:
                    ot = other_track_ts.get(trk_i)
                    if ot is None:
                        continue
                    ots, orts = ot
                    j0 = np.searchsorted(ots, edges[k] - window_sec, side="right")
                    j1 = np.searchsorted(ots, edges[k], side="right")
                    if j1 > j0:
                        cor_routes.update(str(x) for x in orts[j0:j1])
            z_cor = 1.5 if cor_routes else 0.0
            corrob_bin[k] = sorted(cor_routes)
            fused_bin[k] = cp + 0.5 * z_hold + 0.5 * z_hw + z_cor

        std_trig = (n >= min_trains) & (ns >= min_trains) & (ns / np.maximum(n, 1) >= min_share) & (fused_bin >= h_threshold)
        early_hold_trig = hold_flag_bin & (ns >= 1) & (fused_bin >= h_threshold)
        hold = std_trig | early_hold_trig

        i = 0
        while i < n_edges:
            if not hold[i]:
                i += 1
                continue
            j = i
            gap = 0
            while j + 1 < n_edges and (hold[j + 1] or gap < 1):
                gap = 0 if hold[j + 1] else gap + 1
                j += 1
            while not hold[j]:
                j -= 1
            seg = slice(i, j + 1)
            mean_loss = np.where(ns[seg] > 0, (cum_delta_slow[hi[seg]] - cum_delta_slow[lo[seg]]) / np.maximum(ns[seg], 1), 0.0)
            k_rel = int(np.argmax(fused_bin[seg]))
            k_abs = i + k_rel
            onset = ts[lo[i]:hi[i]][slow[lo[i]:hi[i]]]
            all_cor = sorted({r for c_idx in range(i, j + 1) for r in corrob_bin[c_idx]})
            hw_vals = hw_ratio_bin[seg]
            max_hw = float(np.nanmax(hw_vals)) if np.isfinite(hw_vals).any() else float("nan")
            rows.append({
                "route_id": str(route), "direction": direction, "from_stop": prev, "to_stop": stop,
                "start_ts": float(edges[i]), "end_ts": float(edges[j]),
                "onset_ts": float(onset.min()) if onset.size else float(edges[i]),
                "n_bins": int(j - i + 1),
                "peak_loss_sec": float(np.max(mean_loss)) if mean_loss.size else 0.0,
                "peak_n_slow": int(ns[k_abs]), "peak_n": int(n[k_abs]),
                "band": band_at(float(edges[i])),
                "peak_z": float(np.max(peak_z_bin[seg])),
                "cusum_z": float(np.max(cusum_bin[seg])),
                "cusum_neg": float(np.max(cusum_neg_bin[seg])),
                "fused_score": float(np.max(fused_bin[seg])),
                "corroborated_routes": all_cor,
                "has_hold": bool(np.any(hold_flag_bin[seg])),
                "open_headway_ratio": max_hw,
            })
            i = j + 1
    return pd.DataFrame(rows, columns=cols)


def label_episodes(episodes: pd.DataFrame, events: pd.DataFrame, horizon_min: float = 90.0) -> pd.DataFrame:
    """Each episode with: whether a delay alert on its line was already posted at its start (`covered`), the first
    alert on the line posted within `horizon_min` after it, the lead in minutes, and whether that came within 30
    and 60 minutes."""
    ep = episodes.copy()
    ev = events[events["routes"].map(len) > 0]
    by_route: dict[str, list[tuple[float, float, str]]] = {}
    for r in ev.itertuples(index=False):
        for route in r.routes:
            by_route.setdefault(str(route), []).append((float(r.start_ts), float(r.end_ts), r.event_id))
    covered, follow_id, lead = [], [], []
    for e in ep.itertuples(index=False):
        al = by_route.get(str(e.route_id), [])
        cov = any(s <= e.start_ts <= en for s, en, _ in al)
        later = sorted((s, i) for s, en, i in al if e.start_ts < s <= e.start_ts + horizon_min * 60)
        covered.append(cov)
        follow_id.append(later[0][1] if later else None)
        lead.append((later[0][0] - e.start_ts) / 60 if later else np.nan)
    ep["covered"] = covered
    ep["alert_id"] = follow_id
    ep["lead_min"] = lead
    ep["alert_within_30"] = ep["lead_min"] <= 30
    ep["alert_within_60"] = ep["lead_min"] <= 60
    return ep


def alert_leads(events: pd.DataFrame, episodes: pd.DataFrame, before_min: float = 60.0, after_min: float = 10.0) -> pd.DataFrame:
    """Each delay alert with the slowdown on its lines nearest before it (up to `before_min` before, or
    `after_min` after): the feed's lead on the alert, when it had one."""
    rows = []
    by_route = {r: g for r, g in episodes.groupby("route_id")} if not episodes.empty else {}
    for ev in events.itertuples(index=False):
        best = None
        for route in ev.routes:
            g = by_route.get(str(route))
            if g is None:
                continue
            w = g[(g["onset_ts"] >= ev.start_ts - before_min * 60) & (g["onset_ts"] <= ev.start_ts + after_min * 60)]
            if len(w):
                s = float(w["onset_ts"].max()) if (w["onset_ts"] <= ev.start_ts).any() else float(w["onset_ts"].min())
                if (w["onset_ts"] <= ev.start_ts).any():
                    s = float(w.loc[w["onset_ts"] <= ev.start_ts, "onset_ts"].max())
                if best is None or abs(ev.start_ts - s) < abs(ev.start_ts - best):
                    best = s
        rows.append({"event_id": ev.event_id, "cause": ev.cause, "routes": ev.routes, "start_ts": ev.start_ts,
                     "band": band_at(float(ev.start_ts)),
                     "slowdown_onset_ts": best, "lead_min": (ev.start_ts - best) / 60 if best is not None else np.nan})
    return pd.DataFrame(rows)


def _band_hours(windows: list[tuple[float, float]], lo: float | None = None, hi: float | None = None) -> dict[str, float]:
    """Integrate polling hours inside each NY time band across disjoint merged ``windows``."""
    hrs = {b: 0.0 for b in BAND_NAMES}
    if not windows:
        return hrs
    clipped = []
    for a, b in merge_intervals(windows):
        a0 = max(a, lo) if lo is not None else a
        b0 = min(b, hi) if hi is not None else b
        if b0 > a0:
            clipped.append((a0, b0))
    for a, b in clipped:
        cur = a
        while cur < b:
            dt_cur = datetime.fromtimestamp(cur, NY_TZ)
            # Step to the next local hour boundary (band changes only occur on hour boundaries)
            next_hr_dt = dt_cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            nxt = min(b, next_hr_dt.timestamp())
            if nxt <= cur:
                nxt = min(b, cur + 3600.0)
            bname = BAND_NAMES[band_of_hour(dt_cur.hour, dt_cur.weekday())]
            hrs[bname] += (nxt - cur) / 3600.0
            cur = nxt
    return hrs


def base_rates(events: pd.DataFrame, episodes: pd.DataFrame, windows: list[tuple[float, float]]) -> dict:
    """Hour-band stratified Poisson base rates per line over the hours the collector was polling.

    Computes both per-(route, band) rates (under ``by_band``) and overall route rates so peak
    vs late-night diurnal alert frequency does not distort lift.
    """
    b_hours = _band_hours(windows)
    total_hours = sum(b_hours.values())
    if total_hours <= 0:
        return {}
    n_alerts: dict[str, int] = {}
    n_alerts_rb: dict[tuple[str, str], int] = {}
    if events is not None and not events.empty:
        for ev in events.itertuples(index=False):
            b = band_at(float(ev.start_ts)) if hasattr(ev, "start_ts") and np.isfinite(ev.start_ts) else None
            for r in ev.routes:
                rs = str(r)
                n_alerts[rs] = n_alerts.get(rs, 0) + 1
                if b is not None:
                    n_alerts_rb[(rs, b)] = n_alerts_rb.get((rs, b), 0) + 1
    n_eps: dict[str, int] = {}
    n_eps_rb: dict[tuple[str, str], int] = {}
    if episodes is not None and len(episodes):
        ep_bands = episodes["band"] if "band" in episodes.columns else _bands_for_ts(episodes["onset_ts"].to_numpy(dtype=float))
        for r, b in zip(episodes["route_id"].astype(str), ep_bands):
            n_eps[r] = n_eps.get(r, 0) + 1
            n_eps_rb[(r, str(b))] = n_eps_rb.get((r, str(b)), 0) + 1
    out = {}
    for r in sorted(set(n_alerts) | set(n_eps)):
        la = n_alerts.get(r, 0) / total_hours
        le = n_eps.get(r, 0) / total_hours
        by_band = {}
        for b, bh in b_hours.items():
            if bh <= 0:
                continue
            la_b = n_alerts_rb.get((r, b), 0) / bh
            le_b = n_eps_rb.get((r, b), 0) / bh
            by_band[b] = {
                "hours": float(bh),
                "alert_p30": float(1 - np.exp(-la_b * 0.5)),
                "alert_p60": float(1 - np.exp(-la_b)),
                "slowdown_p30": float(1 - np.exp(-le_b * 0.5)),
                "slowdown_p60": float(1 - np.exp(-le_b)),
            }
        out[r] = {
            "alert_p30": float(1 - np.exp(-la * 0.5)),
            "alert_p60": float(1 - np.exp(-la)),
            "slowdown_p30": float(1 - np.exp(-le * 0.5)),
            "slowdown_p60": float(1 - np.exp(-le)),
            "by_band": by_band,
        }
    return out


def _base_lookup(base: dict, route: str, band: str | None, key: str) -> float:
    """Look up hour-band stratified base rate for ``(route, band)``, falling back to route-overall."""
    rec = base.get(str(route), {})
    if band and isinstance(rec.get("by_band"), dict) and band in rec["by_band"]:
        return float(rec["by_band"][band].get(key, 0.0))
    return float(rec.get(key, 0.0))


def _rate(g: pd.DataFrame, col: str) -> float | None:
    return float(g[col].mean()) if len(g) else None


def _shrunk(g: pd.DataFrame, col: str, prior: float, k: float = SHRINK_K) -> float:
    n = len(g)
    return float((g[col].sum() + prior * k) / (n + k))


def prewarn_tables(labeled: pd.DataFrame, leads: pd.DataFrame, min_n: int = 10, base: dict | None = None) -> dict:
    """The tables the pre-warning scores with: P(alert within 30/60 min of a slowdown that has no alert yet), by
    how much time the trains lost and how many of them, by line and by band, each beside what hour-band stratified
    chance alone gives (`base`, from base_rates); the share of slowdowns that led to nothing; and the feed's lead
    on the alerts it saw coming, against the chance a slowdown would be there anyway in that same hour band."""
    out: dict = {"n_episodes": int(len(labeled))}
    if labeled.empty:
        return out
    base = base or {}
    open_ = labeled[~labeled["covered"]]
    out["n_open"] = int(len(open_))
    out["share_already_alerted"] = float(labeled["covered"].mean())
    p30, p60 = _rate(open_, "alert_within_30"), _rate(open_, "alert_within_60")
    bands_open = open_["band"] if "band" in open_.columns else [None] * len(open_)
    # Hour-band stratified baseline for the exact (route, band) mix of open slowdowns
    b30 = float(np.mean([_base_lookup(base, r, b, "alert_p30") for r, b in zip(open_["route_id"], bands_open)])) if (base and len(open_)) else None
    b60 = float(np.mean([_base_lookup(base, r, b, "alert_p60") for r, b in zip(open_["route_id"], bands_open)])) if (base and len(open_)) else None
    out["all"] = {"n": int(len(open_)), "p_alert_30": p30, "p_alert_60": p60, "base_p_alert_30": b30, "base_p_alert_60": b60,
                  "lift_30": (p30 / b30) if (p30 and b30) else None, "lift_60": (p60 / b60) if (p60 and b60) else None,
                  "median_lead_min": float(open_["lead_min"].median()) if open_["lead_min"].notna().any() else None,
                  "band_stratified": bool(base)}
    sev = []
    for lo, hi, name in LOSS_BINS:
        for trains, tname in ((2, "2 trains"), (3, "3+ trains")):
            g = open_[(open_["peak_loss_sec"] >= lo) & (open_["peak_loss_sec"] < hi) & ((open_["peak_n_slow"] >= 3) if trains == 3 else (open_["peak_n_slow"] == 2))]
            if len(g) >= 5:
                sev.append({"loss": name, "trains": tname, "loss_lo": lo, "min_trains": trains, "n": int(len(g)),
                            "p_alert_30": _shrunk(g, "alert_within_30", p30 or 0), "p_alert_60": _shrunk(g, "alert_within_60", p60 or 0)})
    out["by_severity"] = sev
    by_route = {}
    for r, g in open_.groupby("route_id"):
        if len(g) < min_n:
            continue
        rb_base = float(np.mean([_base_lookup(base, r, b, "alert_p30") for b in (g["band"] if "band" in g.columns else [None] * len(g))])) if base else None
        p30_r = _shrunk(g, "alert_within_30", p30 or 0)
        by_route[r] = {"n": int(len(g)), "p_alert_30": p30_r, "p_alert_60": _shrunk(g, "alert_within_60", p60 or 0),
                       "base_p_alert_30": rb_base, "lift_30": (p30_r / rb_base) if (p30_r and rb_base) else None}
    out["by_route"] = by_route
    by_band = {}
    for b, g in open_.groupby("band"):
        if len(g) < min_n:
            continue
        bb_base = float(np.mean([_base_lookup(base, r, b, "alert_p30") for r in g["route_id"]])) if base else None
        p30_b = _shrunk(g, "alert_within_30", p30 or 0)
        by_band[b] = {"n": int(len(g)), "p_alert_30": p30_b, "p_alert_60": _shrunk(g, "alert_within_60", p60 or 0),
                      "base_p_alert_30": bb_base, "lift_30": (p30_b / bb_base) if (p30_b and bb_base) else None}
    out["by_band"] = by_band
    if len(leads):
        seen = leads[leads["lead_min"].notna()]
        ahead30 = leads[(leads["lead_min"] > 0) & (leads["lead_min"] <= 30)]
        ahead = leads[leads["lead_min"] > 0]
        lead_bands = leads["band"] if "band" in leads.columns else [band_at(float(t)) for t in leads["start_ts"]]
        # Hour-band stratified chance: a slowdown beginning in the 30 (60) minutes before a random moment in that same band
        def chance(key: str) -> float | None:
            if not base:
                return None
            vals = [max((_base_lookup(base, r, b, key) for r in rs), default=0.0) for rs, b in zip(leads["routes"], lead_bands)]
            return float(np.mean(vals)) if vals else None
        c30, c60 = chance("slowdown_p30"), chance("slowdown_p60")
        s30 = float(len(ahead30) / len(leads))
        s60 = float(len(ahead) / len(leads))
        out["leads"] = {"n_alerts": int(len(leads)), "share_with_slowdown": float(len(seen) / len(leads)),
                        "share_feed_first_30": s30, "share_feed_first_60": s60, "chance_30": c30, "chance_60": c60,
                        "lift_30": (s30 / c30) if c30 else None, "lift_60": (s60 / c60) if c60 else None,
                        "median_lead_min": float(ahead["lead_min"].median()) if len(ahead) else None,
                        "p25_lead_min": float(ahead["lead_min"].quantile(0.25)) if len(ahead) else None,
                        "by_cause": {c: {"n": int(len(g)), "share_feed_first_30": float(((g["lead_min"] > 0) & (g["lead_min"] <= 30)).mean()),
                                         "median_lead_min": float(g.loc[g["lead_min"] > 0, "lead_min"].median()) if (g["lead_min"] > 0).any() else None}
                                     for c, g in leads.groupby("cause") if len(g) >= 8}}
    return out


def score_slowdown(model_prewarn: dict, route: str, loss_sec: float, n_slow: int, band: str | None = None) -> tuple[float, float, float, str]:
    """P(alert within 30 and 60 min) for a slowdown with no alert yet, the lift over chance of the 30-minute figure,
    and the basis in words. From the station-local severity table (an alert naming a stop near the segment, against
    chance) when the model has it; else the line-level table nudged by the line's own rate, with a lift of 1."""
    loc = (model_prewarn.get("local") or {}).get("from_slowdowns") or {}
    if loc:
        p30, p60, lift, basis = loc.get("p_alert_30", 0.0), loc.get("p_alert_60", 0.0), loc.get("lift_30") or 1.0, "all slowdowns, an alert nearby"
        best = None
        for row in loc.get("by_severity", []):
            if loss_sec >= row["loss_lo"] and (n_slow >= 3 if row["min_trains"] == 3 else n_slow == 2):
                if best is None or row["loss_lo"] >= best["loss_lo"]:
                    best = row
        if best:
            p30, p60, lift, basis = best["p_alert_30"], best["p_alert_60"], best.get("lift_30") or 1.0, f"{best['trains']} losing {best['loss']}, an alert nearby"
        return float(p30), float(p60), float(lift), basis
    base30 = (model_prewarn.get("all") or {}).get("p_alert_30") or 0.0
    base60 = (model_prewarn.get("all") or {}).get("p_alert_60") or 0.0
    p30, p60, basis = base30, base60, "all slowdowns on the line"
    best = None
    for row in model_prewarn.get("by_severity", []):
        if loss_sec >= row["loss_lo"] and (n_slow >= 3 if row["min_trains"] == 3 else n_slow == 2):
            if best is None or row["loss_lo"] >= best["loss_lo"]:
                best = row
    if best:
        p30, p60, basis = best["p_alert_30"], best["p_alert_60"], f"{best['trains']} losing {best['loss']}"
    r = (model_prewarn.get("by_route") or {}).get(route)
    if r and base30:
        f = r["p_alert_30"] / base30
        p30 = min(0.98, p30 * (0.5 + 0.5 * f))
        p60 = min(0.98, p60 * (0.5 + 0.5 * (r["p_alert_60"] / base60 if base60 else 1)))
        basis += f", the {route}"
    return float(p30), float(p60), 1.0, basis


def _hours_in(windows: list[tuple[float, float]], lo: float, hi: float) -> float:
    return sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in windows) / 3600


def local_tables(events: pd.DataFrame, episodes: pd.DataFrame, lines: dict, windows: list[tuple[float, float]],
                 reach: int = 3, before_min: float = 30.0, horizon_min: float = 60.0) -> dict:
    """The station-local test, both ways, against hour-band stratified chance."""
    from .delay_lifecycle import station_stops
    if episodes.empty or not lines:
        return {}
    lo, hi = float(episodes["onset_ts"].min()), float(episodes["end_ts"].max())
    b_hours = _band_hours(windows, lo=lo, hi=hi)
    hours = sum(b_hours.values())
    if hours <= 0:
        return {}
    ev = events[(events["start_ts"] >= lo) & (events["start_ts"] <= hi)].copy()
    ev = ev[ev["station"].map(lambda s: isinstance(s, str) and bool(s))]
    stops_of = {r.event_id: set(station_stops(r.station, list(r.routes), r.direction, lines, reach=reach)) for r in ev.itertuples(index=False)}
    ev = ev[ev["event_id"].map(lambda i: len(stops_of[i]) > 0)]
    out: dict = {"reach": reach, "hours": float(hours), "n_alerts_with_station": int(len(ev)), "band_stratified": True}
    if ev.empty:
        return out
    ep_by_route = {r: g for r, g in episodes.groupby("route_id")}

    # from the alerts: the slowdowns near the station they name (evaluated against same-band local slowdown rate)
    rows = []
    for r in ev.itertuples(index=False):
        stops = stops_of[r.event_id]
        ev_band = band_at(float(r.start_ts))
        parts = []
        for route in r.routes:
            g = ep_by_route.get(str(route))
            if g is not None:
                parts.append(g[g["from_stop"].isin(stops) | g["to_stop"].isin(stops)])
        near = pd.concat(parts) if parts else episodes.iloc[0:0]
        began = near[(near["onset_ts"] >= r.start_ts - before_min * 60) & (near["onset_ts"] <= r.start_ts)]
        under_way = near[(near["onset_ts"] <= r.start_ts) & (near["end_ts"] >= r.start_ts)]
        bh = b_hours.get(ev_band, 0.0)
        if bh > 0 and "band" in near.columns:
            rate = float((near["band"] == ev_band).sum()) / bh
        else:
            rate = len(near) / hours
        rows.append({"event_id": r.event_id, "cause": r.cause, "n_near": int(len(near)), "began_before": bool(len(began)),
                     "under_way": bool(len(under_way)), "chance": float(1 - np.exp(-rate * before_min / 60)),
                     "lead_min": float((r.start_ts - began["onset_ts"].max()) / 60) if len(began) else np.nan})
    la = pd.DataFrame(rows)
    s, c = float(la["began_before"].mean()), float(la["chance"].mean())
    ahead = la[la["lead_min"].notna()]
    out["from_alerts"] = {"n": int(len(la)), "slowdown_under_way": float(la["under_way"].mean()), "began_in_before": s,
                          "before_min": before_min, "chance": c, "lift": (s / c) if c else None,
                          "median_lead_min": float(ahead["lead_min"].median()) if len(ahead) else None,
                          "by_cause": {k: {"n": int(len(g)), "slowdown_under_way": float(g["under_way"].mean()),
                                           "began_in_before": float(g["began_before"].mean()), "chance": float(g["chance"].mean())}
                                       for k, g in la.groupby("cause") if len(g) >= 8}}

    # from the slowdowns: the alerts naming a station near their segment (against same-band local alert rate)
    al_by_route: dict[str, list] = {}
    for r in ev.itertuples(index=False):
        r_band = band_at(float(r.start_ts))
        for route in r.routes:
            al_by_route.setdefault(str(route), []).append((float(r.start_ts), float(r.end_ts), r.event_id, stops_of[r.event_id], r_band))
    rows = []
    for e in episodes.itertuples(index=False):
        al = [(s0, en, b_al) for s0, en, _, st, b_al in al_by_route.get(str(e.route_id), []) if e.from_stop in st or e.to_stop in st]
        cov = any(s0 <= e.onset_ts <= en for s0, en, _ in al)
        later = sorted(s0 for s0, en, _ in al if e.onset_ts < s0 <= e.onset_ts + horizon_min * 60)
        ep_band = str(e.band) if hasattr(e, "band") and e.band else band_at(float(e.onset_ts))
        bh = b_hours.get(ep_band, 0.0)
        if bh > 0:
            rate = sum(1 for _, _, b_al in al if b_al == ep_band) / bh
        else:
            rate = len(al) / hours
        rows.append({"route_id": e.route_id, "band": ep_band, "peak_loss_sec": e.peak_loss_sec, "peak_n_slow": e.peak_n_slow, "covered": cov,
                     "lead_min": (later[0] - e.onset_ts) / 60 if later else np.nan,
                     "chance_30": float(1 - np.exp(-rate * 0.5)), "chance_60": float(1 - np.exp(-rate))})
    le = pd.DataFrame(rows)
    le["alert_within_30"] = le["lead_min"] <= 30
    le["alert_within_60"] = le["lead_min"] <= 60
    open_ = le[~le["covered"]]

    def block(g: pd.DataFrame) -> dict:
        p30, p60 = float(g["alert_within_30"].mean()), float(g["alert_within_60"].mean())
        c30, c60 = float(g["chance_30"].mean()), float(g["chance_60"].mean())
        return {"n": int(len(g)), "p_alert_30": p30, "chance_30": c30, "lift_30": (p30 / c30) if c30 else None,
                "p_alert_60": p60, "chance_60": c60, "lift_60": (p60 / c60) if c60 else None}

    sev = []
    for lo_s, hi_s, label in LOSS_BINS:
        for min_trains, trains in ((2, "2 trains"), (3, "3+ trains")):
            g = open_[(open_["peak_loss_sec"] >= lo_s) & (open_["peak_loss_sec"] < hi_s)
                      & ((open_["peak_n_slow"] >= 3) if min_trains == 3 else (open_["peak_n_slow"] == 2))]
            if len(g) >= 10:
                sev.append({"loss": label, "loss_lo": lo_s, "trains": trains, "min_trains": min_trains, **block(g)})
    out["from_slowdowns"] = {"n_open": int(len(open_)), "share_already_alerted": float(le["covered"].mean()), **block(open_), "by_severity": sev,
                            "by_route": {r: block(g) for r, g in open_.groupby("route_id") if len(g) >= 30}}
    return out
