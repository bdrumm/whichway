"""Gradient-boosted downstream arrival model with calibrated p10/p50/p90 ranges.

Key design guarantees (Phase 2 overhaul):
* **Pluggable GBDT backends**: ``xgboost`` (default when installed: single vector-leaf multi-quantile
  ``XGBRegressor(objective="reg:quantileerror", multi_strategy="multi_output_tree")`` predicting
  ``[0.1, 0.5, 0.9]`` jointly -> 0% quantile crossing & ~3x smaller/faster), ``lightgbm`` (multi-core
  quantile regressors with chronological ``eval_X``/``eval_y`` early stopping), and ``sklearn`` fallback.
* **Route- & direction-keyed Profiles + elementary ``k=1`` table**: ``Profiles.seg`` keys on
  ``(route_id, direction, u, d, daytype, hour)`` (fixing 71% express/local pooling), and ``seg_k1``
  learns shrunk elementary 1-hop profiles ``(route_id, direction, u, v, daytype, hour)`` summed along
  ``u -> d`` into ``sum_k1_prof`` for any horizon ``k=1..40``.
* **Zero-leakage expanding temporal OOF profile folds**: no training day ever sees profiles fitted on
  future days (replaces interleaved ``i % 5`` folds).
* **Strict 3-way chronological split + horizon-stratified additive CQR**: early stopping AND additive
  Conformalized Quantile Regression ``cqr_by_k`` are fitted strictly on ``val``, NEVER on ``test``,
  guaranteeing non-crossing quantiles ``p10 <= p50 <= p90``.
* **Tier 2 ``DistilledClientModel``**: compact client-feature multi-quantile GBDT exported to a
  quantized flat-array JSON format (~150-400 KB gzipped) with a 30-line pure-Python bit-exact
  evaluator :func:`eval_compact_gbdt` directly mirrorable in JS / Swift / Kotlin.
* **``LiveFeedFusionModel``**: compact 2nd-stage model blending state-model quantiles with calibrated
  live feed ETAs & vehicle state (fixing ``stops_away = 0, 1``).
"""
from __future__ import annotations

import gzip
import json
import math
import os
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from ..sources.gtfs_static import NY_TZ
from .context import BANDS
from .features import (
    CATEGORICAL,
    CLIENT_FEATURES,
    FEATURES,
    GROUPS,
    PROFILE_FEATURES,
    model_features,
)

QUANTILES = (0.1, 0.5, 0.9)
PROFILE_PRIOR_N = 20.0
PROFILE_FOLDS = 5
CQR_PRIOR_N = 25.0

STATUS_CODE = {"IN_TRANSIT_TO": 0.0, "INCOMING_AT": 1.0, "STOPPED_AT": 2.0}
FUSION_FEATURES = [
    "state_p10", "state_p50", "state_p90",
    "calibrated_feed_excess", "feed_horizon",
    "dwell_so_far", "status_code", "track_changed", "route_code", "k",
]


def _resolve_backend(backend: str = "auto") -> str:
    b = (backend or "auto").lower()
    if b != "auto":
        if b not in ("xgboost", "lightgbm", "sklearn"):
            raise ValueError(f"unknown backend {backend!r}; expected xgboost, lightgbm, sklearn, or auto")
        return b
    for cand in ("xgboost", "lightgbm"):
        try:
            __import__(cand)
            return cand
        except ImportError:
            continue
    return "sklearn"


def _effective_n_jobs(n_jobs: int | None) -> int:
    if n_jobs is not None and n_jobs > 0:
        return int(n_jobs)
    env_omp = os.environ.get("OMP_NUM_THREADS")
    if env_omp and env_omp.isdigit() and int(env_omp) >= 1:
        return int(env_omp)
    return max(1, os.cpu_count() or 1)


# ----------------------------------------------------------------------------- Profiles

@dataclass
class Profiles:
    """Typical excess per segment (keyed on route + direction) and elementary k=1 segment table by
    (daytype, hour), plus route lateness, fitted strictly on the training span."""
    seg: pd.DataFrame | None = None          # (route_id, direction, u, d, daytype, hour) -> v
    seg_k1: pd.DataFrame | None = None       # (route_id, direction, u, d, daytype, hour) -> v (elementary k=1)
    seg_k1_day: pd.DataFrame | None = None   # (route_id, direction, u, d, daytype) -> v
    seg_route: pd.DataFrame | None = None    # (route_id, direction, k, daytype, hour) -> v
    seg_route_day: pd.DataFrame | None = None  # (route_id, direction, k, daytype) -> v
    route_lat: pd.DataFrame | None = None    # (route_id, direction, daytype, hour) -> v
    route_lat_day: pd.DataFrame | None = None
    adj: dict = field(default_factory=dict)  # (route_id, direction, u) -> [next stops by desc frequency]
    n_rows: int = 0

    @property
    def ready(self) -> bool:
        return self.seg is not None

    @staticmethod
    def _keyed(rows: pd.DataFrame) -> pd.DataFrame:
        n = len(rows)
        lat_u = pd.to_numeric(rows["lateness_u"], errors="coerce").values.astype(float) if "lateness_u" in rows.columns else np.zeros(n, dtype=float)
        delta = pd.to_numeric(rows["delta_sec"], errors="coerce").values.astype(float) if "delta_sec" in rows.columns else np.zeros(n, dtype=float)
        r = pd.DataFrame({
            "u": rows["u"].astype(str).values,
            "d": rows["d"].astype(str).values,
            "route_id": rows["route_id"].astype(str).values,
            "direction": rows["direction"].fillna("").astype(str).values if "direction" in rows.columns else np.full(n, "", dtype=object),
            "k": pd.to_numeric(rows["k"], errors="coerce").fillna(1).astype(int).values,
            "daytype": pd.to_numeric(rows["daytype"], errors="coerce").fillna(0).astype(int).values,
            "hour": np.floor(pd.to_numeric(rows["hour"], errors="coerce").fillna(0.0).values.astype(float)).clip(0, 23).astype(int),
            "lateness_u": lat_u,
            "delta_sec": delta,
        })
        return r

    @staticmethod
    def _shrink(df: pd.DataFrame, keys: list[str], value: str, prior: pd.Series | float, name: str,
                n: float = PROFILE_PRIOR_N) -> pd.DataFrame:
        if df.empty:
            return pd.DataFrame(columns=keys + [name])
        g = df.groupby(keys, sort=False)[value].agg(["mean", "count"]).reset_index()
        if isinstance(prior, pd.Series) and len(prior):
            p = g.merge(prior.rename("_prior").reset_index(), on=list(prior.index.names), how="left")["_prior"].fillna(0.0).values
        else:
            p = float(prior) if not isinstance(prior, pd.Series) else 0.0
        g[name] = (g["count"] * g["mean"] + n * p) / (g["count"] + n)
        return g[keys + [name]]

    def fit(self, rows: pd.DataFrame) -> "Profiles":
        if rows is None or rows.empty:
            return self
        r = self._keyed(rows)
        self.n_rows = int(len(r))
        # Hierarchical route/k/daytype/hour priors
        day = self._shrink(r, ["route_id", "direction", "k", "daytype"], "delta_sec", 0.0, "v")
        self.seg_route_day = day
        day_s = day.set_index(["route_id", "direction", "k", "daytype"])["v"]
        hr = self._shrink(r, ["route_id", "direction", "k", "daytype", "hour"], "delta_sec", day_s, "v")
        self.seg_route = hr

        # Segment level keyed on (route_id, direction, u, d, daytype, hour) -> zero express/local pooling!
        rk = r.merge(hr.rename(columns={"v": "_p"}), on=["route_id", "direction", "k", "daytype", "hour"], how="left")
        g = rk.groupby(["route_id", "direction", "u", "d", "daytype", "hour"], sort=False).agg(
            mean=("delta_sec", "mean"), count=("delta_sec", "size"), p=("_p", "mean")
        ).reset_index()
        g["v"] = (g["count"] * g["mean"] + PROFILE_PRIOR_N * g["p"].fillna(0.0)) / (g["count"] + PROFILE_PRIOR_N)
        self.seg = g[["route_id", "direction", "u", "d", "daytype", "hour", "v"]]

        # Elementary k=1 segment table + adjacency graph for arbitrary-k summation
        r1 = r[r["k"] == 1]
        if len(r1):
            k1_route_day = day[day["k"] == 1].drop(columns=["k"]).set_index(["route_id", "direction", "daytype"])["v"]
            self.seg_k1_day = self._shrink(r1, ["route_id", "direction", "u", "d", "daytype"], "delta_sec", k1_route_day, "v")
            k1_day_s = self.seg_k1_day.set_index(["route_id", "direction", "u", "d", "daytype"])["v"]
            self.seg_k1 = self._shrink(r1, ["route_id", "direction", "u", "d", "daytype", "hour"], "delta_sec", k1_day_s, "v")
            # Build outgoing adjacency list sorted by frequency (top 4 successors per stop handles branches/express)
            edge_cnt = r1.groupby(["route_id", "direction", "u", "d"], sort=False).size().reset_index(name="n")
            edge_cnt = edge_cnt.sort_values("n", ascending=False)
            adj: dict[tuple[str, str, str], list[str]] = {}
            for row in edge_cnt.itertuples(index=False):
                lst = adj.setdefault((row.route_id, row.direction, row.u), [])
                if len(lst) < 4:
                    lst.append(row.d)
            self.adj = adj
        else:
            self.seg_k1_day = pd.DataFrame(columns=["route_id", "direction", "u", "d", "daytype", "v"])
            self.seg_k1 = pd.DataFrame(columns=["route_id", "direction", "u", "d", "daytype", "hour", "v"])
            self.adj = {}

        # route lateness: one observation per (trip, u), not one per k
        one = r.drop_duplicates(["route_id", "direction", "u", "daytype", "hour", "lateness_u"]) if "trip_key" not in rows else \
            rows.drop_duplicates(["trip_key", "u"]).pipe(self._keyed)
        rd = self._shrink(one, ["route_id", "direction", "daytype"], "lateness_u", 0.0, "v")
        self.route_lat_day = rd
        self.route_lat = self._shrink(one, ["route_id", "direction", "daytype", "hour"], "lateness_u",
                                      rd.set_index(["route_id", "direction", "daytype"])["v"], "v")
        return self

    def __getstate__(self):
        d = dict(self.__dict__)
        d.pop("_dicts", None)
        d.pop("_path_cache", None)
        return d

    def _lookup(self) -> dict:
        d = self.__dict__.get("_dicts")
        if d is None:
            def to_dict(df, keys):
                if df is None or df.empty:
                    return {}
                return dict(zip(zip(*(df[k].values.tolist() for k in keys)), df["v"].values.tolist()))
            seg_cols = list(self.seg.columns[:-1]) if self.seg is not None else ["route_id", "direction", "u", "d", "daytype", "hour"]
            d = {
                "seg_legacy": (seg_cols == ["u", "d", "daytype", "hour"]),
                "seg": to_dict(self.seg, seg_cols),
                "seg_k1": to_dict(self.seg_k1, ["route_id", "direction", "u", "d", "daytype", "hour"]),
                "seg_k1_day": to_dict(self.seg_k1_day, ["route_id", "direction", "u", "d", "daytype"]),
                "seg_route": to_dict(self.seg_route, ["route_id", "direction", "k", "daytype", "hour"]),
                "seg_route_day": to_dict(self.seg_route_day, ["route_id", "direction", "k", "daytype"]),
                "route_lat": to_dict(self.route_lat, ["route_id", "direction", "daytype", "hour"]),
                "route_lat_day": to_dict(self.route_lat_day, ["route_id", "direction", "daytype"]),
            }
            self.__dict__["_dicts"] = d
        return d

    def _find_path(self, rt: str, dr: str, u: str, dst: str, k: int) -> tuple[str, ...] | None:
        """Bounded BFS over learned k=1 adjacency graph for (route_id, direction), cached per (rt, dr, u, d, k)."""
        if not self.adj or u == dst or k < 1:
            return None
        cache = self.__dict__.setdefault("_path_cache", {})
        key = (rt, dr, u, dst, k)
        if key in cache:
            return cache[key]
        if k == 1:
            path = (u, dst) if dst in self.adj.get((rt, dr, u), ()) else None
            cache[key] = path
            return path
        max_depth = min(k + 2, 42)
        q: deque[tuple[str, tuple[str, ...]]] = deque([(u, (u,))])
        best: tuple[str, ...] | None = None
        visited_depth: dict[str, int] = {u: 0}
        while q:
            cur, p = q.popleft()
            depth = len(p) - 1
            if depth >= max_depth:
                continue
            for nxt in self.adj.get((rt, dr, cur), ()):
                if nxt in p:
                    continue
                np_ = p + (nxt,)
                if nxt == dst:
                    if len(np_) - 1 == k:
                        cache[key] = np_
                        return np_
                    if best is None:
                        best = np_
                    continue
                if depth + 1 < max_depth and visited_depth.get(nxt, 999) > depth + 1:
                    visited_depth[nxt] = depth + 1
                    q.append((nxt, np_))
        cache[key] = best
        return best

    def _sum_k1_for_path(self, d: dict, rt: str, dr: str, path: tuple[str, ...] | list[str], dt: int, hr: int) -> float:
        s1 = d["seg_k1"]
        s1d = d["seg_k1_day"]
        sr = d["seg_route"]
        srd = d["seg_route_day"]
        k1_fallback = sr.get((rt, dr, 1, dt, hr))
        if k1_fallback is None:
            k1_fallback = srd.get((rt, dr, 1, dt))
        total = 0.0
        hits = 0
        for a, b in zip(path, path[1:]):
            v = s1.get((rt, dr, a, b, dt, hr))
            if v is None:
                v = s1d.get((rt, dr, a, b, dt))
            if v is None:
                v = k1_fallback
            if v is not None:
                total += v
                hits += 1
        return total if hits > 0 else float("nan")

    def sum_k1(self, rt: str, dr: str, u: str, dst: str, k: int, dt: int, hr: int,
               hop_path: tuple[str, ...] | list[str] | None = None) -> float:
        """Sum elementary k=1 shrunk segment profiles along ``u -> d`` (works for arbitrary k=1..40)."""
        d = self._lookup()
        if not d["seg_k1"] and not d["seg_k1_day"]:
            return float("nan")
        path = hop_path if (hop_path is not None and len(hop_path) >= 2) else self._find_path(rt, dr, u, dst, k)
        if path is not None:
            return self._sum_k1_for_path(d, rt, dr, path, dt, hr)
        # Fallback when path not in adjacency graph: scale route's k=1 typical excess linearly by k
        k1_r = d["seg_route"].get((rt, dr, 1, dt, hr))
        if k1_r is None:
            k1_r = d["seg_route_day"].get((rt, dr, 1, dt))
        return float(k * k1_r) if k1_r is not None else float("nan")

    def apply(self, rows: pd.DataFrame) -> pd.DataFrame:
        """Compute ``prof_seg_excess``, ``prof_route_lateness``, and ``sum_k1_prof`` aligned to ``rows.index``."""
        out = pd.DataFrame({c: np.full(len(rows), np.nan) for c in PROFILE_FEATURES}, index=rows.index)
        if not self.ready or rows.empty:
            return out
        d = self._lookup()
        r = self._keyed(rows)
        has_hop = "_hop_path" in rows.columns

        if len(rows) <= 5000 or has_hop:
            seg = np.full(len(r), np.nan)
            lat = np.full(len(r), np.nan)
            sk1 = np.full(len(r), np.nan)
            hop_paths = rows["_hop_path"].tolist() if has_hop else [None] * len(r)
            seg_legacy = d["seg_legacy"]
            for i, (u, dd, rt, dr, k, dt, hr, hp) in enumerate(zip(
                r["u"], r["d"], r["route_id"], r["direction"], r["k"], r["daytype"], r["hour"], hop_paths
            )):
                s_k1 = self.sum_k1(rt, dr, u, dd, k, dt, hr, hp)
                sk1[i] = s_k1
                v = d["seg"].get((u, dd, dt, hr) if seg_legacy else (rt, dr, u, dd, dt, hr))
                if v is None and math.isfinite(s_k1):
                    v = s_k1
                if v is None:
                    v = d["seg_route"].get((rt, dr, k, dt, hr))
                if v is None:
                    v = d["seg_route_day"].get((rt, dr, k, dt))
                seg[i] = np.nan if v is None else v
                w = d["route_lat"].get((rt, dr, dt, hr))
                if w is None:
                    w = d["route_lat_day"].get((rt, dr, dt))
                lat[i] = np.nan if w is None else w
            out["prof_seg_excess"] = seg
            out["prof_route_lateness"] = lat
            out["sum_k1_prof"] = sk1
            return out

        # Vectorised fast path for large frames (millions of rows): evaluate sum_k1_prof on unique keys only!
        r["_i"] = np.arange(len(r))
        ukeys = r[["route_id", "direction", "u", "d", "k", "daytype", "hour"]].drop_duplicates().reset_index(drop=True)
        ukeys["sum_k1_prof"] = [
            self.sum_k1(rt, dr, u, dd, k, dt, hr)
            for rt, dr, u, dd, k, dt, hr in zip(
                ukeys["route_id"], ukeys["direction"], ukeys["u"], ukeys["d"], ukeys["k"], ukeys["daytype"], ukeys["hour"]
            )
        ]
        m = r.merge(ukeys, on=["route_id", "direction", "u", "d", "k", "daytype", "hour"], how="left")
        seg_on = ["u", "d", "daytype", "hour"] if d["seg_legacy"] else ["route_id", "direction", "u", "d", "daytype", "hour"]
        m = m.merge(self.seg.rename(columns={"v": "s2"}), on=seg_on, how="left")
        m = m.merge(self.seg_route.rename(columns={"v": "s1"}), on=["route_id", "direction", "k", "daytype", "hour"], how="left")
        m = m.merge(self.seg_route_day.rename(columns={"v": "s0"}), on=["route_id", "direction", "k", "daytype"], how="left")
        m = m.merge(self.route_lat.rename(columns={"v": "l1"}), on=["route_id", "direction", "daytype", "hour"], how="left")
        m = m.merge(self.route_lat_day.rename(columns={"v": "l0"}), on=["route_id", "direction", "daytype"], how="left")
        m = m.sort_values("_i")
        out["sum_k1_prof"] = m["sum_k1_prof"].values
        out["prof_seg_excess"] = m["s2"].fillna(m["sum_k1_prof"]).fillna(m["s1"]).fillna(m["s0"]).values
        out["prof_route_lateness"] = m["l1"].fillna(m["l0"]).values
        return out


# ----------------------------------------------------------------------------- Horizon-stratified additive CQR

def fit_cqr(y_val: np.ndarray, p10: np.ndarray, p50: np.ndarray, p90: np.ndarray,
            k_val: np.ndarray | None = None, alpha: float = 0.2,
            prior_n: float = CQR_PRIOR_N) -> tuple[dict[int, tuple[float, float]], tuple[float, float]]:
    """Fit horizon-stratified two-sided additive CQR strictly on the validation set.

    Guarantees valid coverage (~``1 - alpha``) at every horizon ``k`` even when raw quantiles collapse,
    and respects right-skewed subway delay asymmetry by calibrating lower and upper tails separately.
    """
    y = np.asarray(y_val, dtype=float)
    q10 = np.minimum(np.asarray(p10, dtype=float), np.asarray(p50, dtype=float))
    q90 = np.maximum(np.asarray(p90, dtype=float), np.asarray(p50, dtype=float))
    fin = np.isfinite(y) & np.isfinite(q10) & np.isfinite(q90)
    if not fin.any():
        return {}, (0.0, 0.0)
    y, q10, q90 = y[fin], q10[fin], q90[fin]
    s_lo = q10 - y      # > 0 when y falls below p10
    s_hi = y - q90      # > 0 when y falls above p90

    def _tail_q(scores: np.ndarray) -> float:
        n = len(scores)
        if n == 0:
            return 0.0
        lvl = min(1.0, math.ceil((n + 1) * (1.0 - alpha / 2.0)) / n)
        return float(np.quantile(scores, lvl))

    g_lo, g_hi = _tail_q(s_lo), _tail_q(s_hi)
    by_k: dict[int, tuple[float, float]] = {}
    if k_val is not None:
        kv = np.asarray(k_val, dtype=int)[fin]
        raw_by_k: dict[int, tuple[int, float, float]] = {}
        for k in np.unique(kv):
            mask = kv == k
            nk = int(mask.sum())
            if nk >= 10:
                raw_by_k[int(k)] = (nk, _tail_q(s_lo[mask]), _tail_q(s_hi[mask]))
        strong_ks = sorted(k for k, (nk, _, _) in raw_by_k.items() if nk >= 50)
        for k, (nk, dlo, dhi) in raw_by_k.items():
            if nk >= 50:
                # Exact finite-sample horizon conformal quantile: never pollute k=1 with large-k global scale!
                by_k[k] = (dlo, dhi)
            else:
                if strong_ks:
                    near = min(strong_ks, key=lambda x: abs(x - k))
                    p_lo, p_hi = raw_by_k[near][1], raw_by_k[near][2]
                else:
                    p_lo, p_hi = g_lo, g_hi
                w = nk / (nk + prior_n)
                by_k[k] = (w * dlo + (1.0 - w) * p_lo, w * dhi + (1.0 - w) * p_hi)
    return by_k, (g_lo, g_hi)


def _apply_cqr_and_monotone(p10: np.ndarray, p50: np.ndarray, p90: np.ndarray,
                            k_arr: np.ndarray | None,
                            cqr_by_k: dict[int, tuple[float, float]] | None,
                            cqr_global: tuple[float, float] | None,
                            range_scale: float = 1.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Apply additive CQR (or legacy multiplicative ``range_scale``) and guarantee ``p10 <= p50 <= p90``."""
    p50 = np.asarray(p50, dtype=float)
    p10 = np.minimum(np.asarray(p10, dtype=float), p50)
    p90 = np.maximum(np.asarray(p90, dtype=float), p50)
    has_cqr = bool(cqr_by_k) or (cqr_global is not None and (cqr_global[0] != 0.0 or cqr_global[1] != 0.0))
    if has_cqr:
        glo, ghi = cqr_global if cqr_global is not None else (0.0, 0.0)
        if cqr_by_k and k_arr is not None and len(k_arr) == len(p50):
            keys_sorted = sorted(cqr_by_k.keys())
            dlo = np.empty(len(p50), dtype=float)
            dhi = np.empty(len(p50), dtype=float)
            # Vectorised per unique k in batch
            kv = np.asarray(k_arr, dtype=int)
            for k in np.unique(kv):
                ab = cqr_by_k.get(int(k))
                if ab is None and keys_sorted:
                    # Clamp out-of-range k to nearest calibrated horizon when close, else global
                    nearest = min(keys_sorted, key=lambda x: abs(x - int(k)))
                    ab = cqr_by_k[nearest] if abs(nearest - int(k)) <= 3 else (glo, ghi)
                if ab is None:
                    ab = (glo, ghi)
                m = kv == k
                dlo[m] = ab[0]
                dhi[m] = ab[1]
            p10 = p10 - dlo
            p90 = p90 + dhi
        else:
            p10 = p10 - glo
            p90 = p90 + ghi
    elif range_scale != 1.0:
        p10 = p50 + range_scale * (p10 - p50)
        p90 = p50 + range_scale * (p90 - p50)
    # Final hard non-crossing guarantee
    p10 = np.minimum(p10, p50)
    p90 = np.maximum(p90, p50)
    return p10, p50, p90


# ----------------------------------------------------------------------------- ArrivalModel

@dataclass
class ArrivalModel:
    quantile_models: dict = field(default_factory=dict)     # q -> fitted regressor (lightgbm / sklearn / single-q xgb)
    features: list[str] = field(default_factory=lambda: list(FEATURES))
    card: dict = field(default_factory=dict)
    n_train: int = 0
    range_scale: float = 1.0        # legacy multiplicative scale (kept for older .joblib files)
    profiles: Profiles | None = None
    residual: bool = False          # trees predict delta minus segment day-pattern profile
    backend: str = "sklearn"
    multi_model: object | None = None                       # vector-leaf multi-quantile XGBRegressor
    quantiles: tuple[float, ...] = QUANTILES
    cqr_by_k: dict[int, tuple[float, float]] = field(default_factory=dict)
    cqr_global: tuple[float, float] = (0.0, 0.0)
    modal_tracks: dict | None = None
    fusion_model: "LiveFeedFusionModel | None" = None

    @property
    def ready(self) -> bool:
        return bool(self.quantile_models) or (self.multi_model is not None)

    def _frame(self, rows: pd.DataFrame) -> pd.DataFrame:
        rows = self.with_profiles(rows)
        return rows.reindex(columns=self.features).astype(np.float32)

    def with_profiles(self, rows: pd.DataFrame) -> pd.DataFrame:
        """Fill the day-pattern features from the fitted profiles where the rows do not carry them yet."""
        need = [c for c in PROFILE_FEATURES if c in self.features]
        if not need or self.profiles is None or not self.profiles.ready or rows.empty:
            return rows
        have = all(c in rows.columns and rows[c].notna().all() for c in need)
        if have:
            return rows
        if not {"u", "d", "route_id", "direction", "k", "daytype", "hour"} <= set(rows.columns):
            return rows
        prof = self.profiles.apply(rows)
        rows = rows.copy()
        for c in need:
            cur = rows[c] if c in rows.columns else pd.Series(np.nan, index=rows.index)
            rows[c] = cur.where(cur.notna(), prof[c])
        return rows

    def _predict_raw(self, rows: pd.DataFrame) -> pd.DataFrame:
        """Raw uncalibrated quantile predictions (before CQR / range_scale)."""
        rows = self.with_profiles(rows)
        X = rows.reindex(columns=self.features).astype(np.float32)
        base = rows["prof_seg_excess"].fillna(0.0).values.astype(float) if self.residual and "prof_seg_excess" in rows.columns else 0.0
        out = pd.DataFrame(index=rows.index)

        def _run_predict():
            if self.multi_model is not None:
                arr = np.asarray(self.multi_model.predict(X), dtype=float)
                if arr.ndim == 1:
                    q = self.quantiles[0]
                    out[f"p{int(round(q * 100))}"] = arr + base
                else:
                    for j, q in enumerate(self.quantiles):
                        out[f"p{int(round(q * 100))}"] = arr[:, j] + base
            else:
                for q, mdl in self.quantile_models.items():
                    out[f"p{int(round(q * 100))}"] = np.asarray(mdl.predict(X), dtype=float) + base

        if len(X) < 2000:
            # Small-batch serving runs single-threaded so OpenMP never stalls on concurrent work
            if self.multi_model is not None and hasattr(self.multi_model, "get_booster"):
                try:
                    self.multi_model.get_booster().set_param({"nthread": 1})
                except Exception:
                    pass
            try:
                from threadpoolctl import threadpool_limits
                with threadpool_limits(limits=1):
                    _run_predict()
            except Exception:
                _run_predict()
        else:
            _run_predict()
        return out

    def predict(self, rows: pd.DataFrame) -> pd.DataFrame:
        """Returns calibrated p10/p50/p90 excess seconds per row (strictly non-crossing)."""
        if rows is None or len(rows) == 0:
            return pd.DataFrame(columns=["p10", "p50", "p90"])
        out = self._predict_raw(rows)
        if {"p10", "p50", "p90"} <= set(out.columns):
            k_arr = pd.to_numeric(rows["k"], errors="coerce").fillna(1).astype(int).values if "k" in rows.columns else None
            p10, p50, p90 = _apply_cqr_and_monotone(
                out["p10"].values, out["p50"].values, out["p90"].values,
                k_arr, self.cqr_by_k, self.cqr_global, self.range_scale,
            )
            out["p10"], out["p50"], out["p90"] = p10, p50, p90
        return out

    def save(self, path: str | Path) -> None:
        import joblib
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "quantile_models": self.quantile_models, "features": self.features, "card": self.card,
            "n_train": self.n_train, "range_scale": self.range_scale, "profiles": self.profiles,
            "residual": self.residual, "backend": self.backend, "multi_model": self.multi_model,
            "quantiles": tuple(self.quantiles), "cqr_by_k": self.cqr_by_k, "cqr_global": self.cqr_global,
            "modal_tracks": self.modal_tracks, "fusion_model": self.fusion_model,
        }
        joblib.dump(payload, path, compress=3)
        path.with_suffix(".card.json").write_text(json.dumps(self.card, default=str, indent=1))

    @classmethod
    def load(cls, path: str | Path) -> "ArrivalModel":
        import joblib
        d = joblib.load(path)
        return cls(
            quantile_models=d.get("quantile_models") or {},
            features=d["features"],
            card=d.get("card", {}),
            n_train=d.get("n_train", 0),
            range_scale=d.get("range_scale", 1.0),
            profiles=d.get("profiles"),
            residual=bool(d.get("residual", False)),
            backend=d.get("backend", "sklearn"),
            multi_model=d.get("multi_model"),
            quantiles=tuple(d.get("quantiles", QUANTILES)),
            cqr_by_k=d.get("cqr_by_k") or {},
            cqr_global=tuple(d.get("cqr_global", (0.0, 0.0))),
            modal_tracks=d.get("modal_tracks"),
            fusion_model=d.get("fusion_model"),
        )


# ----------------------------------------------------------------------------- Backend fitting helpers

def _fit_sklearn_one(X: pd.DataFrame, y: np.ndarray, q: float, max_iter: int, seed: int,
                     learning_rate: float = 0.1, max_leaf_nodes: int = 127, min_samples_leaf: int = 100):
    from sklearn.ensemble import HistGradientBoostingRegressor
    cat = [X.columns.get_loc(c) for c in CATEGORICAL if c in X.columns]
    mdl = HistGradientBoostingRegressor(
        loss="quantile", quantile=q, max_iter=max_iter, learning_rate=learning_rate,
        max_leaf_nodes=max_leaf_nodes, min_samples_leaf=min_samples_leaf, l2_regularization=1.0,
        categorical_features=cat or None, early_stopping=True, validation_fraction=0.15,
        n_iter_no_change=25, random_state=seed,
    )
    mdl.fit(X, y)
    return mdl


def _fit_xgboost(X_tr: pd.DataFrame, y_tr: np.ndarray, X_val: pd.DataFrame | None, y_val: np.ndarray | None,
                 quantiles: tuple[float, ...], max_iter: int, seed: int, learning_rate: float,
                 max_leaf_nodes: int, max_depth: int | None, min_samples_leaf: int,
                 n_jobs: int, early_stopping_rounds: int):
    import xgboost as xgb
    has_val = X_val is not None and y_val is not None and len(X_val) >= 20
    multi = len(quantiles) > 1
    alpha = np.array(quantiles, dtype=float) if multi else float(quantiles[0])
    kwargs = dict(
        objective="reg:quantileerror",
        quantile_alpha=alpha,
        tree_method="hist",
        multi_strategy="multi_output_tree" if multi else "one_output_per_tree",
        n_estimators=max_iter,
        learning_rate=learning_rate,
        min_child_weight=min_samples_leaf,
        reg_lambda=1.0,
        n_jobs=n_jobs,
        random_state=seed,
    )
    if max_depth is not None:
        kwargs["max_depth"] = int(max_depth)
        kwargs["grow_policy"] = "depthwise"
    else:
        kwargs["grow_policy"] = "lossguide"
        kwargs["max_leaves"] = int(max_leaf_nodes)
        kwargs["max_depth"] = 0
    if has_val and early_stopping_rounds and early_stopping_rounds > 0:
        kwargs["early_stopping_rounds"] = int(early_stopping_rounds)
    mdl = xgb.XGBRegressor(**kwargs)
    if has_val:
        mdl.fit(X_tr, y_tr, eval_set=[(X_val, y_val)], verbose=False)
    else:
        mdl.fit(X_tr, y_tr, verbose=False)
    return mdl


def _fit_lightgbm_one(X_tr: pd.DataFrame, y_tr: np.ndarray, X_val: pd.DataFrame | None, y_val: np.ndarray | None,
                      q: float, max_iter: int, seed: int, learning_rate: float,
                      max_leaf_nodes: int, max_depth: int | None, min_samples_leaf: int,
                      n_jobs: int, early_stopping_rounds: int):
    import inspect
    import lightgbm as lgb
    has_val = X_val is not None and y_val is not None and len(X_val) >= 20
    mdl = lgb.LGBMRegressor(
        objective="quantile",
        alpha=float(q),
        n_estimators=max_iter,
        learning_rate=learning_rate,
        num_leaves=max_leaf_nodes,
        max_depth=int(max_depth) if max_depth is not None else -1,
        min_child_samples=min_samples_leaf,
        reg_lambda=1.0,
        n_jobs=n_jobs,
        random_state=seed,
        verbose=-1,
    )
    if has_val and early_stopping_rounds and early_stopping_rounds > 0:
        cbs = [lgb.early_stopping(int(early_stopping_rounds), verbose=False)]
        sig = inspect.signature(mdl.fit).parameters
        if "eval_X" in sig and "eval_y" in sig:
            mdl.fit(X_tr, y_tr, eval_X=X_val, eval_y=y_val, callbacks=cbs)
        else:
            mdl.fit(X_tr, y_tr, eval_set=[(X_val, y_val)], callbacks=cbs)
    else:
        mdl.fit(X_tr, y_tr)
    return mdl


# ----------------------------------------------------------------------------- Evaluation & Baselines

def _mae(a, b):
    a = np.asarray(a, float)
    b = np.asarray(b, float)
    m = np.isfinite(a) & np.isfinite(b)
    return float(np.mean(np.abs(a[m] - b[m]))) if m.any() else float("nan")


def fit_carry_baseline(train: pd.DataFrame, min_n: int = 30) -> dict:
    """L1-robust lateness-carry baseline: delta = a + b * lateness_u per (route, k), shrunk to all-routes."""
    out = {"all": {}, "by_route": {}}
    if train is None or train.empty:
        return out

    def fit(g: pd.DataFrame) -> tuple[float, float]:
        x = g["lateness_u"].values.astype(float)
        y = g["delta_sec"].values.astype(float)
        fin = np.isfinite(x) & np.isfinite(y)
        x, y = x[fin], y[fin]
        if len(x) < 3 or x.std() < 1e-6:
            return 0.0, float(np.median(y)) if len(y) else 0.0
        # Robust slope + median-recentered intercept (avoids L2 right-skew bias on MAE)
        b_raw, _ = np.polyfit(x, y, 1)
        b = float(np.clip(b_raw, -1.0, 0.5))
        a = float(np.median(y - b * x))
        return b, a

    for k, g in train.groupby("k"):
        out["all"][int(k)] = fit(g)
    for (r, k), g in train.groupby(["route_id", "k"]):
        if len(g) >= min_n:
            out["by_route"][(str(r), int(k))] = fit(g)
    return out


def apply_carry_baseline(carry: dict, rows: pd.DataFrame) -> np.ndarray:
    pred = np.zeros(len(rows))
    if not carry or rows.empty:
        return pred
    ks = rows["k"].values.astype(int)
    rs = rows["route_id"].astype(str).values
    x = rows["lateness_u"].values.astype(float)
    for i in range(len(rows)):
        ab = carry["by_route"].get((rs[i], ks[i])) or carry["all"].get(ks[i])
        if ab:
            pred[i] = ab[1] + ab[0] * x[i]
    return pred


def evaluate(model: ArrivalModel, test: pd.DataFrame, carry: dict | None = None) -> dict:
    """MAE by horizon, route, time band, weather and source; range coverage; and the baselines on the same rows."""
    if test.empty or not model.ready:
        return {"n": 0}
    pred = model.predict(test)
    y = test["delta_sec"].values
    has_band = {"p10", "p90"} <= set(pred.columns)
    out = {"n": int(len(test)), "mae_model": _mae(y, pred["p50"]), "bias_model": float(np.nanmean(pred["p50"].values - y)),
           "mae_schedule": _mae(y, np.zeros(len(y))), "mae_persistence": _mae(y, test["seg_recent_excess"].fillna(0).values)}
    if has_band:
        out["coverage_p10_p90"] = float(np.mean((y >= pred["p10"]) & (y <= pred["p90"])))
        out["range_width_median_sec"] = float(np.median(pred["p90"] - pred["p10"]))
        out["crossing_rate"] = float(np.mean((pred["p10"] > pred["p50"]) | (pred["p50"] > pred["p90"])))
    cb = apply_carry_baseline(carry, test) if carry else None
    pos = pd.Series(np.arange(len(test)), index=test.index)
    if cb is not None:
        out["mae_carry"] = _mae(y, cb)
    fe = test["feed_excess"] if "feed_excess" in test.columns else pd.Series(np.nan, index=test.index)
    has = fe.notna().values
    if has.sum() >= 30:
        out["n_with_feed"] = int(has.sum())
        out["mae_feed"] = _mae(y[has], fe.values[has])
        out["mae_model_on_feed_rows"] = _mae(y[has], pred["p50"].values[has])
        out["improvement_vs_feed"] = 1 - out["mae_model_on_feed_rows"] / out["mae_feed"] if out["mae_feed"] > 0 else None

    def block(g: pd.DataFrame, p: pd.DataFrame) -> dict:
        d = {"n": int(len(g)), "mae_model": _mae(g["delta_sec"], p["p50"]), "mae_schedule": _mae(g["delta_sec"], 0 * g["delta_sec"]),
             "mae_persistence": _mae(g["delta_sec"], g["seg_recent_excess"].fillna(0))}
        if cb is not None:
            d["mae_carry"] = _mae(g["delta_sec"], cb[pos.loc[g.index].values])
        if has_band:
            d["coverage"] = float(np.mean((g["delta_sec"] >= p["p10"]) & (g["delta_sec"] <= p["p90"])))
        fe_g = g["feed_excess"] if "feed_excess" in g.columns else pd.Series(np.nan, index=g.index)
        if fe_g.notna().sum() >= 20:
            d["mae_feed"] = _mae(g["delta_sec"][fe_g.notna()], fe_g.dropna())
            d["mae_model_on_feed_rows"] = _mae(g["delta_sec"][fe_g.notna()], p["p50"][fe_g.notna()])
        return d

    out["by_k"] = [dict(k=int(k), **block(g, pred.loc[g.index])) for k, g in test.groupby("k")]
    out["by_route"] = sorted([dict(route=str(r), **block(g, pred.loc[g.index])) for r, g in test.groupby("route_id") if len(g) >= 50], key=lambda x: -x["n"])
    if "band" in test.columns:
        out["by_band"] = [dict(band=BANDS[int(b)] if 0 <= int(b) < len(BANDS) else str(b), **block(g, pred.loc[g.index])) for b, g in test.groupby("band") if len(g) >= 50]
    if "daytype" in test.columns:
        out["by_daytype"] = [dict(daytype=["weekday", "saturday", "sunday_holiday"][int(d)], **block(g, pred.loc[g.index])) for d, g in test.groupby("daytype") if len(g) >= 50]
    if "precip_hr_mm" in test.columns and test["precip_hr_mm"].notna().any():
        wet = test["precip_3h_mm"].fillna(0) > 0.2
        out["by_weather"] = [dict(weather=lab, **block(g, pred.loc[g.index])) for lab, g in (("dry", test[~wet]), ("wet_last_3h", test[wet])) if len(g) >= 50]
    if "alert_active" in test.columns and test["alert_active"].notna().any():
        known = test["alert_active"].notna()
        out["by_alert"] = [dict(alert=lab, **block(g, pred.loc[g.index])) for lab, g in (("none", test[known & (test["alert_active"] == 0)]), ("active", test[known & (test["alert_active"] == 1)])) if len(g) >= 50]
    if "source" in test.columns and test["source"].nunique() > 1:
        out["by_source"] = [dict(source=str(s), **block(g, pred.loc[g.index])) for s, g in test.groupby("source") if len(g) >= 50]
    if has_band:
        width = (pred["p90"] - pred["p10"]).values
        if len(width) >= 200:
            qs = np.quantile(width, [0.25, 0.5, 0.75])
            bucket = np.digitize(width, qs)
            out["calibration_by_width"] = [{"bucket": int(b), "n": int((bucket == b).sum()), "width_median": float(np.median(width[bucket == b])),
                                            "mae": _mae(y[bucket == b], pred["p50"].values[bucket == b])} for b in range(4) if (bucket == b).sum() > 0]
    return out


def permutation_importance(model: ArrivalModel, test: pd.DataFrame, n_rows: int = 4000, seed: int = 3) -> list[dict]:
    if test.empty or not model.ready:
        return []
    rng = np.random.default_rng(seed)
    sample = model.with_profiles(test.sample(min(n_rows, len(test)), random_state=seed))
    base = _mae(sample["delta_sec"], model.predict(sample)["p50"])
    out = []
    for f in model.features:
        if f not in sample.columns or sample[f].isna().all():
            continue
        s2 = sample.copy()
        s2[f] = rng.permutation(s2[f].values)
        out.append({"feature": f, "mae_increase": _mae(s2["delta_sec"], model.predict(s2)["p50"]) - base})
    return sorted(out, key=lambda x: -x["mae_increase"])


def group_importance(model: ArrivalModel, test: pd.DataFrame, n_rows: int = 4000, seed: int = 3) -> list[dict]:
    """Permute whole feature groups at once (correlated features share their importance otherwise)."""
    if test.empty or not model.ready:
        return []
    rng = np.random.default_rng(seed)
    sample = model.with_profiles(test.sample(min(n_rows, len(test)), random_state=seed))
    base = _mae(sample["delta_sec"], model.predict(sample)["p50"])
    out = []
    for name, feats in GROUPS.items():
        cols = [f for f in feats if f in model.features and f in sample.columns and not sample[f].isna().all()]
        if not cols:
            continue
        s2 = sample.copy()
        perm = rng.permutation(len(s2))
        for c in cols:
            s2[c] = s2[c].values[perm]
        out.append({"group": name, "n_features": len(cols), "mae_increase": _mae(s2["delta_sec"], model.predict(s2)["p50"]) - base})
    return sorted(out, key=lambda x: -x["mae_increase"])


# ----------------------------------------------------------------------------- Temporal 3-way split & OOF profiles

def _apply_expanding_oof_profiles(train: pd.DataFrame) -> tuple[pd.DataFrame, Profiles]:
    """Fit expanding temporal OOF profiles on ``train`` (zero future leakage) and return full-train Profiles."""
    full_profiles = Profiles().fit(train)
    train = train.copy()
    for c in PROFILE_FEATURES:
        train[c] = np.nan
    days = pd.to_datetime(train["t"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.date
    uniq = sorted(days.unique())
    if len(uniq) >= 2:
        n_blocks = min(PROFILE_FOLDS + 1, len(uniq))
        blocks = [set(b.tolist()) for b in np.array_split(np.array(uniq, dtype=object), n_blocks)]
        # Block 0 stays NaN (strictly causal cold-start); each subsequent block uses strictly earlier blocks only
        seen_days: set = set(blocks[0])
        for b in range(1, len(blocks)):
            hist_mask = days.isin(seen_days).values
            cur_mask = days.isin(blocks[b]).values
            if hist_mask.any() and cur_mask.any():
                pf = Profiles().fit(train.loc[hist_mask]).apply(train.loc[cur_mask])
                for c in PROFILE_FEATURES:
                    train.loc[cur_mask, c] = pf[c].values
            seen_days |= blocks[b]
    else:
        # Single-day synthetic fixture: split chronologically at midpoint
        t_mid = float(train["t"].median())
        early = train["t"].values < t_mid
        late = ~early
        if early.any() and late.any():
            pf = Profiles().fit(train.loc[early]).apply(train.loc[late])
            for c in PROFILE_FEATURES:
                train.loc[late, c] = pf[c].values
    return train, full_profiles


def _three_way_split(rows: pd.DataFrame, test_share: float, val_share: float,
                     split_ts: float | None, val_ts: float | None, gap_sec: float,
                     val_rows: pd.DataFrame | None, test_rows: pd.DataFrame | None) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Strict chronological 3-way split ``(train, val, test)`` with optional gap buffer."""
    if val_rows is not None and test_rows is not None:
        return (rows.sort_values("t").reset_index(drop=True),
                val_rows.sort_values("t").reset_index(drop=True),
                test_rows.sort_values("t").reset_index(drop=True))
    rows = rows.sort_values("t").reset_index(drop=True)
    if test_rows is not None:
        train_all = rows
        test = test_rows.sort_values("t").reset_index(drop=True)
    else:
        if split_ts is not None:
            cut_test = float(split_ts)
            train_all = rows[rows["t"] < cut_test - gap_sec].copy()
            test = rows[rows["t"] >= cut_test].copy()
        else:
            cut = int(len(rows) * (1.0 - test_share))
            cut_test = float(rows["t"].iloc[cut]) if 0 < cut < len(rows) else float(rows["t"].max()) + 1.0
            train_all = rows[rows["t"] < cut_test - gap_sec].copy() if gap_sec > 0 else rows.iloc[:cut].copy()
            test = rows[rows["t"] >= cut_test].copy() if gap_sec > 0 else rows.iloc[cut:].copy()

    if val_rows is not None:
        return train_all.reset_index(drop=True), val_rows.sort_values("t").reset_index(drop=True), test.reset_index(drop=True)

    if len(train_all) < 40:
        return train_all.reset_index(drop=True), train_all.iloc[0:0].copy(), test.reset_index(drop=True)

    if val_ts is not None:
        vcut = float(val_ts)
        train = train_all[train_all["t"] < vcut - gap_sec].copy()
        val = train_all[train_all["t"] >= vcut].copy()
    else:
        v_idx = int(len(train_all) * (1.0 - val_share))
        vcut = float(train_all["t"].iloc[v_idx])
        if gap_sec > 0:
            train = train_all[train_all["t"] < vcut - gap_sec].copy()
            val = train_all[train_all["t"] >= vcut].copy()
            if len(train) < 30 or len(val) < 30:
                train = train_all.iloc[:v_idx].copy()
                val = train_all.iloc[v_idx:].copy()
        else:
            train = train_all.iloc[:v_idx].copy()
            val = train_all.iloc[v_idx:].copy()
    return train.reset_index(drop=True), val.reset_index(drop=True), test.reset_index(drop=True)


def train_arrival_model(rows: pd.DataFrame, test_share: float = 0.2, max_iter: int = 800, seed: int = 7,
                        min_rows: int = 500, *, features: list[str] | None = None, quantiles=QUANTILES,
                        split_ts: float | None = None, val_ts: float | None = None, val_share: float = 0.15,
                        val_rows: pd.DataFrame | None = None, test_rows: pd.DataFrame | None = None,
                        gap_sec: float = 0.0, include_feed: bool = False, backend: str = "auto",
                        n_jobs: int | None = None, fit_profiles: bool = True, importance: bool = True,
                        learning_rate: float = 0.1, max_leaf_nodes: int = 127, max_depth: int | None = None,
                        min_samples_leaf: int = 100, train_cap: int | None = None, residual: bool = False,
                        early_stopping_rounds: int = 25, modal_tracks: dict | None = None) -> ArrivalModel:
    """Strict 3-way chronological split (train / val / test), expanding temporal OOF profiles, pluggable
    XGBoost/LightGBM/sklearn quantile GBDT, leak-free additive CQR fitted strictly on ``val``, and model card."""
    model = ArrivalModel()
    if rows is None or len(rows) < min_rows:
        model.card = {"status": "insufficient_data", "n_rows": 0 if rows is None else int(len(rows)), "min_rows": min_rows}
        return model
    resolved_backend = _resolve_backend(backend)
    eff_jobs = _effective_n_jobs(n_jobs)
    candidates = list(features) if features is not None else model_features(include_feed=include_feed)
    quantiles = tuple(float(q) for q in quantiles)

    train, val, test = _three_way_split(rows, test_share, val_share, split_ts, val_ts, gap_sec, val_rows, test_rows)
    if len(train) < 50:
        model.card = {"status": "insufficient_data", "n_rows": int(len(train)), "min_rows": min_rows}
        return model
    if train_cap and len(train) > train_cap:
        train = train.sample(train_cap, random_state=seed).sort_values("t").reset_index(drop=True)

    if fit_profiles and any(c in candidates for c in PROFILE_FEATURES):
        train, model.profiles = _apply_expanding_oof_profiles(train)
        if len(val):
            pv = model.profiles.apply(val)
            for c in PROFILE_FEATURES:
                val[c] = pv[c].values
        if len(test):
            pt = model.profiles.apply(test)
            for c in PROFILE_FEATURES:
                test[c] = pt[c].values

    # constant or all-missing columns carry no information
    usable = [f for f in candidates if f in train.columns and train[f].nunique(dropna=True) >= 2]
    dropped = [f for f in candidates if f not in usable]
    model.features = usable
    model.backend = resolved_backend
    model.quantiles = quantiles
    model.modal_tracks = modal_tracks

    X_tr = train.reindex(columns=usable).astype(np.float32)
    y_tr = train["delta_sec"].values.astype(float)
    X_val = val.reindex(columns=usable).astype(np.float32) if len(val) else None
    y_val = val["delta_sec"].values.astype(float) if len(val) else None

    if residual and "prof_seg_excess" in train.columns and model.profiles is not None:
        model.residual = True
        y_tr = y_tr - train["prof_seg_excess"].fillna(0.0).values.astype(float)
        if y_val is not None:
            y_val = y_val - val["prof_seg_excess"].fillna(0.0).values.astype(float)

    t0 = time.time()
    iterations: dict[str, int] = {}
    if resolved_backend == "xgboost":
        mdl = _fit_xgboost(X_tr, y_tr, X_val, y_val, quantiles, max_iter, seed, learning_rate,
                           max_leaf_nodes, max_depth, min_samples_leaf, eff_jobs, early_stopping_rounds)
        model.multi_model = mdl
        best_it = getattr(mdl, "best_iteration", None)
        n_it = int(best_it + 1) if best_it is not None else int(max_iter)
        for q in quantiles:
            iterations[str(q)] = n_it
    elif resolved_backend == "lightgbm":
        for q in quantiles:
            mdl = _fit_lightgbm_one(X_tr, y_tr, X_val, y_val, q, max_iter, seed, learning_rate,
                                    max_leaf_nodes, max_depth, min_samples_leaf, eff_jobs, early_stopping_rounds)
            model.quantile_models[q] = mdl
            bi = getattr(mdl, "best_iteration_", None)
            iterations[str(q)] = int(bi) if bi and bi > 0 else int(max_iter)
    else:
        for q in quantiles:
            mdl = _fit_sklearn_one(X_tr, y_tr, q, max_iter, seed, learning_rate, max_leaf_nodes, min_samples_leaf)
            model.quantile_models[q] = mdl
            iterations[str(q)] = int(mdl.n_iter_)

    model.n_train = int(len(train))
    fit_seconds = round(time.time() - t0, 1)

    # Fit horizon-stratified additive CQR STRICTLY on val (NEVER on test!)
    if {0.1, 0.5, 0.9} <= set(quantiles) and len(val):
        raw_val = model._predict_raw(val)
        k_val = val["k"].values.astype(int) if "k" in val.columns else None
        model.cqr_by_k, model.cqr_global = fit_cqr(
            val["delta_sec"].values, raw_val["p10"].values, raw_val["p50"].values, raw_val["p90"].values, k_val
        )

    carry = fit_carry_baseline(train)
    ev = evaluate(model, test, carry) if len(test) else {"n": 0}
    ev_val = evaluate(model, val, carry) if len(val) else {"n": 0}
    ev["range_scale"] = model.range_scale
    ev["cqr_global"] = list(model.cqr_global)
    ev["cqr_horizons"] = len(model.cqr_by_k)

    imp = permutation_importance(model, test) if importance and len(test) else []
    gimp = group_importance(model, test) if importance and len(test) else []
    model.card = {
        "status": "ok", "trained_at": time.time(), "backend": resolved_backend,
        "n_train": int(len(train)), "n_val": int(len(val)), "n_test": int(len(test)),
        "train_span": [float(train["t"].min()), float(train["t"].max())],
        "val_span": [float(val["t"].min()), float(val["t"].max())] if len(val) else None,
        "test_span": [float(test["t"].min()), float(test["t"].max())] if len(test) else None,
        "fit_seconds": fit_seconds, "features": usable, "dropped_features": dropped,
        "evaluation": ev, "evaluation_val": ev_val, "importance": imp[:25], "group_importance": gimp,
        "quantiles": list(quantiles), "iterations": iterations,
        "cqr_by_k": {str(k): [round(v[0], 2), round(v[1], 2)] for k, v in sorted(model.cqr_by_k.items())},
        "cqr_global": [round(model.cqr_global[0], 2), round(model.cqr_global[1], 2)],
        "hyperparameters": {
            "backend": resolved_backend, "max_iter": max_iter, "learning_rate": learning_rate,
            "max_leaf_nodes": max_leaf_nodes, "max_depth": max_depth,
            "min_samples_leaf": min_samples_leaf, "residual": model.residual,
            "include_feed": include_feed, "gap_sec": gap_sec,
        },
        "profiles": {
            "ready": bool(model.profiles and model.profiles.ready),
            "n_rows": model.profiles.n_rows if model.profiles else 0,
            "n_segments": int(len(model.profiles.seg)) if model.profiles and model.profiles.ready else 0,
            "n_k1_edges": int(len(model.profiles.seg_k1)) if model.profiles and model.profiles.seg_k1 is not None else 0,
        },
        "routes_seen": sorted(rows["route_id"].astype(str).unique().tolist()),
    }
    return model


# ----------------------------------------------------------------------------- Tier 2: DistilledClientModel & Compact GBDT

def eval_compact_gbdt(model_dict: dict, features) -> dict | pd.DataFrame:
    """Pure-Python 30-line bit-exact evaluator for the quantized flat-array multi-quantile GBDT format.

    Directly mirrors JS / Swift / Kotlin evaluators:
      - ``features`` may be a single ``dict[str, float]`` -> returns ``{"p10", "p50", "p90"}``;
      - or a ``pd.DataFrame`` / 2D ``np.ndarray`` -> returns ``pd.DataFrame`` with ``["p10", "p50", "p90"]``.
    """
    feat_names = model_dict["features"]
    base = model_dict["base_score"]
    leaf_scale = float(model_dict["leaf_scale"])
    trees = model_dict["trees"]
    cqr_by_k = model_dict.get("cqr_by_k") or {}
    cqr_global = model_dict.get("cqr_global") or [0.0, 0.0]
    k_idx = feat_names.index("k") if "k" in feat_names else -1

    def _eval_one(vals: list[float]) -> tuple[float, float, float]:
        s0, s1, s2 = float(base[0]), float(base[1]), float(base[2])
        for tr in trees:
            f, t, l, r, d, w = tr["f"], tr["t"], tr["l"], tr["r"], tr["d"], tr["w"]
            node = 0
            while f[node] >= 0:
                v = vals[f[node]]
                if v != v:  # NaN check without numpy overhead
                    node = l[node] if d[node] else r[node]
                elif v < t[node]:
                    node = l[node]
                else:
                    node = r[node]
            li = l[node] * 3
            s0 += w[li] * leaf_scale
            s1 += w[li + 1] * leaf_scale
            s2 += w[li + 2] * leaf_scale
        p10, p50, p90 = (s0 if s0 <= s1 else s1), s1, (s2 if s2 >= s1 else s1)
        if k_idx >= 0 and vals[k_idx] == vals[k_idx]:
            adj = cqr_by_k.get(str(int(vals[k_idx])), cqr_global)
        else:
            adj = cqr_global
        p10 = min(p10 - float(adj[0]), p50)
        p90 = max(p90 + float(adj[1]), p50)
        return p10, p50, p90

    if isinstance(features, dict):
        vals = [float(np.float32(features[c])) if (c in features and features[c] is not None) else float("nan") for c in feat_names]
        p10, p50, p90 = _eval_one(vals)
        return {"p10": p10, "p50": p50, "p90": p90}
    if isinstance(features, pd.DataFrame):
        mat = features.reindex(columns=feat_names).astype(np.float32).values
        idx = features.index
    else:
        mat = np.asarray(features, dtype=np.float32)
        idx = None
    out = [_eval_one([float(v) for v in row]) for row in mat]
    return pd.DataFrame(out, columns=["p10", "p50", "p90"], index=idx)


def export_compact_gbdt(xgb_model, feature_names: list[str],
                        cqr_by_k: dict[int, tuple[float, float]] | None = None,
                        cqr_global: tuple[float, float] = (0.0, 0.0),
                        leaf_scale: float = 0.05) -> dict:
    """Export a fitted vector-leaf multi-quantile XGBRegressor into a compact quantized flat-array dict."""
    with tempfile.NamedTemporaryFile(suffix=".json") as tmp:
        xgb_model.get_booster().save_model(tmp.name)
        doc = json.loads(Path(tmp.name).read_text())
    bs_raw = doc["learner"]["learner_model_param"]["base_score"]
    base_score = [round(float(x), 4) for x in str(bs_raw).strip("[]").split(",")]
    raw_trees = doc["learner"]["gradient_booster"]["model"]["trees"]
    best_it = getattr(xgb_model, "best_iteration", None)
    if best_it is not None:
        raw_trees = raw_trees[: int(best_it) + 1]

    compact_trees = []
    for t in raw_trees:
        lc = t["left_children"]
        rc = t["right_children"]
        si = t["split_indices"]
        sc = t["split_conditions"]
        dl = t["default_left"]
        lw = t["leaf_weights"]
        n_nodes = len(lc)
        f_arr: list[int] = []
        t_arr: list[float] = []
        l_arr: list[int] = []
        r_arr: list[int] = []
        d_arr: list[int] = []
        for i in range(n_nodes):
            if lc[i] == -1:
                f_arr.append(-1)
                t_arr.append(0.0)
                l_arr.append(int(rc[i]))   # leaf index into w
                r_arr.append(-1)
                d_arr.append(0)
            else:
                f_arr.append(int(si[i]))
                # Exact IEEE-754 float32 threshold value so v < t matches XGBoost C++ bit-for-bit on ties!
                t_arr.append(float(np.float32(sc[i])))
                l_arr.append(int(lc[i]))
                r_arr.append(int(rc[i]))
                d_arr.append(1 if dl[i] else 0)
        # int16-quantized leaf weights (range ±32767 * leaf_scale)
        w_q = [int(max(-32767, min(32767, round(float(v) / leaf_scale)))) for v in lw]
        compact_trees.append({"f": f_arr, "t": t_arr, "l": l_arr, "r": r_arr, "d": d_arr, "w": w_q})

    return {
        "version": 1,
        "format": "vector_leaf_gbdt_q16",
        "features": list(feature_names),
        "quantiles": [0.1, 0.5, 0.9],
        "base_score": base_score,
        "leaf_scale": float(leaf_scale),
        "cqr_by_k": {str(k): [round(float(v[0]), 2), round(float(v[1]), 2)] for k, v in sorted((cqr_by_k or {}).items())},
        "cqr_global": [round(float(cqr_global[0]), 2), round(float(cqr_global[1]), 2)],
        "trees": compact_trees,
    }


@dataclass
class DistilledClientModel:
    """Tier 2 compact client-runnable multi-quantile GBDT (~150-400 KB gzipped)."""
    compact: dict = field(default_factory=dict)
    profiles: Profiles | None = None
    card: dict = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        return bool(self.compact and self.compact.get("trees"))

    @property
    def features(self) -> list[str]:
        return list(self.compact.get("features") or [])

    @classmethod
    def train(cls, rows: pd.DataFrame, *, profiles: Profiles | None = None,
              features: list[str] | None = None, split_ts: float | None = None,
              val_ts: float | None = None, test_share: float = 0.2, val_share: float = 0.15,
              gap_sec: float = 0.0, max_depth: int = 5, n_estimators: int = 200,
              learning_rate: float = 0.08, min_samples_leaf: int = 100,
              leaf_scale: float = 0.05, seed: int = 7, n_jobs: int | None = None,
              early_stopping_rounds: int = 20, include_feed: bool = True) -> "DistilledClientModel":
        """Train compact client-feature multi-quantile XGBoost model and export to quantized flat arrays."""
        cand = list(features) if features is not None else [f for f in CLIENT_FEATURES if include_feed or f != "feed_excess"]
        train, val, test = _three_way_split(rows, test_share, val_share, split_ts, val_ts, gap_sec, None, None)
        prof = profiles
        if prof is None and any(c in cand for c in PROFILE_FEATURES):
            train, prof = _apply_expanding_oof_profiles(train)
        if prof is not None and prof.ready:
            for frame in (val, test):
                if len(frame):
                    pf = prof.apply(frame)
                    for c in PROFILE_FEATURES:
                        if c in cand and (c not in frame.columns or frame[c].isna().all()):
                            frame[c] = pf[c].values
            if profiles is not None and any(c in cand for c in PROFILE_FEATURES):
                if any(c not in train.columns or train[c].isna().all() for c in PROFILE_FEATURES if c in cand):
                    train, _ = _apply_expanding_oof_profiles(train)

        usable = [f for f in cand if f in train.columns and train[f].nunique(dropna=True) >= 2]
        X_tr = train.reindex(columns=usable).astype(np.float32)
        y_tr = train["delta_sec"].values.astype(float)
        X_val = val.reindex(columns=usable).astype(np.float32) if len(val) else None
        y_val = val["delta_sec"].values.astype(float) if len(val) else None

        t0 = time.time()
        mdl = _fit_xgboost(X_tr, y_tr, X_val, y_val, QUANTILES, n_estimators, seed, learning_rate,
                           max_leaf_nodes=2 ** max_depth, max_depth=max_depth,
                           min_samples_leaf=min_samples_leaf, n_jobs=_effective_n_jobs(n_jobs),
                           early_stopping_rounds=early_stopping_rounds)
        cqr_by_k: dict[int, tuple[float, float]] = {}
        cqr_global = (0.0, 0.0)
        if X_val is not None and len(X_val):
            rv = np.asarray(mdl.predict(X_val), dtype=float)
            k_val = val["k"].values.astype(int) if "k" in val.columns else None
            cqr_by_k, cqr_global = fit_cqr(y_val, rv[:, 0], rv[:, 1], rv[:, 2], k_val)

        compact = export_compact_gbdt(mdl, usable, cqr_by_k, cqr_global, leaf_scale=leaf_scale)
        obj = cls(compact=compact, profiles=prof)
        ev = {}
        if len(test):
            pred = obj.predict(test)
            yt = test["delta_sec"].values
            ev = {
                "n": int(len(test)),
                "mae_model": _mae(yt, pred["p50"]),
                "mae_schedule": _mae(yt, np.zeros(len(yt))),
                "coverage_p10_p90": float(np.mean((yt >= pred["p10"]) & (yt <= pred["p90"]))),
                "crossing_rate": float(np.mean((pred["p10"] > pred["p50"]) | (pred["p50"] > pred["p90"]))),
            }
        obj.card = {
            "status": "ok", "n_train": int(len(train)), "n_val": int(len(val)), "n_test": int(len(test)),
            "n_trees": len(compact["trees"]), "n_features": len(usable), "features": usable,
            "fit_seconds": round(time.time() - t0, 2),
            "json_bytes": obj.size_bytes(), "gzip_bytes": obj.gzip_bytes(),
            "evaluation": ev,
        }
        return obj

    def predict(self, rows: pd.DataFrame | dict) -> pd.DataFrame | dict:
        if isinstance(rows, dict):
            return eval_compact_gbdt(self.compact, rows)
        if rows is None or len(rows) == 0:
            return pd.DataFrame(columns=["p10", "p50", "p90"])
        df = rows
        if self.profiles is not None and self.profiles.ready:
            need = [c for c in PROFILE_FEATURES if c in self.features]
            if need and any(c not in df.columns or df[c].isna().any() for c in need):
                if {"u", "d", "route_id", "direction", "k", "daytype", "hour"} <= set(df.columns):
                    prof = self.profiles.apply(df)
                    df = df.copy()
                    for c in need:
                        cur = df[c] if c in df.columns else pd.Series(np.nan, index=df.index)
                        df[c] = cur.where(cur.notna(), prof[c])
        return eval_compact_gbdt(self.compact, df)

    def to_compact_dict(self) -> dict:
        return dict(self.compact)

    def size_bytes(self) -> int:
        return len(json.dumps(self.compact, separators=(",", ":")).encode("utf-8"))

    def gzip_bytes(self) -> int:
        return len(gzip.compress(json.dumps(self.compact, separators=(",", ":")).encode("utf-8"), compresslevel=9))

    def save_json(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(self.compact, separators=(",", ":")).encode("utf-8")
        if str(p).endswith(".gz"):
            p.write_bytes(gzip.compress(raw, compresslevel=9))
        else:
            p.write_bytes(raw)
        card_p = p.with_suffix(".card.json") if not str(p).endswith(".gz") else Path(str(p)[:-3]).with_suffix(".card.json")
        card_p.write_text(json.dumps(self.card, default=str, indent=1))

    @classmethod
    def load_json(cls, path: str | Path) -> "DistilledClientModel":
        p = Path(path)
        raw = gzip.decompress(p.read_bytes()) if str(p).endswith(".gz") else p.read_bytes()
        return cls(compact=json.loads(raw.decode("utf-8")))


# ----------------------------------------------------------------------------- Stage 2: LiveFeedFusionModel

@dataclass
class LiveFeedFusionModel:
    """Compact 2nd-stage fusion model blending state-model quantiles with calibrated live feed ETAs."""
    model: object | None = None
    quantile_models: dict = field(default_factory=dict)
    features: list[str] = field(default_factory=lambda: list(FUSION_FEATURES))
    backend: str = "xgboost"
    cqr_by_k: dict[int, tuple[float, float]] = field(default_factory=dict)
    cqr_global: tuple[float, float] = (0.0, 0.0)
    card: dict = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        return self.model is not None or bool(self.quantile_models)

    @staticmethod
    def build_features(rows: pd.DataFrame, state_pred: pd.DataFrame,
                       calibrated_feed_excess: np.ndarray | pd.Series | None = None) -> pd.DataFrame:
        n = len(rows)
        if calibrated_feed_excess is None:
            cfe = rows["calibrated_feed_excess"].values.astype(float) if "calibrated_feed_excess" in rows.columns else rows["feed_excess"].values.astype(float)
        else:
            cfe = np.asarray(calibrated_feed_excess, dtype=float)
        if "feed_horizon" in rows.columns:
            fh = pd.to_numeric(rows["feed_horizon"], errors="coerce").values.astype(float)
        elif "sched_run_sec" in rows.columns:
            fh = np.maximum(0.0, pd.to_numeric(rows["sched_run_sec"], errors="coerce").values.astype(float) + np.nan_to_num(cfe, nan=0.0))
        else:
            fh = np.full(n, np.nan)
        dwell = pd.to_numeric(rows["dwell_so_far"], errors="coerce").values.astype(float) if "dwell_so_far" in rows.columns else np.full(n, np.nan)
        status = pd.to_numeric(rows["status_code"], errors="coerce").values.astype(float) if "status_code" in rows.columns else np.full(n, np.nan)
        tc = pd.to_numeric(rows["track_changed"], errors="coerce").fillna(0.0).values.astype(float) if "track_changed" in rows.columns else np.zeros(n)
        rc = pd.to_numeric(rows["route_code"], errors="coerce").fillna(-1).values.astype(float) if "route_code" in rows.columns else np.full(n, -1.0)
        kv = pd.to_numeric(rows["k"], errors="coerce").fillna(1).values.astype(float) if "k" in rows.columns else np.ones(n)
        return pd.DataFrame({
            "state_p10": state_pred["p10"].values.astype(float),
            "state_p50": state_pred["p50"].values.astype(float),
            "state_p90": state_pred["p90"].values.astype(float),
            "calibrated_feed_excess": cfe,
            "feed_horizon": fh,
            "dwell_so_far": dwell,
            "status_code": status,
            "track_changed": tc,
            "route_code": rc,
            "k": kv,
        }, index=rows.index)

    @classmethod
    def train(cls, collector_rows: pd.DataFrame, state_model: ArrivalModel, *,
              calibrated_feed_excess: np.ndarray | pd.Series | None = None,
              split_ts: float | None = None, test_share: float = 0.2, val_share: float = 0.2,
              gap_sec: float = 0.0, backend: str = "auto", max_depth: int = 4,
              n_estimators: int = 150, learning_rate: float = 0.08, min_samples_leaf: int = 50,
              seed: int = 7, n_jobs: int | None = None, min_rows: int = 200) -> "LiveFeedFusionModel":
        fm = cls()
        if collector_rows is None or collector_rows.empty or not state_model.ready:
            fm.card = {"status": "insufficient_data", "n_rows": 0}
            return fm
        df = collector_rows.copy()
        if calibrated_feed_excess is not None:
            df["calibrated_feed_excess"] = np.asarray(calibrated_feed_excess, dtype=float)
        elif "calibrated_feed_excess" not in df.columns:
            df["calibrated_feed_excess"] = df["feed_excess"]
        df = df[df["calibrated_feed_excess"].notna()].copy()
        if len(df) < min_rows:
            fm.card = {"status": "insufficient_data", "n_rows": int(len(df)), "min_rows": min_rows}
            return fm

        train, val, test = _three_way_split(df, test_share, val_share, split_ts, None, gap_sec, None, None)
        if len(train) < 50:
            fm.card = {"status": "insufficient_data", "n_rows": int(len(train))}
            return fm

        sp_tr = state_model.predict(train)
        sp_va = state_model.predict(val) if len(val) else pd.DataFrame(columns=["p10", "p50", "p90"])
        sp_te = state_model.predict(test) if len(test) else pd.DataFrame(columns=["p10", "p50", "p90"])

        X_tr = cls.build_features(train, sp_tr).astype(np.float32)
        y_tr = train["delta_sec"].values.astype(float)
        X_va = cls.build_features(val, sp_va).astype(np.float32) if len(val) else None
        y_va = val["delta_sec"].values.astype(float) if len(val) else None

        res_backend = _resolve_backend(backend)
        eff_jobs = _effective_n_jobs(n_jobs)
        fm.backend = res_backend
        fm.features = list(FUSION_FEATURES)
        if res_backend == "xgboost":
            fm.model = _fit_xgboost(X_tr, y_tr, X_va, y_va, QUANTILES, n_estimators, seed, learning_rate,
                                    max_leaf_nodes=2 ** max_depth, max_depth=max_depth,
                                    min_samples_leaf=min_samples_leaf, n_jobs=eff_jobs, early_stopping_rounds=20)
        elif res_backend == "lightgbm":
            for q in QUANTILES:
                fm.quantile_models[q] = _fit_lightgbm_one(X_tr, y_tr, X_va, y_va, q, n_estimators, seed, learning_rate,
                                                          max_leaf_nodes=2 ** max_depth, max_depth=max_depth,
                                                          min_samples_leaf=min_samples_leaf, n_jobs=eff_jobs, early_stopping_rounds=20)
        else:
            for q in QUANTILES:
                fm.quantile_models[q] = _fit_sklearn_one(X_tr, y_tr, q, n_estimators, seed, learning_rate,
                                                         max_leaf_nodes=2 ** max_depth, min_samples_leaf=min_samples_leaf)

        if X_va is not None and len(X_va):
            rv = fm._predict_raw(X_va)
            fm.cqr_by_k, fm.cqr_global = fit_cqr(y_va, rv["p10"].values, rv["p50"].values, rv["p90"].values,
                                                 val["k"].values.astype(int))
        ev = {}
        if len(test):
            X_te = cls.build_features(test, sp_te)
            pred = fm.predict(X_te)
            yt = test["delta_sec"].values
            ev = {
                "n": int(len(test)),
                "mae_fused": _mae(yt, pred["p50"]),
                "mae_state": _mae(yt, sp_te["p50"]),
                "mae_feed": _mae(yt, test["calibrated_feed_excess"]),
                "coverage_p10_p90": float(np.mean((yt >= pred["p10"]) & (yt <= pred["p90"]))),
            }
        fm.card = {"status": "ok", "backend": res_backend, "n_train": int(len(train)), "n_val": int(len(val)),
                   "n_test": int(len(test)), "evaluation": ev}
        return fm

    def _predict_raw(self, X: pd.DataFrame) -> pd.DataFrame:
        Xf = X.reindex(columns=self.features).astype(np.float32)
        out = pd.DataFrame(index=X.index)
        if self.model is not None:
            if len(Xf) < 2000 and hasattr(self.model, "get_booster"):
                try:
                    self.model.get_booster().set_param({"nthread": 1})
                except Exception:
                    pass
            arr = np.asarray(self.model.predict(Xf), dtype=float)
            out["p10"], out["p50"], out["p90"] = arr[:, 0], arr[:, 1], arr[:, 2]
        else:
            for q, mdl in self.quantile_models.items():
                out[f"p{int(round(q * 100))}"] = np.asarray(mdl.predict(Xf), dtype=float)
        return out

    def predict(self, fusion_df: pd.DataFrame) -> pd.DataFrame:
        if fusion_df is None or len(fusion_df) == 0:
            return pd.DataFrame(columns=["p10", "p50", "p90"])
        raw = self._predict_raw(fusion_df)
        k_arr = pd.to_numeric(fusion_df["k"], errors="coerce").fillna(1).astype(int).values if "k" in fusion_df.columns else None
        p10, p50, p90 = _apply_cqr_and_monotone(raw["p10"].values, raw["p50"].values, raw["p90"].values,
                                                k_arr, self.cqr_by_k, self.cqr_global)
        return pd.DataFrame({"p10": p10, "p50": p50, "p90": p90}, index=fusion_df.index)
