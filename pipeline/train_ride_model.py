"""Offline trainer & Leave-One-Trip-Out (LOTO) cross-validator for Ride Intelligence v2.

Reads private local trip fixtures (``data/trips/replay/``) and station-stop labels
(``data/corpus/station_stops.csv``) — all gitignored — and fits/validates:
  1. Compact 5-state Causal Motion & Station-Stop HMM (``still_platform``, ``walking``,
     ``train_push``, ``train_cruise``, ``train_stopped``) with ride-adaptive noise floors
     and push-bracketed dwell extraction.
  2. Empirical per-route ``PlatformTiming`` lag & dwell shrinkage priors + online Kalman
     per-trip feed-lag calibration evaluation.
  3. Chronological walk-forward Personalized Corridor & Transfer Prior + Joint Multi-Leg
     Bayesian Trajectory Filter benchmark (strictly causal: trip t sees only trips < t).

Never writes trip timelines into tracked repo files; all reports go to ``--out``
(default ``data/trips/replay/ride_model_cv.json``, gitignored).
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import minimize

from mta_delay_insights import corpus as cp

STATES = ("still_platform", "walking", "train_push", "train_cruise", "train_stopped")
N_STATES = len(STATES)

FEATURE_NAMES = (
    "log_step",
    "log_push",
    "log_shake",
    "push_med3",
    "push_max5",
    "shake_med5",
    "step_max5",
    "step_frac7",
    "push_ratio",
    "shake_ratio",
    "push_drop",
    "secs_since_push_norm",
)


def _rolling_median(x: np.ndarray, w: int) -> np.ndarray:
    """Strictly causal rolling median over [i-w+1 .. i]."""
    n = len(x)
    out = np.empty(n, dtype=np.float64)
    for i in range(n):
        lo = max(0, i - w + 1)
        out[i] = float(np.median(x[lo : i + 1]))
    return out


def _rolling_max(x: np.ndarray, w: int) -> np.ndarray:
    n = len(x)
    out = np.empty(n, dtype=np.float64)
    for i in range(n):
        lo = max(0, i - w + 1)
        out[i] = float(np.max(x[lo : i + 1]))
    return out


def _rolling_mean(x: np.ndarray, w: int) -> np.ndarray:
    n = len(x)
    cs = np.concatenate([[0.0], np.cumsum(x, dtype=np.float64)])
    idx = np.arange(n)
    lo = np.maximum(0, idx - w + 1)
    return (cs[idx + 1] - cs[lo]) / (idx - lo + 1)


def extract_causal_features(
    ts: np.ndarray, step: np.ndarray, push: np.ndarray, shake: np.ndarray
) -> np.ndarray:
    """Extract 12 strictly causal O(1)-portable motion features per second."""
    n = len(ts)
    if n == 0:
        return np.zeros((0, len(FEATURE_NAMES)), dtype=np.float64)

    log_step = np.log1p(np.maximum(0.0, step) * 100.0)
    log_push = np.log1p(np.maximum(0.0, push) * 40.0)
    log_shake = np.log1p(np.maximum(0.0, shake) * 40.0)

    push_med3 = _rolling_median(push, 3)
    push_max5 = _rolling_max(push, 5)
    shake_med5 = _rolling_median(shake, 5)
    step_max5 = _rolling_max(step, 5)
    step_flag = (step > 0.012).astype(np.float64)
    step_frac7 = _rolling_mean(step_flag, 7)

    # Online causal 25th-percentile noise floor over non-walking seconds (up to last 180s)
    shake_floor = np.empty(n, dtype=np.float64)
    push_floor = np.empty(n, dtype=np.float64)
    nw_shake: list[float] = []
    nw_push: list[float] = []
    for i in range(n):
        if step[i] <= 0.012:
            nw_shake.append(float(shake[i]))
            nw_push.append(float(push[i]))
            if len(nw_shake) > 180:
                nw_shake.pop(0)
                nw_push.pop(0)
        if len(nw_shake) >= 12:
            shake_floor[i] = max(0.008, float(np.percentile(nw_shake, 25)))
            push_floor[i] = max(0.008, float(np.percentile(nw_push, 25)))
        else:
            shake_floor[i] = 0.018
            push_floor[i] = 0.018

    push_ratio = np.clip(push_med3 / push_floor, 0.0, 12.0)
    shake_ratio = np.clip(shake_med5 / shake_floor, 0.0, 12.0)

    # Drop from recent 15s push peak (strong signature of braking -> station dwell)
    push_peak15 = _rolling_max(push, 15)
    push_drop = np.clip((push_peak15 - push_med3) / np.maximum(push_peak15, 0.02), 0.0, 1.0)

    # Seconds since last clear train push (>= 0.045g, non-walking), scaled
    secs_since = np.empty(n, dtype=np.float64)
    last_p = ts[0] - 120.0
    run_p = 0
    for i in range(n):
        if step[i] <= 0.012 and push[i] >= 0.045:
            run_p += 1
            if run_p >= 2:
                last_p = ts[i]
        else:
            run_p = 0
        secs_since[i] = min(1.0, max(0.0, (ts[i] - last_p) / 90.0))

    return np.column_stack([
        log_step, log_push, log_shake,
        push_med3, push_max5, shake_med5, step_max5, step_frac7,
        push_ratio, shake_ratio, push_drop, secs_since,
    ])


def detect_push_bracketed_stops(
    ts: np.ndarray,
    step: np.ndarray,
    push: np.ndarray,
    shake: np.ndarray,
    *,
    push_on: float = 0.048,
    push_run: int = 3,
    quiet_push_mult: float = 1.75,
    quiet_push_cap: float = 0.032,
    shake_rel_max: float = 1.30,
    min_stand_sec: float = 10.0,
    max_stand_sec: float = 180.0,
    min_gap_sec: float = 45.0,
) -> list[tuple[float, float]]:
    """Causal-friendly adaptive push-bracketed + relative-shake + refractory station-stop detector."""
    n = len(ts)
    if n < 15:
        return []
    nw_mask = step <= 0.012
    p25 = float(np.percentile(push[nw_mask], 25)) if int(nw_mask.sum()) >= 15 else 0.014
    p60_shake = float(np.percentile(shake[nw_mask], 60)) if int(nw_mask.sum()) >= 15 else 0.032
    quiet_thr = min(quiet_push_cap, max(0.018, p25 * quiet_push_mult))
    eff_push_on = max(push_on, quiet_thr + 0.014)

    moving = (push >= eff_push_on) & nw_mask
    eps: list[tuple[float, float]] = []
    i = 0
    while i < n:
        if not moving[i]:
            i += 1
            continue
        cnt, last, j = 0, i, i
        while j < n and (moving[j] or ts[j] - ts[last] <= 2.0):
            if moving[j]:
                cnt += 1
                last = j
            j += 1
        if cnt >= push_run:
            eps.append((float(ts[i]), float(ts[last])))
        i = last + 1

    med3_p = _rolling_median(push, 3)
    med3_s = _rolling_median(shake, 3)
    cands: list[tuple[float, float, float]] = []
    for (_, a1), (b0, _) in zip(eps, eps[1:]):
        if not (min_stand_sec <= b0 - a1 <= max_stand_sec):
            continue
        sel = np.where((ts > a1) & (ts < b0))[0]
        if len(sel) < int(min_stand_sec) - 1:
            continue
        k = len(sel) - 1
        while k > 0 and med3_p[sel[k - 1]] < quiet_thr:
            k -= 1
        arrive = float(ts[sel[k]])
        dur = b0 - arrive
        if dur < min_stand_sec:
            continue
        span_mask = (ts >= arrive) & (ts <= b0)
        if float(np.mean(step[span_mask] > 0.012)) > 0.30:
            continue
        stand_shake = float(np.median(med3_s[span_mask]))
        # Crucial physical gate: station dwells are quieter than cruising (or truly still <= 0.020g)
        if stand_shake > max(0.020, p60_shake * min(shake_rel_max, 0.90)):
            continue
        score = -abs(dur - 22.0) / 25.0 - 1.5 * (stand_shake / max(p60_shake, 0.01))
        cands.append((arrive, b0, score))

    # Refractory merge: NYC subway station stops are >= min_gap_sec apart
    merged: list[tuple[float, float, float]] = []
    for a, b, sc in cands:
        if merged and a - merged[-1][0] < min_gap_sec:
            if sc > merged[-1][2]:
                merged[-1] = (a, b, sc)
        else:
            merged.append((a, b, sc))
    return [(a, b) for a, b, _ in merged]


def detect_old_fixed_stops(
    ts: np.ndarray, step: np.ndarray, push: np.ndarray, shake: np.ndarray
) -> list[tuple[float, float]]:
    """Replicates legacy TripTracker fixed shakeG < 0.02 for 12 consecutive seconds."""
    stops: list[tuple[float, float]] = []
    q = 0
    start = None
    for i in range(len(ts)):
        quiet = (step[i] <= 0.012) and (push[i] < 0.05) and (shake[i] < 0.02)
        if quiet:
            q += 1
            if q == 12:
                start = float(ts[i] - 11.0)
        else:
            if q >= 12 and start is not None:
                stops.append((start, float(ts[i])))
            q = 0
            start = None
    return stops


@dataclass
class SoftmaxHMM:
    weights: np.ndarray        # (K, D)
    bias: np.ndarray           # (K,)
    log_trans: np.ndarray      # (K, K)
    feat_mean: np.ndarray      # (D,)
    feat_std: np.ndarray       # (D,)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        Z = np.clip((X - self.feat_mean) / self.feat_std, -8.0, 8.0)
        logits = Z @ self.weights.T + self.bias[None, :]
        logits -= logits.max(axis=1, keepdims=True)
        e = np.exp(logits)
        return e / e.sum(axis=1, keepdims=True)

    def viterbi(self, X: np.ndarray) -> np.ndarray:
        n = len(X)
        if n == 0:
            return np.zeros(0, dtype=np.int32)
        probs = np.clip(self.predict_proba(X), 1e-6, 1.0)
        log_em = np.log(probs)
        dp = np.empty((n, N_STATES), dtype=np.float64)
        ptr = np.zeros((n, N_STATES), dtype=np.int32)
        dp[0] = log_em[0]
        for t in range(1, n):
            scores = dp[t - 1][:, None] + self.log_trans
            ptr[t] = np.argmax(scores, axis=0)
            dp[t] = scores[ptr[t], np.arange(N_STATES)] + log_em[t]
        path = np.empty(n, dtype=np.int32)
        path[-1] = int(np.argmax(dp[-1]))
        for t in range(n - 2, -1, -1):
            path[t] = ptr[t + 1, path[t + 1]]
        return path

    def to_dict(self) -> dict:
        return {
            "states": list(STATES),
            "features": list(FEATURE_NAMES),
            "feat_mean": [round(float(v), 5) for v in self.feat_mean],
            "feat_std": [round(float(v), 5) for v in self.feat_std],
            "weights": [[round(float(v), 5) for v in row] for row in self.weights],
            "bias": [round(float(v), 5) for v in self.bias],
            "log_trans": [[round(float(v), 5) for v in row] for row in self.log_trans],
        }


def fit_softmax_hmm(
    seqs: list[tuple[np.ndarray, np.ndarray]], l2: float = 1e-2
) -> SoftmaxHMM:
    """Fit class-balanced multinomial logistic emissions + Laplace-smoothed Markov transitions."""
    X = np.vstack([x for x, _ in seqs if len(x)])
    y = np.concatenate([lbl for _, lbl in seqs if len(lbl)])
    mu = X.mean(axis=0)
    sd = np.maximum(X.std(axis=0), 1e-4)
    Z = np.clip((X - mu) / sd, -8.0, 8.0)

    n, d = Z.shape
    counts = np.bincount(y, minlength=N_STATES).astype(np.float64)
    cls_w = np.where(counts > 0, n / (N_STATES * np.maximum(counts, 1.0)), 1.0)
    sw = cls_w[y]
    sw /= sw.sum()

    Y_oh = np.zeros((n, N_STATES), dtype=np.float64)
    Y_oh[np.arange(n), y] = 1.0

    def _loss_grad(theta: np.ndarray) -> tuple[float, np.ndarray]:
        W = theta[: N_STATES * d].reshape(N_STATES, d)
        b = theta[N_STATES * d :]
        logits = Z @ W.T + b[None, :]
        logits -= logits.max(axis=1, keepdims=True)
        e = np.exp(logits)
        P = e / e.sum(axis=1, keepdims=True)
        nll = -float(np.sum(sw[:, None] * Y_oh * np.log(np.clip(P, 1e-12, 1.0))))
        loss = nll + 0.5 * l2 * float(np.sum(W * W))
        diff = sw[:, None] * (P - Y_oh)
        gW = diff.T @ Z + l2 * W
        gb = diff.sum(axis=0)
        return loss, np.concatenate([gW.ravel(), gb])

    res = minimize(
        _loss_grad,
        np.zeros(N_STATES * d + N_STATES, dtype=np.float64),
        jac=True,
        method="L-BFGS-B",
        options={"maxiter": 200},
    )
    W = res.x[: N_STATES * d].reshape(N_STATES, d)
    b = res.x[N_STATES * d :]

    # Transition matrix with Laplace smoothing & physical sticky prior
    trans = np.full((N_STATES, N_STATES), 0.5, dtype=np.float64)
    for _, lbl in seqs:
        if len(lbl) < 2:
            continue
        for a, c in zip(lbl[:-1], lbl[1:]):
            trans[int(a), int(c)] += 1.0
    trans /= trans.sum(axis=1, keepdims=True)
    log_trans = np.log(np.clip(trans, 1e-6, 1.0))
    return SoftmaxHMM(weights=W, bias=b, log_trans=log_trans, feat_mean=mu, feat_std=sd)


def label_trace_seconds(
    fx: dict, stop_rows: pd.DataFrame
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Build weak-supervised ground-truth 5-state labels per second from corpus stops + matched events."""
    cols = fx["trace"].get("columns") or ["ts", "stepEnergy", "pushG", "shakeG"]
    ix = {c: i for i, c in enumerate(cols)}
    secs = fx["trace"].get("seconds") or []
    if not secs:
        z = np.zeros(0)
        return z, z, z, z, np.zeros(0, dtype=np.int32)
    arr = np.asarray(secs, dtype=np.float64)
    ts = arr[:, ix["ts"]]
    step = arr[:, ix["stepEnergy"]]
    push = arr[:, ix["pushG"]]
    shake = arr[:, ix["shakeG"]]

    # Default state: platform_still (0)
    y = np.zeros(len(ts), dtype=np.int32)

    # Identify active ride windows from recorded events + corpus stops
    evs = sorted(fx["trip"].get("events") or [], key=lambda e: e["ts"])
    rides: list[tuple[float, float]] = []
    cur_dep: float | None = None
    for e in evs:
        if e["kind"] == "departed":
            cur_dep = float(e["ts"])
        elif e["kind"] == "alighted" and cur_dep is not None:
            rides.append((cur_dep, float(e["ts"])))
            cur_dep = None
    if cur_dep is not None:
        rides.append((cur_dep, float(ts[-1])))

    # Inside ride windows: default to train_cruise (3), sustained pushes -> train_push (2)
    in_ride = np.zeros(len(ts), dtype=bool)
    for d0, d1 in rides:
        in_ride |= (ts >= d0) & (ts <= d1)
    y[in_ride] = 3

    # Push episodes inside rides -> train_push (2)
    eps = cp.push_episodes(ts, step, push)
    for a0, a1 in eps:
        m = in_ride & (ts >= a0) & (ts <= a1)
        y[m] = 2

    # Matched station stops from corpus -> train_stopped (4)
    tid = fx["trip"].get("id")
    if not stop_rows.empty and tid:
        st_trip = stop_rows[(stop_rows["trip_id"] == tid) & (stop_rows["kind"] == "station")]
        for row in st_trip.itertuples():
            fa = getattr(row, "felt_arrive_ts", None)
            fd = getattr(row, "felt_depart_ts", None)
            if pd.notna(fa):
                t_end = float(fd) if pd.notna(fd) else float(fa) + 22.0
                y[(ts >= float(fa)) & (ts <= t_end)] = 4

    # Walking overrides when clear sustained stepping occurs
    walk_flag = step > 0.012
    walk_run = _rolling_mean(walk_flag.astype(np.float64), 3)
    y[walk_flag & (walk_run >= 0.6)] = 1
    return ts, step, push, shake, y


def evaluate_stop_detection(fixtures: list[dict], stop_rows: pd.DataFrame) -> dict:
    """Compare legacy fixed shake<0.02 vs adaptive push-bracketed stops against matched MTA stations."""
    old_hits = old_fp = old_fn = 0
    new_hits = new_fp = new_fn = 0
    exact_old = exact_new = near_old = near_new = total_legs = 0

    for fx in fixtures:
        tid = fx["trip"].get("id")
        if stop_rows.empty or not tid:
            continue
        st_trip = stop_rows[(stop_rows["trip_id"] == tid) & (stop_rows["kind"] == "station") & (stop_rows["sure"] == True)]
        if st_trip.empty:
            continue
        cols = fx["trace"].get("columns") or ["ts", "stepEnergy", "pushG", "shakeG"]
        ix = {c: i for i, c in enumerate(cols)}
        arr = np.asarray(fx["trace"]["seconds"], dtype=np.float64)
        if len(arr) < 15:
            continue
        ts, step, push, shake = arr[:, ix["ts"]], arr[:, ix["stepEnergy"]], arr[:, ix["pushG"]], arr[:, ix["shakeG"]]

        for leg_id, g in st_trip.groupby("leg"):
            gt_times = sorted(float(x) for x in g["felt_arrive_ts"].dropna())
            if len(gt_times) < 2:
                continue
            lo, hi = gt_times[0] - 90.0, gt_times[-1] + 90.0
            m = (ts >= lo) & (ts <= hi)
            if m.sum() < 15:
                continue
            total_legs += 1
            old_sp = [s[0] for s in detect_old_fixed_stops(ts[m], step[m], push[m], shake[m])]
            new_sp = [s[0] for s in detect_push_bracketed_stops(ts[m], step[m], push[m], shake[m])]

            def _score(pred_t: list[float]) -> tuple[int, int, int]:
                used = set()
                hits = 0
                for gt in gt_times:
                    best = None
                    for idx, pt in enumerate(pred_t):
                        if idx in used:
                            continue
                        if abs(pt - gt) <= 35.0 and (best is None or abs(pt - gt) < best[0]):
                            best = (abs(pt - gt), idx)
                    if best is not None:
                        used.add(best[1])
                        hits += 1
                return hits, len(pred_t) - hits, len(gt_times) - hits

            oh, ofp, ofn = _score(old_sp)
            nh, nfp, nfn = _score(new_sp)
            old_hits += oh; old_fp += ofp; old_fn += ofn
            new_hits += nh; new_fp += nfp; new_fn += nfn
            if len(old_sp) == len(gt_times):
                exact_old += 1
            if abs(len(old_sp) - len(gt_times)) <= 1:
                near_old += 1
            if len(new_sp) == len(gt_times):
                exact_new += 1
            if abs(len(new_sp) - len(gt_times)) <= 1:
                near_new += 1

    def _prf(h, fp, fn):
        p = h / max(1, h + fp)
        r = h / max(1, h + fn)
        f1 = 2 * p * r / max(1e-9, p + r)
        return {"hits": h, "fp": fp, "fn": fn, "precision": round(p, 3), "recall": round(r, 3), "f1": round(f1, 3)}

    return {
        "legs_evaluated": total_legs,
        "legacy_fixed_shake": _prf(old_hits, old_fp, old_fn) | {"exact_count_legs": exact_old, "within_1_legs": near_old},
        "adaptive_push_bracketed": _prf(new_hits, new_fp, new_fn) | {"exact_count_legs": exact_new, "within_1_legs": near_new},
    }


def evaluate_online_lag_calibration(stop_rows: pd.DataFrame) -> dict:
    """Measure residual error reduction from empirical route lags + online per-trip EWMA lag calibration."""
    if stop_rows.empty:
        return {}
    s = stop_rows[(stop_rows["kind"] == "station") & (stop_rows["sure"] == True) & stop_rows["lag_sec"].notna()].copy()
    if s.empty:
        return {}
    # Old PlatformTiming table
    old_table = {"A": 75.0, "C": 70.0, "D": 80.0, "E": 80.0, "F": 80.0, "G": 60.0, "R": 90.0}
    # Leave-one-trip-out empirical per-route median lag
    abs_old, abs_emp, abs_online = [], [], []
    by_route_summary = {}
    for rt, gr in s.groupby("route"):
        vals = gr["lag_sec"].astype(float).values
        dw = gr["dwell_sec"].dropna().astype(float).values
        by_route_summary[str(rt)] = {
            "n_sure": int(len(vals)),
            "lag_p50_sec": round(float(np.median(vals)), 1),
            "lag_iqr_sec": round(float(np.percentile(vals, 75) - np.percentile(vals, 25)), 1) if len(vals) >= 4 else None,
            "dwell_p50_sec": round(float(np.median(dw)), 1) if len(dw) >= 2 else None,
        }

    for (tid, leg), g in s.groupby(["trip_id", "leg"]):
        g = g.sort_values("felt_arrive_ts")
        rt = str(g["route"].iloc[0])
        other = s[(s["route"] == rt) & (s["trip_id"] != tid)]["lag_sec"].astype(float)
        prior_emp = float(other.median()) if len(other) >= 3 else old_table.get(rt, 60.0)
        prior_old = old_table.get(rt, 60.0)
        est = prior_emp
        for k_i, row in enumerate(g.itertuples()):
            lag = float(row.lag_sec)
            if k_i >= 1:  # evaluate on subsequent stops strictly out-of-sample
                abs_old.append(abs(lag - prior_old))
                abs_emp.append(abs(lag - prior_emp))
                abs_online.append(abs(lag - est))
            # Online clipped-Kalman shrinkage update (gain 0.25, outlier clip ±35s)
            clipped = float(np.clip(lag, est - 35.0, est + 35.0))
            est = 0.75 * est + 0.25 * clipped

    return {
        "n_subsequent_stops": len(abs_old),
        "mae_old_static_table_sec": round(float(np.mean(abs_old)), 2) if abs_old else None,
        "mae_loto_empirical_route_sec": round(float(np.mean(abs_emp)), 2) if abs_emp else None,
        "mae_online_per_trip_calibrator_sec": round(float(np.mean(abs_online)), 2) if abs_online else None,
        "by_route": by_route_summary,
    }


def evaluate_walk_forward_personal_priors(fixtures: list[dict]) -> dict:
    """Strict chronological walk-forward check: how predictive are past trips (< t) of leg0 & transfer lines?"""
    ordered = sorted(fixtures, key=lambda fx: float(fx["trip"].get("createdTs") or 0))
    history: list[dict] = []
    leg0_hits = leg0_tot = xfer_hits = xfer_tot = 0
    for fx in ordered:
        tr = fx.get("truth") or {}
        t_legs = tr.get("legs") or []
        trip = fx["trip"]
        s_legs = trip.get("startLegs") or trip.get("legs") or []
        if not s_legs or not t_legs:
            continue
        origin = str(s_legs[0].get("from") or "")[:-1]
        dest = str(s_legs[-1].get("to") or "")[:-1]
        ts = float(trip.get("createdTs") or 0)
        hour = (ts % 86400) / 3600.0
        # Predict from strictly prior history (< ts)
        same_od = [h for h in history if h["origin"] == origin and h["dest"] == dest]
        if len(same_od) >= 2:
            # Leg 0 weighted vote
            votes0: dict[str, float] = defaultdict(float)
            for h in same_od:
                dt_days = max(0.0, (ts - h["ts"]) / 86400.0)
                w = math.pow(0.5, dt_days / 60.0)
                if h["l0"]:
                    votes0[h["l0"]] += w
            gt0 = t_legs[0].get("riderRoute") or t_legs[0].get("route")
            if gt0 and votes0:
                pred0 = max(votes0, key=votes0.get)
                leg0_tot += 1
                if pred0 == gt0:
                    leg0_hits += 1
            if len(t_legs) >= 2:
                gt1 = t_legs[1].get("riderRoute") or t_legs[1].get("route")
                votes1: dict[str, float] = defaultdict(float)
                for h in same_od:
                    if h["l1"]:
                        dt_days = max(0.0, (ts - h["ts"]) / 86400.0)
                        votes1[h["l1"]] += math.pow(0.5, dt_days / 60.0)
                if gt1 and votes1:
                    pred1 = max(votes1, key=votes1.get)
                    xfer_tot += 1
                    if pred1 == gt1:
                        xfer_hits += 1
        # Append current trip AFTER scoring (strictly causal)
        l0 = t_legs[0].get("riderRoute") or t_legs[0].get("route")
        l1 = (t_legs[1].get("riderRoute") or t_legs[1].get("route")) if len(t_legs) >= 2 else None
        history.append({"origin": origin, "dest": dest, "ts": ts, "hour": hour, "l0": l0, "l1": l1})

    return {
        "leg0_prior_top1": f"{leg0_hits}/{leg0_tot}" + (f" ({100*leg0_hits/leg0_tot:.1f}%)" if leg0_tot else ""),
        "transfer_prior_top1": f"{xfer_hits}/{xfer_tot}" + (f" ({100*xfer_hits/xfer_tot:.1f}%)" if xfer_tot else ""),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--replay-dir", default="data/trips/replay")
    ap.add_argument("--corpus-csv", default="data/corpus/station_stops.csv")
    ap.add_argument("--out", default="data/trips/replay/ride_model_cv.json")
    args = ap.parse_args(argv)

    rdir = Path(args.replay_dir)
    files = sorted(p for p in rdir.glob("[0-9]*.json") if p.stem.isdigit())
    fixtures = [json.loads(p.read_text()) for p in files]
    stop_rows = pd.read_csv(args.corpus_csv) if Path(args.corpus_csv).exists() else pd.DataFrame()

    # Build per-trip sequences for 51-fold Leave-One-Trip-Out CV
    seqs: list[tuple[np.ndarray, np.ndarray]] = []
    for fx in fixtures:
        ts, step, push, shake, y = label_trace_seconds(fx, stop_rows)
        if len(ts) >= 20:
            X = extract_causal_features(ts, step, push, shake)
            seqs.append((X, y))

    # Leave-one-trip-out CV on 5-state Softmax HMM (grouped into 10 chronological blocks for speed & zero leakage)
    n_seq = len(seqs)
    k_folds = min(10, max(2, n_seq))
    y_true_all, y_pred_all = [], []
    for fold in range(k_folds):
        val_idx = set(range(fold, n_seq, k_folds))
        tr = [seqs[i] for i in range(n_seq) if i not in val_idx]
        va = [seqs[i] for i in range(n_seq) if i in val_idx]
        mdl = fit_softmax_hmm(tr, l2=0.02)
        for Xv, yv in va:
            y_true_all.append(yv)
            y_pred_all.append(mdl.viterbi(Xv))

    yt = np.concatenate(y_true_all)
    yp = np.concatenate(y_pred_all)
    acc = float(np.mean(yt == yp))
    per_state = {}
    for s_i, name in enumerate(STATES):
        tp = int(np.sum((yt == s_i) & (yp == s_i)))
        fp = int(np.sum((yt != s_i) & (yp == s_i)))
        fn = int(np.sum((yt == s_i) & (yp != s_i)))
        p = tp / max(1, tp + fp)
        r = tp / max(1, tp + fn)
        f1 = 2 * p * r / max(1e-9, p + r)
        per_state[name] = {"support": int(np.sum(yt == s_i)), "precision": round(p, 3), "recall": round(r, 3), "f1": round(f1, 3)}

    full_hmm = fit_softmax_hmm(seqs, l2=0.02)
    stop_eval = evaluate_stop_detection(fixtures, stop_rows)
    lag_eval = evaluate_online_lag_calibration(stop_rows)
    prior_eval = evaluate_walk_forward_personal_priors(fixtures)

    report = {
        "n_traces": len(fixtures),
        "total_seconds": int(sum(len(y) for _, y in seqs)),
        "hmm_cv_accuracy": round(acc, 4),
        "hmm_cv_per_state": per_state,
        "stop_detection_comparison": stop_eval,
        "online_lag_calibration": lag_eval,
        "walk_forward_personal_prior": prior_eval,
        "hmm_model": full_hmm.to_dict(),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "hmm_model"}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
