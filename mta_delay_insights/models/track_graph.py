"""Production Spatiotemporal Track-Graph Neural Model (``TrackGraphModel`` / ``TrackGraphNet``).

Promotes the Apple MLX Metal 4 GPU spatiotemporal corridor model into production with:
  1. Native Apple MLX GPU training (``TrackGraphNet``) with Val-only horizon-exact additive
     Conformalized Quantile Regression (``cqr_by_k``) and guaranteed ``0.0%`` quantile crossing.
  2. Zero-MLX Pure-NumPy inference evaluator (``forward_numpy`` / ``predict_numpy``) matching
     MLX FP32 output within ``< 1e-3s`` so serving & CI run identically on any CPU host.
  3. Standard validated ONNX export (``export_onnx``, opset 17, verified with
     ``onnx.checker.check_model``).
  4. Compact FP16 flat-weight binary bundle (``export_fp16_bundle`` / ``load_fp16_bundle`` ->
     ``track_graph_fp16.bin`` + ``track_graph.meta.json``, ~1.1 MB) with magic header
     ``WWTGFP16`` verification and ``< 0.05s`` parity vs FP32 MLX.
  5. Drop-in ``TrackGraphModel`` class matching :class:`ArrivalModel`'s interface
     (``.ready``, ``.features``, ``.predict(rows)``, ``.save(dir)``, ``.load(dir)``,
     ``.card``, ``.profiles``, ``.fusion_model``) for seamless live serving in
     :mod:`mta_delay_insights.realtime.learned`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import struct
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from .arrival import LiveFeedFusionModel, Profiles, _apply_cqr_and_monotone, fit_cqr
from .features import PROFILE_FEATURES
from .physics import merge_junctions_from_records, merge_junctions_to_records

try:
    from scipy.special import erf as _scipy_erf
except ImportError:
    _scipy_erf = None

try:
    import mlx.core as mx
    import mlx.nn as nn
    import mlx.optimizers as optim
    from mlx.utils import tree_flatten
    _HAS_MLX = True
except ImportError:
    mx = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    optim = None  # type: ignore[assignment]
    tree_flatten = None  # type: ignore[assignment]
    _HAS_MLX = False

log = logging.getLogger("mta_delay_insights.models.track_graph")

DEFAULT_MAX_K = 25
TRACK_GRAPH_FP16_MAGIC = b"WWTGFP16"
TRACK_GRAPH_FP16_VERSION = 1
_FP16_HEADER_STRUCT = struct.Struct("<8sII")

# Origin/train-state features (extracted once per (trip_key, u) sequence)
STATE_FEATURE_COLS: list[str] = [
    "lateness_u", "mom1", "mom3",
    "gap_ahead_sec", "gap_behind_sec", "headway_ratio",
    "leader_lateness", "leader_same_route", "leader_mom1",
    "leader2_lateness", "gap_ahead_2", "sched_headway_sec",
    "track_changed", "reconstructed_track_changed",
    "pos_u", "stops_to_end",
    "route_recent_lateness", "net_recent_lateness", "route_arrivals_30",
    "hour_sin", "hour_cos", "daytype", "band", "weekend", "peak", "holiday",
    "temp_c", "precip_3h_mm", "snow_cm", "wind_kmh",
    "alert_active", "planned_active", "alert_n", "alert_age_min", "net_alert_n",
    # Promoted physics state features (0-filled cleanly after z-scaling if absent)
    "trk_gap_ahead", "trk_leader_lateness", "trk_leader_diff_route",
    "trk_leader2_lateness", "trk_gap_ratio",
    "inbound_lateness", "layover_slack", "turnaround_excess",
    "recent_stop_dwell_sec", "headway_excess_sec", "station_activity", "newell_crowding_pressure",
]

# Per-hop corridor features (derived inside build_corridor_sequences)
HOP_FEATURE_NAMES: list[str] = [
    "hop_sched_sec",
    "log_hop_sched_sec",
    "cum_sched_hr",
    "hop_idx_norm",
    "hop_recent_excess",
    "seg_recent_excess",
    "hop_k1_prof",
    "dest_recent_lateness",
    "d_is_last",
    "hop_outdoor",
    "hop_open_cut",
    "hop_cbtc",
    "hop_river",
    "hop_is_merge",
    "hop_merge_pressure",
    "merge_other_max_lateness",
    "outdoor_x_snow",
    "outdoor_x_precip_3h",
    "outdoor_x_freeze",
    "outdoor_x_autumn_wet_leaf",
    "dest_recent_dwell_sec",
]

# Tabular input columns consumed by TrackGraphModel (deliberately excludes feed_excess for clean Stage 2 fusion/blending)
TRACK_GRAPH_INPUT_FEATURES: list[str] = sorted(set(
    STATE_FEATURE_COLS + [
        "k", "sched_run_sec", "downstream_recent_excess", "seg_recent_excess",
        "sum_k1_prof", "dest_recent_lateness", "d_is_last",
        "frac_outdoor_ahead", "frac_open_cut_ahead", "cbtc_frac_ahead",
        "n_river_crossings_ahead", "n_merges_ahead", "merge_pressure_score",
        "merge_other_max_lateness", "outdoor_x_snow", "outdoor_x_precip_3h",
        "outdoor_x_freeze", "outdoor_x_autumn_wet_leaf", "dest_recent_dwell_sec",
    ]
))

_Z75_OVER_Z90 = 0.6744897501960817 / 1.2815515655446004


@dataclass
class TrackGraphConfig:
    max_k: int = DEFAULT_MAX_K
    state_dim: int = len(STATE_FEATURE_COLS)
    hop_dim: int = len(HOP_FEATURE_NAMES)
    n_stops: int = 1024
    n_routes: int = 128
    d_model: int = 128
    d_stop: int = 24
    d_route: int = 16
    conv_dilations: tuple[int, ...] = (1, 2, 4)
    n_attn_layers: int = 2
    n_heads: int = 4
    dropout: float = 0.1
    causal_attn: bool = False
    dtype: str = "float32"


@dataclass
class FeatureScaler:
    mean: np.ndarray
    std: np.ndarray

    @classmethod
    def fit(cls, x: np.ndarray, mask: np.ndarray | None = None) -> "FeatureScaler":
        arr = np.asarray(x, dtype=np.float64)
        if mask is not None:
            m = np.asarray(mask, dtype=bool)
            flat = arr[m] if m.any() else arr.reshape(-1, arr.shape[-1])
        else:
            flat = arr.reshape(-1, arr.shape[-1])
        with np.errstate(all="ignore"):
            has_fin = np.isfinite(flat).any(axis=0)
            mu = np.zeros(flat.shape[1], dtype=np.float64)
            sd = np.ones(flat.shape[1], dtype=np.float64)
            if has_fin.any():
                mu[has_fin] = np.nanmean(flat[:, has_fin], axis=0)
                sd[has_fin] = np.nanstd(flat[:, has_fin], axis=0)
        mu = np.where(np.isfinite(mu), mu, 0.0)
        sd = np.where(np.isfinite(sd) & (sd > 1e-5), sd, 1.0)
        return cls(mean=mu.astype(np.float32), std=sd.astype(np.float32))

    def transform(self, x: np.ndarray, clip: float = 10.0) -> np.ndarray:
        arr = np.asarray(x, dtype=np.float32)
        out = (arr - self.mean) / self.std
        out = np.where(np.isfinite(out), out, 0.0)
        return np.clip(out, -clip, clip).astype(np.float32)

    def to_dict(self) -> dict:
        return {"mean": [float(v) for v in self.mean], "std": [float(v) for v in self.std]}

    @classmethod
    def from_dict(cls, d: dict) -> "FeatureScaler":
        return cls(mean=np.asarray(d["mean"], dtype=np.float32), std=np.asarray(d["std"], dtype=np.float32))


@dataclass
class CorridorVocab:
    stop_to_id: dict[str, int] = field(default_factory=lambda: {"<UNK>": 0})
    route_to_id: dict[str, int] = field(default_factory=lambda: {"<UNK>": 0})

    @classmethod
    def fit(cls, df: pd.DataFrame) -> "CorridorVocab":
        stops = sorted(set(df["u"].astype(str).unique()).union(set(df["d"].astype(str).unique())))
        stop_to_id = {"<UNK>": 0}
        for i, s in enumerate(stops, start=1):
            stop_to_id[s] = i
        dr = df["direction"].fillna("").astype(str) if "direction" in df.columns else pd.Series("", index=df.index)
        rt_dir = (df["route_id"].astype(str) + "_" + dr).unique()
        route_to_id = {"<UNK>": 0}
        for i, r in enumerate(sorted(rt_dir), start=1):
            route_to_id[r] = i
        return cls(stop_to_id=stop_to_id, route_to_id=route_to_id)

    def encode_stop(self, s: str) -> int:
        return self.stop_to_id.get(str(s), 0)

    def encode_route(self, route_id: str, direction: str) -> int:
        return self.route_to_id.get(f"{route_id}_{direction}", 0)

    def to_dict(self) -> dict:
        return {"stop_to_id": self.stop_to_id, "route_to_id": self.route_to_id}

    @classmethod
    def from_dict(cls, d: dict) -> "CorridorVocab":
        return cls(stop_to_id=dict(d["stop_to_id"]), route_to_id=dict(d["route_to_id"]))


@dataclass
class CorridorDataset:
    """Packed corridor sequences for MLX GPU, Pure-NumPy, or ONNX evaluation."""
    train_state: np.ndarray     # (N, D_state) float32
    hop_feats: np.ndarray       # (N, K, D_hop) float32
    origin_stop_id: np.ndarray  # (N,) int32
    hop_stop_ids: np.ndarray    # (N, K) int32
    route_dir_id: np.ndarray    # (N,) int32
    sched_hop_sec: np.ndarray   # (N, K) float32
    targets: np.ndarray         # (N, K) float32
    target_mask: np.ndarray     # (N, K) float32
    seq_t: np.ndarray           # (N,) float64
    row_seq_idx: np.ndarray     # (M,) int32
    row_hop_idx: np.ndarray     # (M,) int32
    row_orig_k: np.ndarray      # (M,) int32
    max_k: int

    @property
    def n_sequences(self) -> int:
        return int(len(self.train_state))

    def valid_mask(self) -> np.ndarray:
        if self.n_sequences == 0:
            return np.zeros((0, self.max_k), dtype=np.float32)
        ks = np.arange(1, self.max_k + 1, dtype=np.float32)[None, :]
        vlen = np.where(self.target_mask > 0.5, ks, 0.0).max(axis=1, keepdims=True)
        return (ks <= np.maximum(vlen, 1.0)).astype(np.float32)


def build_corridor_sequences(
    df: pd.DataFrame,
    vocab: CorridorVocab,
    *,
    max_k: int = DEFAULT_MAX_K,
    state_scaler: FeatureScaler | None = None,
    hop_scaler: FeatureScaler | None = None,
    fit_scalers: bool = False,
) -> tuple[CorridorDataset, FeatureScaler, FeatureScaler]:
    """Pack tabular ``(trip_key, u, d, k)`` rows into padded ``(N_seq, K, D)`` corridor tensors."""
    if df is None or df.empty:
        empty_ds = CorridorDataset(
            train_state=np.zeros((0, len(STATE_FEATURE_COLS)), dtype=np.float32),
            hop_feats=np.zeros((0, max_k, len(HOP_FEATURE_NAMES)), dtype=np.float32),
            origin_stop_id=np.zeros((0,), dtype=np.int32),
            hop_stop_ids=np.zeros((0, max_k), dtype=np.int32),
            route_dir_id=np.zeros((0,), dtype=np.int32),
            sched_hop_sec=np.full((0, max_k), 90.0, dtype=np.float32),
            targets=np.zeros((0, max_k), dtype=np.float32),
            target_mask=np.zeros((0, max_k), dtype=np.float32),
            seq_t=np.zeros((0,), dtype=np.float64),
            row_seq_idx=np.zeros((0,), dtype=np.int32),
            row_hop_idx=np.zeros((0,), dtype=np.int32),
            row_orig_k=np.zeros((0,), dtype=np.int32),
            max_k=max_k,
        )
        sc_s = state_scaler or FeatureScaler(np.zeros(len(STATE_FEATURE_COLS), np.float32), np.ones(len(STATE_FEATURE_COLS), np.float32))
        sc_h = hop_scaler or FeatureScaler(np.zeros(len(HOP_FEATURE_NAMES), np.float32), np.ones(len(HOP_FEATURE_NAMES), np.float32))
        return empty_ds, sc_s, sc_h

    n_rows = len(df)
    k_raw = pd.to_numeric(df["k"], errors="coerce").fillna(1).astype(np.int32).values
    k_clamped = np.clip(k_raw, 1, max_k)
    hop_idx = k_clamped - 1

    u_vals = df["u"].astype(str).values if "u" in df.columns else np.full(n_rows, "<UNK>")
    if "trip_key" in df.columns and df["trip_key"].notna().any():
        tk_vals = df["trip_key"].fillna("").astype(str).values
        seq_keys = pd.MultiIndex.from_arrays([tk_vals, u_vals])
    else:
        r_tmp = df["route_id"].astype(str).values if "route_id" in df.columns else np.full(n_rows, "")
        d_tmp = df["direction"].fillna("").astype(str).values if "direction" in df.columns else np.full(n_rows, "")
        t_tmp = np.round(pd.to_numeric(df["t"], errors="coerce").fillna(0.0).values, 2) if "t" in df.columns else np.zeros(n_rows)
        seq_keys = pd.MultiIndex.from_arrays([r_tmp, d_tmp, u_vals, t_tmp])

    seq_codes, _ = pd.factorize(seq_keys, sort=False)
    seq_codes = seq_codes.astype(np.int32)
    n_seq = int(seq_codes.max()) + 1

    first_pos = np.empty(n_seq, dtype=np.int64)
    first_pos[seq_codes[::-1]] = np.arange(n_rows - 1, -1, -1, dtype=np.int64)

    state_raw = np.full((n_seq, len(STATE_FEATURE_COLS)), np.nan, dtype=np.float32)
    for j, col in enumerate(STATE_FEATURE_COLS):
        if col in df.columns:
            vals = pd.to_numeric(df[col], errors="coerce").values.astype(np.float32)
            state_raw[:, j] = vals[first_pos]

    u_first = u_vals[first_pos]
    r_first = df["route_id"].astype(str).values[first_pos] if "route_id" in df.columns else np.full(n_seq, "")
    dir_first = df["direction"].fillna("").astype(str).values[first_pos] if "direction" in df.columns else np.full(n_seq, "")
    origin_stop_id = np.array([vocab.encode_stop(s) for s in u_first], dtype=np.int32)
    route_dir_id = np.array([vocab.encode_route(r, dr) for r, dr in zip(r_first, dir_first)], dtype=np.int32)
    seq_t = pd.to_numeric(df["t"], errors="coerce").fillna(0.0).values.astype(np.float64)[first_pos] if "t" in df.columns else np.zeros(n_seq, dtype=np.float64)

    in_range = (k_raw >= 1) & (k_raw <= max_k)
    s_idx = seq_codes[in_range]
    h_idx = hop_idx[in_range]

    def _scatter(col: str, default: float = np.nan) -> np.ndarray:
        grid = np.full((n_seq, max_k), default, dtype=np.float32)
        if col in df.columns:
            vals = pd.to_numeric(df[col], errors="coerce").values.astype(np.float32)
            grid[s_idx, h_idx] = vals[in_range]
        return grid

    target_mask = np.zeros((n_seq, max_k), dtype=np.float32)
    target_mask[s_idx, h_idx] = 1.0

    targets = _scatter("delta_sec", 0.0)
    targets = np.where(np.isfinite(targets), targets, 0.0)
    if "delta_sec" in df.columns:
        fin_y = np.isfinite(pd.to_numeric(df["delta_sec"], errors="coerce").values)
        bad = in_range & (~fin_y)
        if bad.any():
            target_mask[seq_codes[bad], hop_idx[bad]] = 0.0

    hop_stop_ids = np.zeros((n_seq, max_k), dtype=np.int32)
    if "d" in df.columns:
        d_ids = np.array([vocab.encode_stop(s) for s in df["d"].astype(str).values[in_range]], dtype=np.int32)
        hop_stop_ids[s_idx, h_idx] = d_ids

    cum_sched = _scatter("sched_run_sec", np.nan)
    ks_float = np.arange(1, max_k + 1, dtype=np.float32)[None, :]
    cum_sched_filled = np.empty_like(cum_sched)
    k_grid_1d = np.arange(1, max_k + 1, dtype=np.float32)
    for i in range(n_seq):
        row_s = cum_sched[i]
        obs = np.isfinite(row_s)
        if obs.all():
            cum_sched_filled[i] = row_s
        elif obs.any():
            xk = np.concatenate([[0.0], k_grid_1d[obs]])
            yv = np.concatenate([[0.0], row_s[obs]])
            interp = np.interp(k_grid_1d, xk, yv)
            last_k = float(xk[-1])
            if last_k < max_k:
                slope = max(30.0, float(yv[-1]) / max(last_k, 1.0))
                over = k_grid_1d > last_k
                interp[over] = float(yv[-1]) + slope * (k_grid_1d[over] - last_k)
            cum_sched_filled[i] = interp
        else:
            cum_sched_filled[i] = k_grid_1d * 120.0
    prev_sched = np.concatenate([np.zeros((n_seq, 1), dtype=np.float32), cum_sched_filled[:, :-1]], axis=1)
    sched_hop_sec = np.clip(cum_sched_filled - prev_sched, 5.0, 1800.0).astype(np.float32)

    def _cum_to_hop(grid: np.ndarray, scale_by_k: bool = False) -> np.ndarray:
        g = np.where(np.isfinite(grid), grid, 0.0)
        if scale_by_k:
            g = g * ks_float
        prev = np.concatenate([np.zeros((n_seq, 1), dtype=np.float32), g[:, :-1]], axis=1)
        return (g - prev).astype(np.float32)

    hop_recent_excess = _cum_to_hop(_scatter("downstream_recent_excess", 0.0))
    seg_recent_excess = _scatter("seg_recent_excess", np.nan)
    hop_k1_prof = _cum_to_hop(_scatter("sum_k1_prof", 0.0))
    dest_recent_lat = _scatter("dest_recent_lateness", np.nan)
    d_is_last = _scatter("d_is_last", 0.0)

    hop_outdoor = np.clip(_cum_to_hop(_scatter("frac_outdoor_ahead", 0.0), scale_by_k=True), 0.0, 1.0)
    hop_open_cut = np.clip(_cum_to_hop(_scatter("frac_open_cut_ahead", 0.0), scale_by_k=True), 0.0, 1.0)
    hop_cbtc = np.clip(_cum_to_hop(_scatter("cbtc_frac_ahead", 0.0), scale_by_k=True), 0.0, 1.0)
    hop_river = np.clip(_cum_to_hop(_scatter("n_river_crossings_ahead", 0.0)), 0.0, 2.0)
    hop_is_merge = np.clip(_cum_to_hop(_scatter("n_merges_ahead", 0.0)), 0.0, 2.0)
    hop_merge_pressure = np.clip(_cum_to_hop(_scatter("merge_pressure_score", 0.0)), 0.0, 100.0)
    merge_other_lat = _scatter("merge_other_max_lateness", np.nan)
    out_snow = _scatter("outdoor_x_snow", 0.0)
    out_p3h = _scatter("outdoor_x_precip_3h", 0.0)
    out_freeze = _scatter("outdoor_x_freeze", 0.0)
    out_leaf = _scatter("outdoor_x_autumn_wet_leaf", 0.0)
    dest_dwell = _scatter("dest_recent_dwell_sec", np.nan)

    hop_idx_norm = np.broadcast_to(ks_float / float(max_k), (n_seq, max_k)).astype(np.float32)

    hop_raw = np.stack([
        sched_hop_sec,
        np.log1p(sched_hop_sec),
        cum_sched_filled / 3600.0,
        hop_idx_norm,
        hop_recent_excess,
        seg_recent_excess,
        hop_k1_prof,
        dest_recent_lat,
        d_is_last,
        hop_outdoor,
        hop_open_cut,
        hop_cbtc,
        hop_river,
        hop_is_merge,
        hop_merge_pressure,
        merge_other_lat,
        out_snow,
        out_p3h,
        out_freeze,
        out_leaf,
        dest_dwell,
    ], axis=-1).astype(np.float32)

    if fit_scalers or state_scaler is None:
        state_scaler = FeatureScaler.fit(state_raw)
    if fit_scalers or hop_scaler is None:
        hop_scaler = FeatureScaler.fit(hop_raw, mask=target_mask > 0.5)

    state_norm = state_scaler.transform(state_raw)
    hop_norm = hop_scaler.transform(hop_raw)
    valid_len = np.where(target_mask > 0.5, ks_float, 0.0).max(axis=1, keepdims=True)
    corridor_valid = (ks_float <= np.maximum(valid_len, 1.0)).astype(np.float32)
    hop_norm = hop_norm * corridor_valid[:, :, None]

    ds = CorridorDataset(
        train_state=state_norm,
        hop_feats=hop_norm,
        origin_stop_id=origin_stop_id,
        hop_stop_ids=hop_stop_ids,
        route_dir_id=route_dir_id,
        sched_hop_sec=sched_hop_sec,
        targets=targets,
        target_mask=target_mask,
        seq_t=seq_t,
        row_seq_idx=seq_codes,
        row_hop_idx=hop_idx.astype(np.int32),
        row_orig_k=k_raw,
        max_k=max_k,
    )
    return ds, state_scaler, hop_scaler


# ----------------------------------------------------------------------------- Apple MLX Neural Architecture

if _HAS_MLX:
    class DilatedResConvBlock(nn.Module):
        """Pre-norm residual 1D dilated convolution block along the corridor axis (NLC layout)."""

        def __init__(self, d_model: int, dilation: int = 1, dropout: float = 0.1):
            super().__init__()
            self.norm1 = nn.LayerNorm(d_model)
            self.conv1 = nn.Conv1d(d_model, d_model, kernel_size=3, padding=dilation, dilation=dilation)
            self.norm2 = nn.LayerNorm(d_model)
            self.conv2 = nn.Conv1d(d_model, d_model, kernel_size=1)
            self.drop = nn.Dropout(dropout)

        def __call__(self, x: mx.array, valid_mask: mx.array | None = None) -> mx.array:
            h = self.conv1(nn.gelu(self.norm1(x)))
            h = self.drop(h)
            h = self.conv2(nn.gelu(self.norm2(h)))
            h = self.drop(h)
            out = x + h
            if valid_mask is not None:
                out = out * valid_mask[:, :, None]
            return out

    class CorridorTransformerBlock(nn.Module):
        """Pre-norm axial corridor self-attention + GELU FFN block."""

        def __init__(self, d_model: int, n_heads: int = 4, dropout: float = 0.1):
            super().__init__()
            self.norm1 = nn.LayerNorm(d_model)
            self.attn = nn.MultiHeadAttention(d_model, n_heads, bias=True)
            self.drop1 = nn.Dropout(dropout)
            self.norm2 = nn.LayerNorm(d_model)
            self.ff1 = nn.Linear(d_model, d_model * 2)
            self.ff2 = nn.Linear(d_model * 2, d_model)
            self.drop2 = nn.Dropout(dropout)

        def __call__(self, x: mx.array, attn_mask: mx.array | None = None, valid_mask: mx.array | None = None) -> mx.array:
            h = self.norm1(x)
            # Exact FP32-consistent multi-head attention using the same parameter projections as nn.MultiHeadAttention
            # (avoids Metal fast-SDPA mixed-precision drift on tiny L<=25 corridors so MLX/NumPy/ONNX match < 1e-5s).
            B, L, D = h.shape
            H = self.attn.num_heads
            Dh = D // H
            q = self.attn.query_proj(h).reshape(B, L, H, Dh).transpose(0, 2, 1, 3)
            k = self.attn.key_proj(h).reshape(B, L, H, Dh).transpose(0, 2, 1, 3)
            v = self.attn.value_proj(h).reshape(B, L, H, Dh).transpose(0, 2, 1, 3)
            scores = mx.matmul(q, k.transpose(0, 1, 3, 2)) * (1.0 / math.sqrt(Dh))
            if attn_mask is not None:
                scores = scores + attn_mask
            probs = mx.softmax(scores, axis=-1, precise=True)
            ctx = mx.matmul(probs, v).transpose(0, 2, 1, 3).reshape(B, L, D)
            h = self.attn.out_proj(ctx)
            x = x + self.drop1(h)
            h2 = self.ff2(self.drop2(nn.gelu(self.ff1(self.norm2(x)))))
            out = x + self.drop2(h2)
            if valid_mask is not None:
                out = out * valid_mask[:, :, None]
            return out

    class TrackGraphNet(nn.Module):
        """Spatiotemporal Corridor Track-Graph Neural Network in pure Apple MLX."""

        def __init__(self, cfg: TrackGraphConfig):
            super().__init__()
            self.cfg = cfg
            self.stop_emb = nn.Embedding(cfg.n_stops, cfg.d_stop)
            self.route_emb = nn.Embedding(cfg.n_routes, cfg.d_route)
            self.pos_emb = nn.Embedding(cfg.max_k, cfg.d_model)

            state_in = cfg.state_dim + cfg.d_route + cfg.d_stop
            self.state_fc1 = nn.Linear(state_in, cfg.d_model)
            self.state_norm = nn.LayerNorm(cfg.d_model)
            self.state_fc2 = nn.Linear(cfg.d_model, cfg.d_model)
            self.film_gamma = nn.Linear(cfg.d_model, cfg.d_model)
            self.film_beta = nn.Linear(cfg.d_model, cfg.d_model)

            self.hop_proj = nn.Linear(cfg.hop_dim + cfg.d_stop, cfg.d_model)
            self.hop_norm = nn.LayerNorm(cfg.d_model)

            self.conv_blocks = [
                DilatedResConvBlock(cfg.d_model, dilation=d, dropout=cfg.dropout)
                for d in cfg.conv_dilations
            ]
            self.attn_blocks = [
                CorridorTransformerBlock(cfg.d_model, n_heads=cfg.n_heads, dropout=cfg.dropout)
                for _ in range(cfg.n_attn_layers)
            ]

            self.out_norm = nn.LayerNorm(cfg.d_model)
            self.hop_head = nn.Linear(cfg.d_model, 3)
            self.corr_fc1 = nn.Linear(cfg.d_model * 2, cfg.d_model // 2)
            self.corr_fc2 = nn.Linear(cfg.d_model // 2, 1)

        def _build_attn_mask(self, valid_mask: mx.array, L: int, dtype: mx.Dtype) -> mx.array:
            key_pad = (1.0 - valid_mask)[:, None, None, :] * (-1e4)
            if self.cfg.causal_attn:
                tri = mx.triu(mx.ones((L, L), dtype=mx.float32), k=1) * (-1e4)
                mask = key_pad + tri[None, None, :, :]
            else:
                mask = key_pad
            return mask.astype(dtype)

        def __call__(
            self,
            train_state: mx.array,
            hop_feats: mx.array,
            origin_stop_id: mx.array,
            hop_stop_ids: mx.array,
            route_dir_id: mx.array,
            sched_hop_sec: mx.array,
            valid_mask: mx.array | None = None,
        ) -> tuple[mx.array, mx.array, mx.array, mx.array]:
            B, L, _ = hop_feats.shape
            compute_dtype = mx.bfloat16 if self.cfg.dtype == "bfloat16" else mx.float32
            if valid_mask is None:
                valid_mask = mx.ones((B, L), dtype=mx.float32)

            r_emb = self.route_emb(route_dir_id)
            u_emb = self.stop_emb(origin_stop_id)
            s_in = mx.concatenate([train_state.astype(compute_dtype), r_emb.astype(compute_dtype), u_emb.astype(compute_dtype)], axis=-1)
            s_h = nn.gelu(self.state_norm(self.state_fc1(s_in)))
            s_vec = self.state_fc2(s_h)

            d_emb = self.stop_emb(hop_stop_ids)
            h_in = mx.concatenate([hop_feats.astype(compute_dtype), d_emb.astype(compute_dtype)], axis=-1)
            h = self.hop_norm(self.hop_proj(h_in))
            pos = self.pos_emb(mx.arange(L, dtype=mx.int32))[None, :, :].astype(compute_dtype)
            gamma = 1.0 + 0.1 * mx.tanh(self.film_gamma(s_vec))[:, None, :]
            beta = self.film_beta(s_vec)[:, None, :]
            h = h * gamma + beta + pos + s_vec[:, None, :]

            vm_c = valid_mask.astype(compute_dtype)
            h = h * vm_c[:, :, None]

            for conv in self.conv_blocks:
                h = conv(h, vm_c)

            attn_mask = self._build_attn_mask(valid_mask, L, compute_dtype)
            for blk in self.attn_blocks:
                h = blk(h, attn_mask=attn_mask, valid_mask=vm_c)

            h_out = self.out_norm(h).astype(mx.float32)
            raw = self.hop_head(h_out)
            raw_p50_j = raw[:, :, 0]
            raw_lo_j = raw[:, :, 1]
            raw_hi_j = raw[:, :, 2]

            sched_f32 = sched_hop_sec.astype(mx.float32)
            floor_j = -0.70 * sched_f32
            delta_p50_j = floor_j + nn.softplus(raw_p50_j - floor_j)

            scale_lo_j = 15.0 * nn.softplus(raw_lo_j) + 1.5
            scale_hi_j = 20.0 * nn.softplus(raw_hi_j) + 1.5

            denom = mx.maximum(mx.sum(valid_mask, axis=1, keepdims=True), 1.0)
            pooled = mx.sum(h_out * valid_mask[:, :, None], axis=1) / denom
            corr_in = mx.concatenate([pooled, s_vec.astype(mx.float32)], axis=-1)
            rho_corr = 0.02 + 0.96 * mx.sigmoid(self.corr_fc2(nn.gelu(self.corr_fc1(corr_in))))

            p50 = mx.cumsum(delta_p50_j, axis=1)
            lo_sum_sq = mx.cumsum(scale_lo_j * scale_lo_j, axis=1)
            lo_sq_sum = mx.square(mx.cumsum(scale_lo_j, axis=1))
            spread_lo = mx.sqrt((1.0 - rho_corr) * lo_sum_sq + rho_corr * lo_sq_sum + 1e-6)

            hi_sum_sq = mx.cumsum(scale_hi_j * scale_hi_j, axis=1)
            hi_sq_sum = mx.square(mx.cumsum(scale_hi_j, axis=1))
            spread_hi = mx.sqrt((1.0 - rho_corr) * hi_sum_sq + rho_corr * hi_sq_sum + 1e-6)

            p10 = p50 - spread_lo
            p90 = p50 + spread_hi
            return p10, p50, p90, rho_corr

    def _pinball_mx(y: mx.array, yhat: mx.array, q: float) -> mx.array:
        diff = y - yhat
        return mx.maximum(q * diff, (q - 1.0) * diff)

    def coherent_pinball_crps_loss(
        p10: mx.array,
        p50: mx.array,
        p90: mx.array,
        rho_corr: mx.array,
        targets: mx.array,
        target_mask: mx.array,
        *,
        crps_weight: float = 0.35,
        calib_weight: float = 15.0,
    ) -> mx.array:
        """Multi-horizon masked Pinball Loss (0.1, 0.5, 0.9) + 5-quantile CRPS approx + calibration reg."""
        m = target_mask.astype(mx.float32)
        denom = mx.maximum(mx.sum(m), 1.0)
        pl10 = _pinball_mx(targets, p10, 0.10)
        pl50 = _pinball_mx(targets, p50, 0.50)
        pl90 = _pinball_mx(targets, p90, 0.90)
        pinball_core = mx.sum((pl10 + pl50 + pl90) * m) / (3.0 * denom)

        p25 = p50 - _Z75_OVER_Z90 * (p50 - p10)
        p75 = p50 + _Z75_OVER_Z90 * (p90 - p50)
        pl25 = _pinball_mx(targets, p25, 0.25)
        pl75 = _pinball_mx(targets, p75, 0.75)
        crps_approx = mx.sum((0.30 * pl10 + 0.40 * pl25 + 0.60 * pl50 + 0.40 * pl75 + 0.30 * pl90) * m) / denom

        width = mx.maximum(p90 - p10, 10.0)
        in_lo = mx.sigmoid(8.0 * (targets - p10) / width)
        in_hi = mx.sigmoid(8.0 * (p90 - targets) / width)
        soft_cov = mx.sum((in_lo * in_hi) * m) / denom
        calib_pen = calib_weight * mx.square(soft_cov - 0.80)
        rho_pen = 0.05 * mx.mean(mx.square(rho_corr - 0.35))
        return pinball_core + crps_weight * crps_approx + calib_pen + rho_pen

    def extract_numpy_weights(model: TrackGraphNet) -> dict[str, np.ndarray]:
        """Extract all MLX parameters into a clean sorted dict of contiguous float32 numpy arrays."""
        mx.eval(model.parameters())
        out: dict[str, np.ndarray] = {}
        for k, v in sorted(tree_flatten(model.parameters()), key=lambda kv: kv[0]):
            out[str(k)] = np.ascontiguousarray(np.asarray(v.astype(mx.float32), dtype=np.float32))
        return out
else:
    TrackGraphNet = None  # type: ignore[assignment]
    coherent_pinball_crps_loss = None  # type: ignore[assignment]

    def extract_numpy_weights(model) -> dict[str, np.ndarray]:
        raise RuntimeError("MLX is not installed in this environment")


# ----------------------------------------------------------------------------- Pure-NumPy Inference Evaluator

def _np_erf(x: np.ndarray) -> np.ndarray:
    if _scipy_erf is not None:
        return _scipy_erf(x).astype(np.float32)
    return np.vectorize(math.erf, otypes=[np.float32])(x)


def _np_gelu(x: np.ndarray) -> np.ndarray:
    return (0.5 * x * (1.0 + _np_erf(x * np.float32(1.0 / math.sqrt(2.0))))).astype(np.float32)


def _np_layer_norm(x: np.ndarray, w: np.ndarray, b: np.ndarray, eps: float = 1e-5) -> np.ndarray:
    x32 = x.astype(np.float32, copy=False)
    mu = np.mean(x32, axis=-1, keepdims=True)
    var = np.mean(np.square(x32 - mu), axis=-1, keepdims=True)
    return ((x32 - mu) / np.sqrt(var + np.float32(eps))) * w + b


def _np_linear(x: np.ndarray, w: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.matmul(x, w.T) + b


def _np_conv1d_nlc(x: np.ndarray, w: np.ndarray, b: np.ndarray, dilation: int = 1) -> np.ndarray:
    """Exact 1D dilated convolution matching MLX ``nn.Conv1d`` (NLC input, ``(C_out, K, C_in)`` weights)."""
    k = int(w.shape[1])
    if k == 1:
        return np.matmul(x, w[:, 0, :].T) + b
    pad = int(dilation)
    B, L, C = x.shape
    x_pad = np.pad(x, ((0, 0), (pad, pad), (0, 0)), mode="constant")
    out = np.zeros((B, L, w.shape[0]), dtype=np.float32)
    for j in range(k):
        off = j * dilation
        out += np.matmul(x_pad[:, off : off + L, :], w[:, j, :].T)
    return out + b


def _np_softplus(x: np.ndarray) -> np.ndarray:
    return np.logaddexp(x, np.float32(0.0)).astype(np.float32)


def _np_sigmoid(x: np.ndarray) -> np.ndarray:
    xc = np.clip(x, -40.0, 40.0)
    return (1.0 / (1.0 + np.exp(-xc))).astype(np.float32)


def forward_numpy(
    weights: dict[str, np.ndarray],
    cfg: TrackGraphConfig,
    train_state: np.ndarray,
    hop_feats: np.ndarray,
    origin_stop_id: np.ndarray,
    hop_stop_ids: np.ndarray,
    route_dir_id: np.ndarray,
    sched_hop_sec: np.ndarray,
    valid_mask: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Pure-NumPy forward pass matching Apple MLX ``TrackGraphNet`` (eval mode) within ``< 1e-4s``."""
    W = {k: np.asarray(v, dtype=np.float32) for k, v in weights.items()}
    ts = np.asarray(train_state, dtype=np.float32)
    hf = np.asarray(hop_feats, dtype=np.float32)
    osid = np.asarray(origin_stop_id, dtype=np.int64)
    hsid = np.asarray(hop_stop_ids, dtype=np.int64)
    rdid = np.asarray(route_dir_id, dtype=np.int64)
    sh = np.asarray(sched_hop_sec, dtype=np.float32)

    B, L, _ = hf.shape
    if valid_mask is None:
        vm = np.ones((B, L), dtype=np.float32)
    else:
        vm = np.asarray(valid_mask, dtype=np.float32)

    # 1. Active train state + route + origin stop encoder
    r_emb = W["route_emb.weight"][rdid]
    u_emb = W["stop_emb.weight"][osid]
    s_in = np.concatenate([ts, r_emb, u_emb], axis=-1)
    s_h = _np_gelu(_np_layer_norm(_np_linear(s_in, W["state_fc1.weight"], W["state_fc1.bias"]), W["state_norm.weight"], W["state_norm.bias"]))
    s_vec = _np_linear(s_h, W["state_fc2.weight"], W["state_fc2.bias"])

    # 2. Hop input projection + FiLM + positional embedding
    d_emb = W["stop_emb.weight"][hsid]
    h_in = np.concatenate([hf, d_emb], axis=-1)
    h = _np_layer_norm(_np_linear(h_in, W["hop_proj.weight"], W["hop_proj.bias"]), W["hop_norm.weight"], W["hop_norm.bias"])
    pos = W["pos_emb.weight"][:L][None, :, :]
    gamma = 1.0 + 0.1 * np.tanh(_np_linear(s_vec, W["film_gamma.weight"], W["film_gamma.bias"]))[:, None, :]
    beta = _np_linear(s_vec, W["film_beta.weight"], W["film_beta.bias"])[:, None, :]
    h = (h * gamma + beta + pos + s_vec[:, None, :]) * vm[:, :, None]

    # 3. Residual 1D Dilated-Conv stack
    for i, dil in enumerate(cfg.conv_dilations):
        p = f"conv_blocks.{i}"
        z = _np_gelu(_np_layer_norm(h, W[f"{p}.norm1.weight"], W[f"{p}.norm1.bias"]))
        z = _np_conv1d_nlc(z, W[f"{p}.conv1.weight"], W[f"{p}.conv1.bias"], dilation=int(dil))
        z = _np_gelu(_np_layer_norm(z, W[f"{p}.norm2.weight"], W[f"{p}.norm2.bias"]))
        z = _np_conv1d_nlc(z, W[f"{p}.conv2.weight"], W[f"{p}.conv2.bias"], dilation=1)
        h = (h + z) * vm[:, :, None]

    # 4. Axial Corridor Self-Attention Transformer stack
    key_pad = (1.0 - vm)[:, None, None, :] * np.float32(-1e4)
    if cfg.causal_attn:
        tri = np.triu(np.ones((L, L), dtype=np.float32), k=1) * np.float32(-1e4)
        attn_mask = key_pad + tri[None, None, :, :]
    else:
        attn_mask = key_pad

    n_heads = int(cfg.n_heads)
    d_head = int(cfg.d_model) // n_heads
    scale = np.float32(1.0 / math.sqrt(d_head))

    for i in range(cfg.n_attn_layers):
        p = f"attn_blocks.{i}"
        hn = _np_layer_norm(h, W[f"{p}.norm1.weight"], W[f"{p}.norm1.bias"])
        q = _np_linear(hn, W[f"{p}.attn.query_proj.weight"], W[f"{p}.attn.query_proj.bias"])
        k = _np_linear(hn, W[f"{p}.attn.key_proj.weight"], W[f"{p}.attn.key_proj.bias"])
        v = _np_linear(hn, W[f"{p}.attn.value_proj.weight"], W[f"{p}.attn.value_proj.bias"])
        q = q.reshape(B, L, n_heads, d_head).transpose(0, 2, 1, 3)
        k = k.reshape(B, L, n_heads, d_head).transpose(0, 2, 1, 3)
        v = v.reshape(B, L, n_heads, d_head).transpose(0, 2, 1, 3)

        scores = np.matmul(q, k.transpose(0, 1, 3, 2)) * scale + attn_mask
        scores = scores - np.max(scores, axis=-1, keepdims=True)
        exp_s = np.exp(scores)
        probs = exp_s / np.sum(exp_s, axis=-1, keepdims=True)
        ctx = np.matmul(probs, v).transpose(0, 2, 1, 3).reshape(B, L, cfg.d_model)
        attn_out = _np_linear(ctx, W[f"{p}.attn.out_proj.weight"], W[f"{p}.attn.out_proj.bias"])
        h = h + attn_out

        h2 = _np_layer_norm(h, W[f"{p}.norm2.weight"], W[f"{p}.norm2.bias"])
        h2 = _np_gelu(_np_linear(h2, W[f"{p}.ff1.weight"], W[f"{p}.ff1.bias"]))
        h2 = _np_linear(h2, W[f"{p}.ff2.weight"], W[f"{p}.ff2.bias"])
        h = (h + h2) * vm[:, :, None]

    # 5. Coherent Additive Distributional Head
    h_out = _np_layer_norm(h, W["out_norm.weight"], W["out_norm.bias"])
    raw = _np_linear(h_out, W["hop_head.weight"], W["hop_head.bias"])
    raw_p50_j = raw[:, :, 0]
    raw_lo_j = raw[:, :, 1]
    raw_hi_j = raw[:, :, 2]

    floor_j = np.float32(-0.70) * sh
    delta_p50_j = floor_j + _np_softplus(raw_p50_j - floor_j)
    scale_lo_j = np.float32(15.0) * _np_softplus(raw_lo_j) + np.float32(1.5)
    scale_hi_j = np.float32(20.0) * _np_softplus(raw_hi_j) + np.float32(1.5)

    denom = np.maximum(np.sum(vm, axis=1, keepdims=True), np.float32(1.0))
    pooled = np.sum(h_out * vm[:, :, None], axis=1) / denom
    corr_in = np.concatenate([pooled, s_vec], axis=-1)
    c1 = _np_gelu(_np_linear(corr_in, W["corr_fc1.weight"], W["corr_fc1.bias"]))
    rho_corr = np.float32(0.02) + np.float32(0.96) * _np_sigmoid(_np_linear(c1, W["corr_fc2.weight"], W["corr_fc2.bias"]))

    p50 = np.cumsum(delta_p50_j, axis=1, dtype=np.float32)
    lo_sum_sq = np.cumsum(scale_lo_j * scale_lo_j, axis=1, dtype=np.float32)
    lo_sq_sum = np.square(np.cumsum(scale_lo_j, axis=1, dtype=np.float32))
    spread_lo = np.sqrt((np.float32(1.0) - rho_corr) * lo_sum_sq + rho_corr * lo_sq_sum + np.float32(1e-6))

    hi_sum_sq = np.cumsum(scale_hi_j * scale_hi_j, axis=1, dtype=np.float32)
    hi_sq_sum = np.square(np.cumsum(scale_hi_j, axis=1, dtype=np.float32))
    spread_hi = np.sqrt((np.float32(1.0) - rho_corr) * hi_sum_sq + rho_corr * hi_sq_sum + np.float32(1e-6))

    p10 = p50 - spread_lo
    p90 = p50 + spread_hi
    return p10.astype(np.float32), p50.astype(np.float32), p90.astype(np.float32), rho_corr.astype(np.float32)


def predict_numpy_dataset(
    weights: dict[str, np.ndarray],
    cfg: TrackGraphConfig,
    ds: CorridorDataset,
    batch_size: int = 2048,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Run batched Pure-NumPy inference over a packed :class:`CorridorDataset`."""
    n = ds.n_sequences
    if n == 0:
        z = np.zeros((0, ds.max_k), dtype=np.float32)
        return z, z, z, np.zeros((0, 1), dtype=np.float32)
    vm_all = ds.valid_mask()
    p10s, p50s, p90s, rhos = [], [], [], []
    for s in range(0, n, batch_size):
        e = min(n, s + batch_size)
        q10, q50, q90, rho = forward_numpy(
            weights, cfg,
            ds.train_state[s:e], ds.hop_feats[s:e],
            ds.origin_stop_id[s:e], ds.hop_stop_ids[s:e],
            ds.route_dir_id[s:e], ds.sched_hop_sec[s:e], vm_all[s:e],
        )
        p10s.append(q10)
        p50s.append(q50)
        p90s.append(q90)
        rhos.append(rho)
    return (
        np.concatenate(p10s, axis=0),
        np.concatenate(p50s, axis=0),
        np.concatenate(p90s, axis=0),
        np.concatenate(rhos, axis=0),
    )


# ----------------------------------------------------------------------------- ONNX Export (opset 17)

def export_track_graph_onnx(
    weights: dict[str, np.ndarray],
    cfg: TrackGraphConfig,
    out_path: str | Path,
    *,
    opset: int = 17,
    verify: bool = True,
) -> Path:
    """Export ``TrackGraphNet`` as a validated standard ONNX graph (opset 17) using ``onnx.helper``."""
    import onnx
    from onnx import TensorProto, checker, helper, numpy_helper

    W = {k: np.ascontiguousarray(np.asarray(v, dtype=np.float32)) for k, v in weights.items()}
    nodes: list[onnx.NodeProto] = []
    inits: list[onnx.TensorProto] = []
    _cnt = [0]

    def _name(pfx: str) -> str:
        _cnt[0] += 1
        return f"{pfx}_{_cnt[0]}"

    def _const(arr: np.ndarray, name: str | None = None) -> str:
        nm = name or _name("c")
        inits.append(numpy_helper.from_array(np.asarray(arr), name=nm))
        return nm

    def _op(op_type: str, inputs: list[str], outputs: list[str] | None = None, **attrs) -> str:
        outs = outputs if outputs is not None else [_name(op_type.lower())]
        nodes.append(helper.make_node(op_type, inputs, outs, **attrs))
        return outs[0]

    def _linear(x: str, w_key: str, b_key: str) -> str:
        wt = _const(W[w_key].T.copy(), name=f"{w_key}_T")
        b = _const(W[b_key], name=b_key)
        mm = _op("MatMul", [x, wt])
        return _op("Add", [mm, b])

    # Shared scalar/shape constants
    c_zero_f = _const(np.array(0.0, dtype=np.float32), "c_zero_f")
    c_one_f = _const(np.array(1.0, dtype=np.float32), "c_one_f")
    c_half_f = _const(np.array(0.5, dtype=np.float32), "c_half_f")
    c_sqrt2_inv = _const(np.array(1.0 / math.sqrt(2.0), dtype=np.float32), "c_sqrt2_inv")
    c_eps = _const(np.array(1e-5, dtype=np.float32), "c_eps")
    c_neg1e4 = _const(np.array(-1e4, dtype=np.float32), "c_neg1e4")
    c_01 = _const(np.array(0.1, dtype=np.float32), "c_01")
    c_m070 = _const(np.array(-0.70, dtype=np.float32), "c_m070")
    c_15 = _const(np.array(15.0, dtype=np.float32), "c_15")
    c_20 = _const(np.array(20.0, dtype=np.float32), "c_20")
    c_1p5 = _const(np.array(1.5, dtype=np.float32), "c_1p5")
    c_002 = _const(np.array(0.02, dtype=np.float32), "c_002")
    c_096 = _const(np.array(0.96, dtype=np.float32), "c_096")
    c_1e6 = _const(np.array(1e-6, dtype=np.float32), "c_1e6")
    ax_0 = _const(np.array([0], dtype=np.int64), "ax_0")
    ax_1 = _const(np.array([1], dtype=np.int64), "ax_1")
    ax_2 = _const(np.array([2], dtype=np.int64), "ax_2")
    ax_12 = _const(np.array([1, 2], dtype=np.int64), "ax_12")
    ax_neg1_scalar = _const(np.array(1, dtype=np.int64), "ax_1_scalar")
    c_zero_i = _const(np.array(0, dtype=np.int64), "c_zero_i")
    c_one_i = _const(np.array(1, dtype=np.int64), "c_one_i")
    c_idx_1 = _const(np.array(1, dtype=np.int64), "c_idx_1")

    def _layernorm(x: str, w_key: str, b_key: str) -> str:
        w = _const(W[w_key], name=w_key)
        b = _const(W[b_key], name=b_key)
        mu = _op("ReduceMean", [x], axes=[-1], keepdims=1)
        diff = _op("Sub", [x, mu])
        sq = _op("Mul", [diff, diff])
        var = _op("ReduceMean", [sq], axes=[-1], keepdims=1)
        inv_std = _op("Sqrt", [_op("Add", [var, c_eps])])
        normed = _op("Div", [diff, inv_std])
        return _op("Add", [_op("Mul", [normed, w]), b])

    def _gelu(x: str) -> str:
        erf_v = _op("Erf", [_op("Mul", [x, c_sqrt2_inv])])
        return _op("Mul", [_op("Mul", [x, c_half_f]), _op("Add", [erf_v, c_one_f])])

    def _conv1d_nlc(x: str, w_key: str, b_key: str, dilation: int) -> str:
        w_mlx = W[w_key]  # (C_out, K, C_in)
        k = int(w_mlx.shape[1])
        if k == 1:
            wt = _const(w_mlx[:, 0, :].T.copy(), name=f"{w_key}_pw_T")
            b = _const(W[b_key], name=b_key)
            return _op("Add", [_op("MatMul", [x, wt]), b])
        w_onnx = _const(np.ascontiguousarray(w_mlx.transpose(0, 2, 1)), name=f"{w_key}_ncl")
        b = _const(W[b_key], name=b_key)
        xt = _op("Transpose", [x], perm=[0, 2, 1])
        yt = _op("Conv", [xt, w_onnx, b], dilations=[int(dilation)], pads=[int(dilation), int(dilation)], strides=[1])
        return _op("Transpose", [yt], perm=[0, 2, 1])

    # Embedding tables
    stop_w = _const(W["stop_emb.weight"], "stop_emb.weight")
    route_w = _const(W["route_emb.weight"], "route_emb.weight")
    pos_w = _const(W["pos_emb.weight"], "pos_emb.weight")

    # 1. State encoder
    r_emb = _op("Gather", [route_w, "route_dir_id"], axis=0)
    u_emb = _op("Gather", [stop_w, "origin_stop_id"], axis=0)
    s_in = _op("Concat", ["train_state", r_emb, u_emb], axis=-1)
    s_h = _gelu(_layernorm(_linear(s_in, "state_fc1.weight", "state_fc1.bias"), "state_norm.weight", "state_norm.bias"))
    s_vec = _linear(s_h, "state_fc2.weight", "state_fc2.bias")

    # 2. Hop projection + FiLM + positional embedding
    d_emb = _op("Gather", [stop_w, "hop_stop_ids"], axis=0)
    h_in = _op("Concat", ["hop_feats", d_emb], axis=-1)
    h = _layernorm(_linear(h_in, "hop_proj.weight", "hop_proj.bias"), "hop_norm.weight", "hop_norm.bias")

    hf_shape = _op("Shape", ["hop_feats"])
    seq_len = _op("Gather", [hf_shape, c_idx_1], axis=0)
    pos_idx = _op("Range", [c_zero_i, seq_len, c_one_i])
    pos = _op("Unsqueeze", [_op("Gather", [pos_w, pos_idx], axis=0), ax_0])

    gamma_raw = _op("Tanh", [_linear(s_vec, "film_gamma.weight", "film_gamma.bias")])
    gamma = _op("Unsqueeze", [_op("Add", [c_one_f, _op("Mul", [c_01, gamma_raw])]), ax_1])
    beta = _op("Unsqueeze", [_linear(s_vec, "film_beta.weight", "film_beta.bias"), ax_1])
    s_vec_u = _op("Unsqueeze", [s_vec, ax_1])

    vm_exp = _op("Unsqueeze", ["valid_mask", ax_2])
    h = _op("Add", [_op("Add", [_op("Add", [_op("Mul", [h, gamma]), beta]), pos]), s_vec_u])
    h = _op("Mul", [h, vm_exp])

    # 3. Residual 1D Dilated-Conv stack
    for i, dil in enumerate(cfg.conv_dilations):
        p = f"conv_blocks.{i}"
        z = _gelu(_layernorm(h, f"{p}.norm1.weight", f"{p}.norm1.bias"))
        z = _conv1d_nlc(z, f"{p}.conv1.weight", f"{p}.conv1.bias", dilation=int(dil))
        z = _gelu(_layernorm(z, f"{p}.norm2.weight", f"{p}.norm2.bias"))
        z = _conv1d_nlc(z, f"{p}.conv2.weight", f"{p}.conv2.bias", dilation=1)
        h = _op("Mul", [_op("Add", [h, z]), vm_exp])

    # 4. Axial Corridor Self-Attention stack
    key_pad = _op("Mul", [_op("Unsqueeze", [_op("Sub", [c_one_f, "valid_mask"]), ax_12]), c_neg1e4])
    if cfg.causal_attn:
        row_i = _op("Unsqueeze", [pos_idx, ax_1])
        col_i = _op("Unsqueeze", [pos_idx, ax_0])
        tri_b = _op("Greater", [col_i, row_i])
        tri_f = _op("Mul", [_op("Cast", [tri_b], to=TensorProto.FLOAT), c_neg1e4])
        tri_4 = _op("Unsqueeze", [_op("Unsqueeze", [tri_f, ax_0]), ax_0])
        attn_mask = _op("Add", [key_pad, tri_4])
    else:
        attn_mask = key_pad

    n_heads = int(cfg.n_heads)
    d_head = int(cfg.d_model) // n_heads
    c_scale = _const(np.array(1.0 / math.sqrt(d_head), dtype=np.float32), "c_attn_scale")
    c_qkv_shape = _const(np.array([0, 0, n_heads, d_head], dtype=np.int64), "c_qkv_shape")
    c_ctx_shape = _const(np.array([0, 0, int(cfg.d_model)], dtype=np.int64), "c_ctx_shape")

    for i in range(cfg.n_attn_layers):
        p = f"attn_blocks.{i}"
        hn = _layernorm(h, f"{p}.norm1.weight", f"{p}.norm1.bias")
        q = _op("Transpose", [_op("Reshape", [_linear(hn, f"{p}.attn.query_proj.weight", f"{p}.attn.query_proj.bias"), c_qkv_shape]), ], perm=[0, 2, 1, 3])
        k = _op("Transpose", [_op("Reshape", [_linear(hn, f"{p}.attn.key_proj.weight", f"{p}.attn.key_proj.bias"), c_qkv_shape]), ], perm=[0, 2, 1, 3])
        v = _op("Transpose", [_op("Reshape", [_linear(hn, f"{p}.attn.value_proj.weight", f"{p}.attn.value_proj.bias"), c_qkv_shape]), ], perm=[0, 2, 1, 3])
        kt = _op("Transpose", [k], perm=[0, 1, 3, 2])
        scores = _op("Add", [_op("Mul", [_op("MatMul", [q, kt]), c_scale]), attn_mask])
        probs = _op("Softmax", [scores], axis=-1)
        ctx = _op("Reshape", [_op("Transpose", [_op("MatMul", [probs, v]), ], perm=[0, 2, 1, 3]), c_ctx_shape])
        h = _op("Add", [h, _linear(ctx, f"{p}.attn.out_proj.weight", f"{p}.attn.out_proj.bias")])

        h2 = _layernorm(h, f"{p}.norm2.weight", f"{p}.norm2.bias")
        h2 = _linear(_gelu(_linear(h2, f"{p}.ff1.weight", f"{p}.ff1.bias")), f"{p}.ff2.weight", f"{p}.ff2.bias")
        h = _op("Mul", [_op("Add", [h, h2]), vm_exp])

    # 5. Coherent Additive Distributional Head
    h_out = _layernorm(h, "out_norm.weight", "out_norm.bias")
    raw = _linear(h_out, "hop_head.weight", "hop_head.bias")
    split_sizes = _const(np.array([1, 1, 1], dtype=np.int64), "c_split3")
    r0, r1, r2 = _name("raw_p50"), _name("raw_lo"), _name("raw_hi")
    nodes.append(helper.make_node("Split", [raw, split_sizes], [r0, r1, r2], axis=-1))
    raw_p50 = _op("Squeeze", [r0, ax_2])
    raw_lo = _op("Squeeze", [r1, ax_2])
    raw_hi = _op("Squeeze", [r2, ax_2])

    floor_j = _op("Mul", [c_m070, "sched_hop_sec"])
    delta_p50_j = _op("Add", [floor_j, _op("Softplus", [_op("Sub", [raw_p50, floor_j])])])
    scale_lo_j = _op("Add", [_op("Mul", [c_15, _op("Softplus", [raw_lo])]), c_1p5])
    scale_hi_j = _op("Add", [_op("Mul", [c_20, _op("Softplus", [raw_hi])]), c_1p5])

    denom = _op("Max", [_op("ReduceSum", ["valid_mask", ax_1], keepdims=1), c_one_f])
    pooled = _op("Div", [_op("ReduceSum", [_op("Mul", [h_out, vm_exp]), ax_1], keepdims=0), denom])
    corr_in = _op("Concat", [pooled, s_vec], axis=-1)
    c1 = _gelu(_linear(corr_in, "corr_fc1.weight", "corr_fc1.bias"))
    c2 = _op("Sigmoid", [_linear(c1, "corr_fc2.weight", "corr_fc2.bias")])
    rho_corr = _op("Add", [c_002, _op("Mul", [c_096, c2])], outputs=["rho_corr"])

    p50 = _op("CumSum", [delta_p50_j, ax_neg1_scalar], outputs=["p50"])
    one_m_rho = _op("Sub", [c_one_f, rho_corr])

    lo_sum_sq = _op("CumSum", [_op("Mul", [scale_lo_j, scale_lo_j]), ax_neg1_scalar])
    lo_cs = _op("CumSum", [scale_lo_j, ax_neg1_scalar])
    lo_sq_sum = _op("Mul", [lo_cs, lo_cs])
    spread_lo = _op("Sqrt", [_op("Add", [_op("Add", [_op("Mul", [one_m_rho, lo_sum_sq]), _op("Mul", [rho_corr, lo_sq_sum])]), c_1e6])])

    hi_sum_sq = _op("CumSum", [_op("Mul", [scale_hi_j, scale_hi_j]), ax_neg1_scalar])
    hi_cs = _op("CumSum", [scale_hi_j, ax_neg1_scalar])
    hi_sq_sum = _op("Mul", [hi_cs, hi_cs])
    spread_hi = _op("Sqrt", [_op("Add", [_op("Add", [_op("Mul", [one_m_rho, hi_sum_sq]), _op("Mul", [rho_corr, hi_sq_sum])]), c_1e6])])

    _op("Sub", [p50, spread_lo], outputs=["p10"])
    _op("Add", [p50, spread_hi], outputs=["p90"])

    graph_inputs = [
        helper.make_tensor_value_info("train_state", TensorProto.FLOAT, ["B", int(cfg.state_dim)]),
        helper.make_tensor_value_info("hop_feats", TensorProto.FLOAT, ["B", "L", int(cfg.hop_dim)]),
        helper.make_tensor_value_info("origin_stop_id", TensorProto.INT64, ["B"]),
        helper.make_tensor_value_info("hop_stop_ids", TensorProto.INT64, ["B", "L"]),
        helper.make_tensor_value_info("route_dir_id", TensorProto.INT64, ["B"]),
        helper.make_tensor_value_info("sched_hop_sec", TensorProto.FLOAT, ["B", "L"]),
        helper.make_tensor_value_info("valid_mask", TensorProto.FLOAT, ["B", "L"]),
    ]
    graph_outputs = [
        helper.make_tensor_value_info("p10", TensorProto.FLOAT, ["B", "L"]),
        helper.make_tensor_value_info("p50", TensorProto.FLOAT, ["B", "L"]),
        helper.make_tensor_value_info("p90", TensorProto.FLOAT, ["B", "L"]),
        helper.make_tensor_value_info("rho_corr", TensorProto.FLOAT, ["B", 1]),
    ]
    graph = helper.make_graph(nodes, "TrackGraphNet", graph_inputs, graph_outputs, initializer=inits)
    model_proto = helper.make_model(graph, opset_imports=[helper.make_opsetid("", int(opset))], ir_version=8)
    model_proto.producer_name = "WhichWay"
    model_proto.doc_string = "WhichWay TrackGraphNet multi-horizon arrival quantile network"

    if verify:
        checker.check_model(model_proto, full_check=True)

    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    onnx.save(model_proto, str(p))
    return p


# ----------------------------------------------------------------------------- Compact FP16 Flat-Weight Binary Bundle

def verify_fp16_binary(bin_path: str | Path, meta_path: str | Path | None = None) -> tuple[bool, str]:
    """Validate magic header, version, tensor layout, finiteness, and exact byte size of ``track_graph_fp16.bin``."""
    bp = Path(bin_path)
    if not bp.exists() or not bp.is_file():
        return False, "file missing"
    data = bp.read_bytes()
    if len(data) < _FP16_HEADER_STRUCT.size:
        return False, "file shorter than 16-byte header"
    magic, version, n_tensors = _FP16_HEADER_STRUCT.unpack_from(data, 0)
    if magic != TRACK_GRAPH_FP16_MAGIC:
        return False, f"invalid magic header {magic!r} (expected {TRACK_GRAPH_FP16_MAGIC!r})"
    if version != TRACK_GRAPH_FP16_VERSION:
        return False, f"unsupported version {version}"
    if n_tensors <= 0 or n_tensors > 10_000:
        return False, f"invalid tensor count {n_tensors}"
    payload = data[_FP16_HEADER_STRUCT.size :]
    if len(payload) == 0 or (len(payload) % 2) != 0:
        return False, "payload byte length invalid for float16"

    if meta_path is not None and Path(meta_path).exists():
        try:
            meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
        except Exception as exc:
            return False, f"unreadable meta JSON ({exc})"
        manifest = meta.get("weights_manifest")
        if not isinstance(manifest, list) or len(manifest) != n_tensors:
            return False, f"weights_manifest length mismatch (header={n_tensors}, meta={len(manifest) if isinstance(manifest, list) else 'missing'})"
        expected_offset = _FP16_HEADER_STRUCT.size
        for entry in manifest:
            off = int(entry.get("offset", -1))
            nb = int(entry.get("nbytes", -1))
            dt = str(entry.get("dtype", "float16"))
            if dt not in ("float16", "float32"):
                return False, f"unsupported tensor dtype {dt!r}"
            item_b = 2 if dt == "float16" else 4
            shape = entry.get("shape") or []
            n_el = 1
            for s in shape:
                n_el *= int(s)
            if off != expected_offset or nb != n_el * item_b:
                return False, f"tensor {entry.get('name')} offset/size mismatch"
            np_dt = "<f2" if dt == "float16" else "<f4"
            arr = np.frombuffer(data, dtype=np_dt, count=n_el, offset=off)
            if not np.all(np.isfinite(arr)):
                return False, f"non-finite values in tensor {entry.get('name')}"
            expected_offset += nb
        if expected_offset != len(data):
            return False, f"file length {len(data)} != manifest end {expected_offset}"
        fmt = meta.get("fp16_format") or {}
        if fmt.get("sha256"):
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha != fmt["sha256"]:
                return False, "fp16_format sha256 mismatch"
    return True, "ok"


def _keep_fp32_tensor(name: str, arr: np.ndarray) -> bool:
    """Keep tiny 1D biases/LayerNorms and final output head (< 1% of bytes) in FP32 so FP16 bundle matches < 0.05s."""
    if arr.ndim <= 1:
        return True
    if name.startswith("hop_head.") or name.startswith("corr_fc2."):
        return True
    return False


def write_fp16_weights(weights: dict[str, np.ndarray], bin_path: str | Path) -> tuple[list[dict], dict]:
    """Write compact mixed FP16 flat-weight binary (>99% float16 matrices + FP32 1D/head tensors) with ``WWTGFP16`` header."""
    bp = Path(bin_path)
    bp.parent.mkdir(parents=True, exist_ok=True)
    names = sorted(weights.keys())
    header = _FP16_HEADER_STRUCT.pack(TRACK_GRAPH_FP16_MAGIC, TRACK_GRAPH_FP16_VERSION, len(names))
    chunks = [header]
    offset = len(header)
    manifest: list[dict] = []
    for nm in names:
        arr32 = np.ascontiguousarray(np.asarray(weights[nm], dtype=np.float32))
        if _keep_fp32_tensor(nm, arr32):
            arr_out = np.ascontiguousarray(arr32, dtype="<f4")
            dt_label = "float32"
        else:
            arr_out = np.clip(arr32, np.float32(-65504.0), np.float32(65504.0)).astype("<f2")
            dt_label = "float16"
        raw = arr_out.tobytes()
        manifest.append({
            "name": nm,
            "shape": [int(s) for s in arr_out.shape],
            "dtype": dt_label,
            "offset": int(offset),
            "nbytes": int(len(raw)),
        })
        chunks.append(raw)
        offset += len(raw)
    blob = b"".join(chunks)
    bp.write_bytes(blob)
    fmt = {
        "magic": TRACK_GRAPH_FP16_MAGIC.decode("ascii"),
        "version": TRACK_GRAPH_FP16_VERSION,
        "n_tensors": len(manifest),
        "total_bytes": int(len(blob)),
        "sha256": hashlib.sha256(blob).hexdigest(),
    }
    return manifest, fmt


def read_fp16_weights(bin_path: str | Path, manifest: list[dict]) -> dict[str, np.ndarray]:
    """Read ``track_graph_fp16.bin`` back into a dict of float32 numpy arrays."""
    data = Path(bin_path).read_bytes()
    if len(data) < _FP16_HEADER_STRUCT.size:
        raise ValueError("track_graph_fp16.bin is truncated")
    magic, version, n_tensors = _FP16_HEADER_STRUCT.unpack_from(data, 0)
    if magic != TRACK_GRAPH_FP16_MAGIC or version != TRACK_GRAPH_FP16_VERSION:
        raise ValueError(f"invalid track_graph_fp16.bin header: magic={magic!r} version={version}")
    if len(manifest) != n_tensors:
        raise ValueError(f"manifest count {len(manifest)} != header tensor count {n_tensors}")
    out: dict[str, np.ndarray] = {}
    for entry in manifest:
        off = int(entry["offset"])
        nb = int(entry["nbytes"])
        dt = str(entry.get("dtype", "float16"))
        np_dt = "<f4" if dt == "float32" else "<f2"
        item_b = 4 if dt == "float32" else 2
        shape = tuple(int(s) for s in entry["shape"])
        arr = np.frombuffer(data, dtype=np_dt, count=nb // item_b, offset=off).reshape(shape)
        out[str(entry["name"])] = np.ascontiguousarray(arr.astype(np.float32))
    return out


# ----------------------------------------------------------------------------- Training Helpers (MLX)

def _iter_batches_mlx(ds: CorridorDataset, batch_size: int, shuffle: bool, rng: np.random.Generator):
    n = ds.n_sequences
    idx = np.arange(n, dtype=np.int64)
    if shuffle:
        rng.shuffle(idx)
    ks = np.arange(1, ds.max_k + 1, dtype=np.float32)[None, :]
    for start in range(0, n, batch_size):
        b = idx[start : start + batch_size]
        tm = ds.target_mask[b]
        vlen = np.where(tm > 0.5, ks, 0.0).max(axis=1, keepdims=True)
        vm = (ks <= np.maximum(vlen, 1.0)).astype(np.float32)
        yield (
            mx.array(ds.train_state[b]),
            mx.array(ds.hop_feats[b]),
            mx.array(ds.origin_stop_id[b]),
            mx.array(ds.hop_stop_ids[b]),
            mx.array(ds.route_dir_id[b]),
            mx.array(ds.sched_hop_sec[b]),
            mx.array(ds.targets[b]),
            mx.array(tm),
            mx.array(vm),
        )


def _predict_mlx_dataset(
    model, ds: CorridorDataset, batch_size: int = 2048, *, exact_fp32: bool = False
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    model.eval()
    n = ds.n_sequences
    if n == 0:
        z = np.zeros((0, ds.max_k), dtype=np.float32)
        return z, z, z, np.zeros((0, 1), dtype=np.float32)
    p10s, p50s, p90s, rhos = [], [], [], []
    rng = np.random.default_rng(0)
    stream_ctx = mx.stream(mx.cpu) if exact_fp32 else mx.stream(mx.default_device())
    with stream_ctx:
        for ts, hf, osid, hsid, rdid, sh, _y, _tm, vm in _iter_batches_mlx(ds, batch_size, shuffle=False, rng=rng):
            q10, q50, q90, rho = model(ts, hf, osid, hsid, rdid, sh, vm)
            mx.eval(q10, q50, q90, rho)
            p10s.append(np.asarray(q10, dtype=np.float32))
            p50s.append(np.asarray(q50, dtype=np.float32))
            p90s.append(np.asarray(q90, dtype=np.float32))
            rhos.append(np.asarray(rho, dtype=np.float32))
    return (
        np.concatenate(p10s, axis=0),
        np.concatenate(p50s, axis=0),
        np.concatenate(p90s, axis=0),
        np.concatenate(rhos, axis=0),
    )


def _eval_val_loss_mlx(model, ds: CorridorDataset, batch_size: int = 2048) -> tuple[float, float]:
    model.eval()
    if ds.n_sequences == 0:
        return float("nan"), float("nan")
    tot_loss = tot_abs = tot_m = 0.0
    rng = np.random.default_rng(0)
    for ts, hf, osid, hsid, rdid, sh, y, tm, vm in _iter_batches_mlx(ds, batch_size, shuffle=False, rng=rng):
        q10, q50, q90, rho = model(ts, hf, osid, hsid, rdid, sh, vm)
        loss = coherent_pinball_crps_loss(q10, q50, q90, rho, y, tm)
        cnt = mx.sum(tm)
        abs_e = mx.sum(mx.abs(y - q50) * tm)
        mx.eval(loss, cnt, abs_e)
        c = float(cnt.item())
        tot_loss += float(loss.item()) * c
        tot_abs += float(abs_e.item())
        tot_m += c
    if tot_m <= 0:
        return float("nan"), float("nan")
    return tot_loss / tot_m, tot_abs / tot_m


def _snapshot_weights_mlx(model) -> list[tuple[str, object]]:
    return [(k, mx.array(v)) for k, v in tree_flatten(model.parameters())]


# ----------------------------------------------------------------------------- Production TrackGraphModel Wrapper

@dataclass
class TrackGraphModel:
    """Production ``TrackGraphNet`` wrapper matching :class:`ArrivalModel`'s serving & persistence contract.

    Supports Apple MLX GPU training & inference, zero-MLX Pure-NumPy CPU inference, standard ONNX
    export (``export_onnx``), compact ~1.1 MB FP16 flat-weight bundle export (``export_fp16_bundle``),
    day-pattern :class:`Profiles`, and Stage 2 :class:`LiveFeedFusionModel`.
    """
    config: TrackGraphConfig = field(default_factory=TrackGraphConfig)
    vocab: CorridorVocab = field(default_factory=CorridorVocab)
    state_scaler: FeatureScaler | None = None
    hop_scaler: FeatureScaler | None = None
    weights: dict[str, np.ndarray] = field(default_factory=dict)
    mlx_model: object | None = None
    cqr_by_k: dict[int, tuple[float, float]] = field(default_factory=dict)
    cqr_global: tuple[float, float] = (0.0, 0.0)
    card: dict = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)
    profiles: Profiles | None = None
    fusion_model: LiveFeedFusionModel | None = None
    merge_junctions: pd.DataFrame | None = None
    features: list[str] = field(default_factory=lambda: list(TRACK_GRAPH_INPUT_FEATURES))
    backend: str = "numpy"
    device: str = ""
    train_seconds: float = 0.0
    n_train: int = 0

    @property
    def ready(self) -> bool:
        return (self.mlx_model is not None or bool(self.weights)) and self.state_scaler is not None and self.hop_scaler is not None

    @property
    def n_params(self) -> int:
        w = self._ensure_numpy_weights()
        return int(sum(int(v.size) for v in w.values()))

    def _ensure_numpy_weights(self) -> dict[str, np.ndarray]:
        if not self.weights and self.mlx_model is not None and _HAS_MLX:
            self.weights = extract_numpy_weights(self.mlx_model)
        return self.weights

    def with_profiles(self, rows: pd.DataFrame) -> pd.DataFrame:
        """Fill day-pattern profile features (including ``sum_k1_prof``) when missing."""
        if self.profiles is None or not self.profiles.ready or rows.empty:
            return rows
        have = all(c in rows.columns and rows[c].notna().all() for c in PROFILE_FEATURES)
        if have:
            return rows
        if not {"u", "d", "route_id", "direction", "k", "daytype", "hour"} <= set(rows.columns):
            return rows
        prof = self.profiles.apply(rows)
        out = rows.copy()
        for c in PROFILE_FEATURES:
            cur = out[c] if c in out.columns else pd.Series(np.nan, index=out.index)
            out[c] = cur.where(cur.notna(), prof[c])
        return out

    def _postprocess_predictions(
        self,
        p10_g: np.ndarray,
        p50_g: np.ndarray,
        p90_g: np.ndarray,
        rho_g: np.ndarray,
        ds: CorridorDataset,
        index: pd.Index,
        apply_cqr: bool = True,
    ) -> pd.DataFrame:
        p10 = p10_g[ds.row_seq_idx, ds.row_hop_idx].astype(np.float64)
        p50 = p50_g[ds.row_seq_idx, ds.row_hop_idx].astype(np.float64)
        p90 = p90_g[ds.row_seq_idx, ds.row_hop_idx].astype(np.float64)
        rho = rho_g[ds.row_seq_idx, 0].astype(np.float64)

        over = ds.row_orig_k > self.config.max_k
        if over.any():
            scale = ds.row_orig_k[over].astype(np.float64) / float(self.config.max_k)
            base_p50 = p50[over].copy()
            p50[over] = base_p50 * scale
            p10[over] = p50[over] - (base_p50 - p10[over]) * np.sqrt(scale)
            p90[over] = p50[over] + (p90[over] - base_p50) * np.sqrt(scale)

        if apply_cqr and (self.cqr_by_k or self.cqr_global != (0.0, 0.0)):
            p10, p50, p90 = _apply_cqr_and_monotone(p10, p50, p90, ds.row_orig_k, self.cqr_by_k, self.cqr_global)
        else:
            p10 = np.minimum(p10, p50)
            p90 = np.maximum(p90, p50)
        return pd.DataFrame({"p10": p10, "p50": p50, "p90": p90, "rho_corr": rho}, index=index)

    def predict_numpy(
        self,
        rows: pd.DataFrame,
        *,
        batch_size: int = 2048,
        apply_cqr: bool = True,
    ) -> pd.DataFrame:
        """Pure-NumPy prediction aligned 1:1 with ``rows.index`` (zero MLX runtime dependency)."""
        if rows is None or len(rows) == 0:
            return pd.DataFrame(columns=["p10", "p50", "p90", "rho_corr"])
        if not self.ready:
            raise RuntimeError("TrackGraphModel is not fitted/loaded")
        df = self.with_profiles(rows)
        ds, _, _ = build_corridor_sequences(
            df, self.vocab, max_k=self.config.max_k,
            state_scaler=self.state_scaler, hop_scaler=self.hop_scaler, fit_scalers=False,
        )
        w = self._ensure_numpy_weights()
        p10_g, p50_g, p90_g, rho_g = predict_numpy_dataset(w, self.config, ds, batch_size=batch_size)
        return self._postprocess_predictions(p10_g, p50_g, p90_g, rho_g, ds, rows.index, apply_cqr=apply_cqr)

    def predict(
        self,
        rows: pd.DataFrame,
        *,
        batch_size: int = 2048,
        apply_cqr: bool = True,
        use_numpy: bool = False,
        exact_fp32: bool | None = None,
    ) -> pd.DataFrame:
        """Predict calibrated ``p10, p50, p90`` (and ``rho_corr``) matching :class:`ArrivalModel.predict`."""
        if rows is None or len(rows) == 0:
            return pd.DataFrame(columns=["p10", "p50", "p90", "rho_corr"])
        if use_numpy or self.mlx_model is None or not _HAS_MLX:
            return self.predict_numpy(rows, batch_size=batch_size, apply_cqr=apply_cqr)
        df = self.with_profiles(rows)
        ds, _, _ = build_corridor_sequences(
            df, self.vocab, max_k=self.config.max_k,
            state_scaler=self.state_scaler, hop_scaler=self.hop_scaler, fit_scalers=False,
        )
        # On Apple M5 Metal 4 NAX GPUs, float32 matmul uses TF32 (~6e-4 rel); run small batches in exact IEEE FP32
        # on MLX CPU stream so live serving & unit tests match NumPy/ONNX within < 1e-4s, while large batches use GPU.
        use_exact = (ds.n_sequences <= 512 and self.config.dtype == "float32") if exact_fp32 is None else bool(exact_fp32)
        p10_g, p50_g, p90_g, rho_g = _predict_mlx_dataset(self.mlx_model, ds, batch_size=batch_size, exact_fp32=use_exact)
        return self._postprocess_predictions(p10_g, p50_g, p90_g, rho_g, ds, rows.index, apply_cqr=apply_cqr)

    def _meta_payload(self, weights_manifest: list[dict] | None = None, fp16_format: dict | None = None) -> dict:
        meta: dict = {
            "version": 1,
            "model_type": "TrackGraphNet",
            "config": asdict(self.config),
            "vocab": self.vocab.to_dict(),
            "state_scaler": self.state_scaler.to_dict() if self.state_scaler else None,
            "hop_scaler": self.hop_scaler.to_dict() if self.hop_scaler else None,
            "state_features": list(STATE_FEATURE_COLS),
            "hop_features": list(HOP_FEATURE_NAMES),
            "cqr_by_k": {str(k): [float(v[0]), float(v[1])] for k, v in self.cqr_by_k.items()},
            "cqr_global": [float(self.cqr_global[0]), float(self.cqr_global[1])],
            "history": self.history,
            "device": self.device,
            "train_seconds": float(self.train_seconds),
            "n_train": int(self.n_train),
            "n_params": self.n_params if self.ready else 0,
        }
        if self.merge_junctions is not None and not self.merge_junctions.empty:
            meta["merge_junctions"] = merge_junctions_to_records(self.merge_junctions)
        if weights_manifest is not None:
            meta["weights_manifest"] = weights_manifest
        if fp16_format is not None:
            meta["fp16_format"] = fp16_format
        return meta

    def export_onnx(self, out_path: str | Path, *, opset: int = 17, verify: bool = True) -> Path:
        """Export validated standard ONNX model (opset 17) to ``out_path``."""
        if not self.ready:
            raise RuntimeError("TrackGraphModel is not fitted/loaded")
        return export_track_graph_onnx(self._ensure_numpy_weights(), self.config, out_path, opset=opset, verify=verify)

    def export_fp16_bundle(self, out_dir: str | Path) -> tuple[Path, Path]:
        """Export compact FP16 flat-weight binary ``track_graph_fp16.bin`` + ``track_graph.meta.json``."""
        if not self.ready:
            raise RuntimeError("TrackGraphModel is not fitted/loaded")
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        bin_path = d / "track_graph_fp16.bin"
        meta_path = d / "track_graph.meta.json"
        w = self._ensure_numpy_weights()
        w_manifest, fp16_fmt = write_fp16_weights(w, bin_path)
        meta = self._meta_payload(weights_manifest=w_manifest, fp16_format=fp16_fmt)
        meta_path.write_text(json.dumps(meta, indent=1), encoding="utf-8")
        if self.profiles is not None and self.profiles.ready:
            import joblib
            joblib.dump(self.profiles, d / "track_graph_profiles.joblib", compress=3)
        if self.fusion_model is not None and self.fusion_model.ready:
            import joblib
            joblib.dump(self.fusion_model, d / "track_graph_fusion.joblib", compress=3)
        return bin_path, meta_path

    def save(
        self,
        out_dir: str | Path,
        *,
        export_onnx: bool = False,
        export_fp16: bool = True,
    ) -> Path:
        """Save model directory containing ``track_graph.meta.json``, ``track_graph.card.json``,
        ``.safetensors`` (when MLX present) / ``.npz``, optional ``track_graph_fp16.bin`` & ``track_graph.onnx``."""
        d = Path(out_dir)
        if d.suffix in (".safetensors", ".json", ".bin", ".onnx"):
            d = d.parent
        d.mkdir(parents=True, exist_ok=True)

        w = self._ensure_numpy_weights()
        if _HAS_MLX and self.mlx_model is not None:
            flat = dict(tree_flatten(self.mlx_model.parameters()))
            mx.save_safetensors(str(d / "track_graph.safetensors"), flat)
        elif w:
            np.savez(str(d / "track_graph_weights.npz"), **w)

        w_manifest = None
        fp16_fmt = None
        if export_fp16 and w:
            w_manifest, fp16_fmt = write_fp16_weights(w, d / "track_graph_fp16.bin")

        meta = self._meta_payload(weights_manifest=w_manifest, fp16_format=fp16_fmt)
        (d / "track_graph.meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")

        if export_onnx and w:
            self.export_onnx(d / "track_graph.onnx", verify=True)

        if self.profiles is not None and self.profiles.ready:
            import joblib
            joblib.dump(self.profiles, d / "track_graph_profiles.joblib", compress=3)
        if self.fusion_model is not None and self.fusion_model.ready:
            import joblib
            joblib.dump(self.fusion_model, d / "track_graph_fusion.joblib", compress=3)

        if self.card:
            (d / "track_graph.card.json").write_text(json.dumps(self.card, default=str, indent=1), encoding="utf-8")
        return d

    @classmethod
    def load_fp16_bundle(cls, out_dir: str | Path) -> "TrackGraphModel":
        """Load compact ``track_graph_fp16.bin`` + ``track_graph.meta.json`` with zero MLX dependency."""
        d = Path(out_dir)
        if d.is_file():
            d = d.parent
        meta_path = d / "track_graph.meta.json"
        bin_path = d / "track_graph_fp16.bin"
        ok, reason = verify_fp16_binary(bin_path, meta_path)
        if not ok:
            raise ValueError(f"invalid FP16 bundle at {d}: {reason}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        cfg_d = dict(meta["config"])
        cfg_d["conv_dilations"] = tuple(cfg_d["conv_dilations"])
        cfg = TrackGraphConfig(**cfg_d)
        weights = read_fp16_weights(bin_path, meta["weights_manifest"])
        card_path = d / "track_graph.card.json"
        card = json.loads(card_path.read_text(encoding="utf-8")) if card_path.exists() else {}
        mj = merge_junctions_from_records(meta.get("merge_junctions")) if meta.get("merge_junctions") else None

        profiles = None
        if (d / "track_graph_profiles.joblib").exists():
            import joblib
            profiles = joblib.load(d / "track_graph_profiles.joblib")
        fusion = None
        if (d / "track_graph_fusion.joblib").exists():
            import joblib
            fusion = joblib.load(d / "track_graph_fusion.joblib")

        return cls(
            config=cfg,
            vocab=CorridorVocab.from_dict(meta["vocab"]),
            state_scaler=FeatureScaler.from_dict(meta["state_scaler"]),
            hop_scaler=FeatureScaler.from_dict(meta["hop_scaler"]),
            weights=weights,
            mlx_model=None,
            cqr_by_k={int(k): (float(v[0]), float(v[1])) for k, v in (meta.get("cqr_by_k") or {}).items()},
            cqr_global=tuple(float(x) for x in meta.get("cqr_global", [0.0, 0.0])),
            card=card,
            history=meta.get("history") or [],
            profiles=profiles,
            fusion_model=fusion,
            merge_junctions=mj,
            backend="numpy_fp16",
            device="cpu",
            train_seconds=float(meta.get("train_seconds", 0.0)),
            n_train=int(meta.get("n_train", 0)),
        )

    @classmethod
    def load(cls, path: str | Path, *, prefer_mlx: bool = True) -> "TrackGraphModel":
        """Load a saved ``TrackGraphModel`` directory (using MLX if available, else FP16/NumPy seamlessly)."""
        p = Path(path)
        d = p.parent if p.is_file() else p
        meta_path = d / "track_graph.meta.json"
        if not meta_path.exists():
            raise FileNotFoundError(f"missing {meta_path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        cfg_d = dict(meta["config"])
        cfg_d["conv_dilations"] = tuple(cfg_d["conv_dilations"])
        cfg = TrackGraphConfig(**cfg_d)

        st_path = d / "track_graph.safetensors"
        fp16_path = d / "track_graph_fp16.bin"
        npz_path = d / "track_graph_weights.npz"

        mlx_model = None
        weights: dict[str, np.ndarray] = {}
        backend = "numpy"
        device = "cpu"

        if prefer_mlx and _HAS_MLX and st_path.exists():
            mlx_model = TrackGraphNet(cfg)
            if cfg.dtype == "bfloat16":
                mlx_model.set_dtype(mx.bfloat16)
            loaded = mx.load(str(st_path))
            mlx_model.load_weights(list(loaded.items()))
            mlx_model.eval()
            mx.eval(mlx_model.parameters())
            weights = extract_numpy_weights(mlx_model)
            backend = "mlx"
            device = str(mx.default_device())
        elif fp16_path.exists() and meta.get("weights_manifest"):
            return cls.load_fp16_bundle(d)
        elif npz_path.exists():
            with np.load(str(npz_path)) as npz:
                weights = {k: np.ascontiguousarray(npz[k], dtype=np.float32) for k in npz.files}
            backend = "numpy"
        elif _HAS_MLX and st_path.exists():
            loaded = mx.load(str(st_path))
            weights = {str(k): np.ascontiguousarray(np.asarray(v.astype(mx.float32), dtype=np.float32)) for k, v in loaded.items()}
            backend = "numpy"
        else:
            raise FileNotFoundError(f"no weights found in {d} (expected track_graph.safetensors, track_graph_fp16.bin, or track_graph_weights.npz)")

        card_path = d / "track_graph.card.json"
        card = json.loads(card_path.read_text(encoding="utf-8")) if card_path.exists() else {}
        mj = merge_junctions_from_records(meta.get("merge_junctions")) if meta.get("merge_junctions") else None

        profiles = None
        if (d / "track_graph_profiles.joblib").exists():
            import joblib
            profiles = joblib.load(d / "track_graph_profiles.joblib")
        fusion = None
        if (d / "track_graph_fusion.joblib").exists():
            import joblib
            fusion = joblib.load(d / "track_graph_fusion.joblib")

        return cls(
            config=cfg,
            vocab=CorridorVocab.from_dict(meta["vocab"]),
            state_scaler=FeatureScaler.from_dict(meta["state_scaler"]),
            hop_scaler=FeatureScaler.from_dict(meta["hop_scaler"]),
            weights=weights,
            mlx_model=mlx_model,
            cqr_by_k={int(k): (float(v[0]), float(v[1])) for k, v in (meta.get("cqr_by_k") or {}).items()},
            cqr_global=tuple(float(x) for x in meta.get("cqr_global", [0.0, 0.0])),
            card=card,
            history=meta.get("history") or [],
            profiles=profiles,
            fusion_model=fusion,
            merge_junctions=mj,
            backend=backend,
            device=device,
            train_seconds=float(meta.get("train_seconds", 0.0)),
            n_train=int(meta.get("n_train", 0)),
        )

    @classmethod
    def train(
        cls,
        train_df: pd.DataFrame,
        val_df: pd.DataFrame | None = None,
        *,
        config: TrackGraphConfig | None = None,
        epochs: int = 12,
        batch_size: int = 512,
        lr: float = 2e-3,
        weight_decay: float = 1e-4,
        grad_clip: float = 2.0,
        patience: int = 4,
        calibrate_cqr: bool = True,
        fit_profiles: bool = True,
        merge_junctions: pd.DataFrame | None = None,
        seed: int = 42,
    ) -> "TrackGraphModel":
        """Train ``TrackGraphNet`` natively on Apple MLX Metal GPU with Val-only horizon-exact CQR."""
        if not _HAS_MLX:
            raise RuntimeError("Apple MLX (`mlx`) is required to train TrackGraphModel")
        t0 = time.time()
        mx.random.seed(seed)
        rng = np.random.default_rng(seed)

        profiles: Profiles | None = None
        tr_use = train_df
        va_use = val_df
        if fit_profiles and len(train_df) >= 20 and {"u", "d", "route_id", "direction", "k", "daytype", "hour", "delta_sec"} <= set(train_df.columns):
            profiles = Profiles().fit(train_df)
            if "sum_k1_prof" not in train_df.columns or train_df["sum_k1_prof"].isna().all():
                prof_tr = profiles.apply(train_df)
                tr_use = train_df.copy()
                for c in PROFILE_FEATURES:
                    tr_use[c] = prof_tr[c].values
            if va_use is not None and not va_use.empty and ("sum_k1_prof" not in va_use.columns or va_use["sum_k1_prof"].isna().all()):
                prof_va = profiles.apply(va_use)
                va_use = va_use.copy()
                for c in PROFILE_FEATURES:
                    va_use[c] = prof_va[c].values

        vocab = CorridorVocab.fit(tr_use)
        cfg = config or TrackGraphConfig()
        cfg = TrackGraphConfig(
            max_k=cfg.max_k,
            state_dim=len(STATE_FEATURE_COLS),
            hop_dim=len(HOP_FEATURE_NAMES),
            n_stops=max(cfg.n_stops, len(vocab.stop_to_id) + 16),
            n_routes=max(cfg.n_routes, len(vocab.route_to_id) + 8),
            d_model=cfg.d_model,
            d_stop=cfg.d_stop,
            d_route=cfg.d_route,
            conv_dilations=tuple(cfg.conv_dilations),
            n_attn_layers=cfg.n_attn_layers,
            n_heads=cfg.n_heads,
            dropout=cfg.dropout,
            causal_attn=cfg.causal_attn,
            dtype=cfg.dtype,
        )

        train_ds, sc_state, sc_hop = build_corridor_sequences(tr_use, vocab, max_k=cfg.max_k, fit_scalers=True)
        if va_use is not None and not va_use.empty:
            val_ds, _, _ = build_corridor_sequences(va_use, vocab, max_k=cfg.max_k, state_scaler=sc_state, hop_scaler=sc_hop)
        else:
            val_ds = None

        model = TrackGraphNet(cfg)
        if cfg.dtype == "bfloat16":
            model.set_dtype(mx.bfloat16)
        mx.eval(model.parameters())

        steps_per_epoch = max(1, math.ceil(max(1, train_ds.n_sequences) / batch_size))
        total_steps = max(1, epochs * steps_per_epoch)
        lr_sched = optim.cosine_decay(lr, total_steps, end=lr * 0.05)
        optimizer = optim.AdamW(learning_rate=lr_sched, weight_decay=weight_decay)

        def loss_fn(mdl, ts, hf, osid, hsid, rdid, sh, y, tm, vm):
            q10, q50, q90, rho = mdl(ts, hf, osid, hsid, rdid, sh, vm)
            return coherent_pinball_crps_loss(q10, q50, q90, rho, y, tm)

        loss_and_grad = nn.value_and_grad(model, loss_fn)
        history: list[dict] = []
        best_val = float("inf")
        best_weights = _snapshot_weights_mlx(model)
        stale = 0

        for ep in range(1, epochs + 1):
            ep_t0 = time.time()
            model.train()
            tr_loss_sum = 0.0
            tr_steps = 0
            for ts, hf, osid, hsid, rdid, sh, y, tm, vm in _iter_batches_mlx(train_ds, batch_size, shuffle=True, rng=rng):
                loss, grads = loss_and_grad(model, ts, hf, osid, hsid, rdid, sh, y, tm, vm)
                if grad_clip > 0:
                    grads, _ = optim.clip_grad_norm(grads, max_norm=grad_clip)
                optimizer.update(model, grads)
                mx.eval(loss, model.parameters(), optimizer.state)
                tr_loss_sum += float(loss.item())
                tr_steps += 1

            tr_loss = tr_loss_sum / max(1, tr_steps)
            if val_ds is not None and val_ds.n_sequences > 0:
                val_loss, val_mae = _eval_val_loss_mlx(model, val_ds, batch_size=max(batch_size, 1024))
            else:
                val_loss, val_mae = tr_loss, float("nan")
            rec = {
                "epoch": ep,
                "train_loss": round(tr_loss, 4),
                "val_loss": round(val_loss, 4) if math.isfinite(val_loss) else None,
                "val_mae": round(val_mae, 2) if math.isfinite(val_mae) else None,
                "seconds": round(time.time() - ep_t0, 2),
            }
            history.append(rec)
            log.info(
                "TrackGraphNet ep %d/%d: train_loss=%.3f val_loss=%.3f val_mae=%.2fs (%.2fs)",
                ep, epochs, tr_loss, val_loss, val_mae if math.isfinite(val_mae) else -1.0, rec["seconds"],
            )
            if math.isfinite(val_loss) and val_loss < best_val - 1e-4:
                best_val = val_loss
                best_weights = _snapshot_weights_mlx(model)
                stale = 0
            else:
                stale += 1
                if stale >= patience:
                    break

        model.load_weights(best_weights)
        model.eval()
        mx.eval(model.parameters())

        cqr_by_k: dict[int, tuple[float, float]] = {}
        cqr_global = (0.0, 0.0)
        if calibrate_cqr and val_ds is not None and val_ds.n_sequences > 0 and va_use is not None:
            vp10, vp50, vp90, _ = _predict_mlx_dataset(model, val_ds, batch_size=max(batch_size, 1024))
            v_p10 = vp10[val_ds.row_seq_idx, val_ds.row_hop_idx]
            v_p50 = vp50[val_ds.row_seq_idx, val_ds.row_hop_idx]
            v_p90 = vp90[val_ds.row_seq_idx, val_ds.row_hop_idx]
            cqr_by_k, cqr_global = fit_cqr(va_use["delta_sec"].values, v_p10, v_p50, v_p90, val_ds.row_orig_k)

        weights_np = extract_numpy_weights(model)
        return cls(
            config=cfg,
            vocab=vocab,
            state_scaler=sc_state,
            hop_scaler=sc_hop,
            weights=weights_np,
            mlx_model=model,
            cqr_by_k=cqr_by_k,
            cqr_global=cqr_global,
            history=history,
            profiles=profiles,
            merge_junctions=merge_junctions,
            backend="mlx",
            device=str(mx.default_device()),
            train_seconds=round(time.time() - t0, 2),
            n_train=int(len(train_df)),
        )


def load_fp16_bundle(out_dir: str | Path) -> TrackGraphModel:
    """Load compact ``track_graph_fp16.bin`` + ``track_graph.meta.json`` into a pure-NumPy :class:`TrackGraphModel`."""
    return TrackGraphModel.load_fp16_bundle(out_dir)
