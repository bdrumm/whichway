"""Spatiotemporal Track-Graph Neural Model (``TrackGraphNet``) on Apple MLX (Metal 4 GPU).

Encodes active train state plus the downstream corridor hop sequence ``(e_1, ..., e_K)``
(up to ``K = 25`` hops) through:
  1. Learned route + stop embeddings and FiLM-conditioned train-state fusion;
  2. A Residual 1D Dilated-Conv stack (dilations 1, 2, 4) capturing local bunching & spillback;
  3. Corridor Axial Self-Attention Transformer blocks (bidirectional or causal) propagating
     downstream merge jams and upstream congestion across the entire corridor;
  4. A Coherent Additive Distributional Head predicting per-hop marginals
     ``(delta_p50_j, scale_lo_j, scale_hi_j)`` and a state-dependent corridor correlation
     ``rho_corr in (0, 1)``, cumulatively aggregated across ``j = 1..k`` to emit strictly
     monotonic, zero-crossing ``(p10, p50, p90)`` forecasts for ALL ``k = 1..K`` in a single
     GPU forward pass!

Trained natively on Apple Silicon Metal GPU (``Device(gpu, 0)``) with multi-horizon Pinball
loss + 5-quantile split-normal CRPS approximation + calibration regularization, AdamW +
cosine LR schedule, and chronological validation early stopping.
"""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import mlx.core as mx
import mlx.nn as nn
import mlx.optimizers as optim
from mlx.utils import tree_flatten
import numpy as np
import pandas as pd

from mta_delay_insights.models.arrival import _apply_cqr_and_monotone, fit_cqr

log = logging.getLogger("research.track_graph_mlx")

DEFAULT_MAX_K = 25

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
    # Novel physics state features (0-filled cleanly if absent)
    "trk_gap_ahead", "trk_leader_lateness", "trk_leader_diff_route",
    "trk_leader2_lateness", "trk_gap_ratio",
    "inbound_lateness", "layover_slack", "turnaround_excess",
    "recent_stop_dwell_sec", "headway_excess_sec", "station_activity", "newell_crowding_pressure",
]

# Per-hop feature dimension count (derived inside build_corridor_sequences)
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

# Gaussian z-ratio z_{0.75} / z_{0.90} for 5-quantile split-normal CRPS approximation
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
    dtype: str = "float32"  # "float32" or "bfloat16"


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
            mu = np.nanmean(flat, axis=0)
            sd = np.nanstd(flat, axis=0)
        mu = np.where(np.isfinite(mu), mu, 0.0)
        sd = np.where(np.isfinite(sd) & (sd > 1e-5), sd, 1.0)
        return cls(mean=mu.astype(np.float32), std=sd.astype(np.float32))

    def transform(self, x: np.ndarray, clip: float = 10.0) -> np.ndarray:
        arr = np.asarray(x, dtype=np.float32)
        out = (arr - self.mean) / self.std
        out = np.where(np.isfinite(out), out, 0.0)
        return np.clip(out, -clip, clip).astype(np.float32)

    def to_dict(self) -> dict:
        return {"mean": self.mean.tolist(), "std": self.std.tolist()}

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
        rt_dir = (df["route_id"].astype(str) + "_" + df["direction"].fillna("").astype(str)).unique()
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
    """Packed corridor sequences ready for Apple MLX GPU batching."""
    train_state: np.ndarray    # (N, D_state) float32
    hop_feats: np.ndarray      # (N, K, D_hop) float32
    origin_stop_id: np.ndarray # (N,) int32
    hop_stop_ids: np.ndarray   # (N, K) int32
    route_dir_id: np.ndarray   # (N,) int32
    sched_hop_sec: np.ndarray  # (N, K) float32 (raw positive seconds for physical monotonicity floor)
    targets: np.ndarray        # (N, K) float32 (delta_sec)
    target_mask: np.ndarray    # (N, K) float32 (1.0 where horizon k observed)
    seq_t: np.ndarray          # (N,) float64 (origin timestamp)
    # Row-to-(seq, hop) inverse mapping for exact DataFrame alignment
    row_seq_idx: np.ndarray    # (M,) int32
    row_hop_idx: np.ndarray    # (M,) int32
    row_orig_k: np.ndarray     # (M,) int32
    max_k: int

    @property
    def n_sequences(self) -> int:
        return int(len(self.train_state))


def build_corridor_sequences(
    df: pd.DataFrame,
    vocab: CorridorVocab,
    *,
    max_k: int = DEFAULT_MAX_K,
    state_scaler: FeatureScaler | None = None,
    hop_scaler: FeatureScaler | None = None,
    fit_scalers: bool = False,
) -> tuple[CorridorDataset, FeatureScaler, FeatureScaler]:
    """Pack tabular ``(trip_key, u, d, k)`` feature rows into padded ``(N_seq, K, D)`` corridor tensors."""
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

    # Assign contiguous sequence IDs per (trip_key, u) using pandas MultiIndex factorization (vectorized!)
    seq_keys = pd.MultiIndex.from_arrays([df["trip_key"].astype(str).values, df["u"].astype(str).values])
    seq_codes, _ = pd.factorize(seq_keys, sort=False)
    seq_codes = seq_codes.astype(np.int32)
    n_seq = int(seq_codes.max()) + 1

    # Extract state matrix at first occurrence of each sequence
    first_pos = np.empty(n_seq, dtype=np.int64)
    # Reverse pass guarantees first index wins
    first_pos[seq_codes[::-1]] = np.arange(n_rows - 1, -1, -1, dtype=np.int64)

    state_raw = np.full((n_seq, len(STATE_FEATURE_COLS)), np.nan, dtype=np.float32)
    for j, col in enumerate(STATE_FEATURE_COLS):
        if col in df.columns:
            vals = pd.to_numeric(df[col], errors="coerce").values.astype(np.float32)
            state_raw[:, j] = vals[first_pos]

    u_first = df["u"].astype(str).values[first_pos]
    r_first = df["route_id"].astype(str).values[first_pos]
    dir_first = df["direction"].fillna("").astype(str).values[first_pos] if "direction" in df.columns else np.full(n_seq, "")
    origin_stop_id = np.array([vocab.encode_stop(s) for s in u_first], dtype=np.int32)
    route_dir_id = np.array([vocab.encode_route(r, dr) for r, dr in zip(r_first, dir_first)], dtype=np.int32)
    seq_t = pd.to_numeric(df["t"], errors="coerce").fillna(0.0).values.astype(np.float64)[first_pos]

    # Scatter per-horizon columns into (N_seq, K) dense grids cleanly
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
    # Mask out non-finite targets
    if "delta_sec" in df.columns:
        fin_y = np.isfinite(pd.to_numeric(df["delta_sec"], errors="coerce").values)
        bad = in_range & (~fin_y)
        if bad.any():
            target_mask[seq_codes[bad], hop_idx[bad]] = 0.0

    # Stop IDs along corridor
    hop_stop_ids = np.zeros((n_seq, max_k), dtype=np.int32)
    d_ids = np.array([vocab.encode_stop(s) for s in df["d"].astype(str).values[in_range]], dtype=np.int32)
    hop_stop_ids[s_idx, h_idx] = d_ids

    # Cumulative scheduled run time -> exact per-hop scheduled run time (even on sparse k_sets!)
    cum_sched = _scatter("sched_run_sec", np.nan)
    ks_float = np.arange(1, max_k + 1, dtype=np.float32)[None, :]
    # Piecewise-linear interpolation across observed horizons per sequence (anchored at (0, 0))
    # so sum_{j=k1+1}^{k2} sched_hop_j == sched_run_sec(k2) - sched_run_sec(k1) exactly!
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
            # Interpolate interior gaps; extrapolate beyond max observed k using last observed slope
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

    # Convert cumulative corridor features to per-hop marginal differences cleanly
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
    # Zero out padded tail hops so convolutions/attention never read garbage
    # Build valid corridor mask: up to max observed hop per sequence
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


# ----------------------------------------------------------------------------- MLX Neural Architecture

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
        h = self.attn(h, h, h, mask=attn_mask)
        x = x + self.drop1(h)
        h2 = self.ff2(self.drop2(nn.gelu(self.ff1(self.norm2(x)))))
        out = x + self.drop2(h2)
        if valid_mask is not None:
            out = out * valid_mask[:, :, None]
        return out


class TrackGraphNet(nn.Module):
    """Spatiotemporal Corridor Track-Graph Neural Network in pure Apple MLX.

    Predicts strictly monotonic, non-crossing multi-horizon ``(p10, p50, p90)`` for all
    ``k = 1..K`` simultaneously via a Coherent Additive Distributional Head with learned
    corridor-level correlation factor ``rho_corr in (0, 1)``.
    """

    def __init__(self, cfg: TrackGraphConfig):
        super().__init__()
        self.cfg = cfg
        self.stop_emb = nn.Embedding(cfg.n_stops, cfg.d_stop)
        self.route_emb = nn.Embedding(cfg.n_routes, cfg.d_route)
        self.pos_emb = nn.Embedding(cfg.max_k, cfg.d_model)

        # Active train state encoder + FiLM modulator
        state_in = cfg.state_dim + cfg.d_route + cfg.d_stop
        self.state_fc1 = nn.Linear(state_in, cfg.d_model)
        self.state_norm = nn.LayerNorm(cfg.d_model)
        self.state_fc2 = nn.Linear(cfg.d_model, cfg.d_model)
        self.film_gamma = nn.Linear(cfg.d_model, cfg.d_model)
        self.film_beta = nn.Linear(cfg.d_model, cfg.d_model)

        # Per-hop input projection
        self.hop_proj = nn.Linear(cfg.hop_dim + cfg.d_stop, cfg.d_model)
        self.hop_norm = nn.LayerNorm(cfg.d_model)

        # Residual 1D Dilated-Conv stack
        self.conv_blocks = [
            DilatedResConvBlock(cfg.d_model, dilation=d, dropout=cfg.dropout)
            for d in cfg.conv_dilations
        ]
        # Corridor Self-Attention Transformer stack
        self.attn_blocks = [
            CorridorTransformerBlock(cfg.d_model, n_heads=cfg.n_heads, dropout=cfg.dropout)
            for _ in range(cfg.n_attn_layers)
        ]

        # Coherent Additive Distributional Head
        self.out_norm = nn.LayerNorm(cfg.d_model)
        self.hop_head = nn.Linear(cfg.d_model, 3)  # (raw_delta_p50_j, raw_scale_lo_j, raw_scale_hi_j)
        # Corridor correlation head: predicts logit(rho_corr) from pooled corridor + active train state
        self.corr_fc1 = nn.Linear(cfg.d_model * 2, cfg.d_model // 2)
        self.corr_fc2 = nn.Linear(cfg.d_model // 2, 1)

    def _build_attn_mask(self, valid_mask: mx.array, L: int, dtype: mx.Dtype) -> mx.array:
        # valid_mask: (B, L) in {0, 1}; prevent attending to padded key positions
        key_pad = (1.0 - valid_mask)[:, None, None, :] * (-1e4)  # (B, 1, 1, L)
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
        """Forward pass returning ``(p10, p50, p90, rho_corr)`` of shapes ``(B, K)`` and ``(B, 1)``."""
        B, L, _ = hop_feats.shape
        compute_dtype = mx.bfloat16 if self.cfg.dtype == "bfloat16" else mx.float32

        if valid_mask is None:
            valid_mask = mx.ones((B, L), dtype=mx.float32)

        # 1. Encode active train state + route + origin stop
        r_emb = self.route_emb(route_dir_id)
        u_emb = self.stop_emb(origin_stop_id)
        s_in = mx.concatenate([train_state.astype(compute_dtype), r_emb.astype(compute_dtype), u_emb.astype(compute_dtype)], axis=-1)
        s_h = nn.gelu(self.state_norm(self.state_fc1(s_in)))
        s_vec = self.state_fc2(s_h)  # (B, d_model)

        # 2. Encode downstream hop sequence + FiLM state conditioning + positional embedding
        d_emb = self.stop_emb(hop_stop_ids)  # (B, L, d_stop)
        h_in = mx.concatenate([hop_feats.astype(compute_dtype), d_emb.astype(compute_dtype)], axis=-1)
        h = self.hop_norm(self.hop_proj(h_in))
        pos = self.pos_emb(mx.arange(L, dtype=mx.int32))[None, :, :].astype(compute_dtype)
        gamma = 1.0 + 0.1 * mx.tanh(self.film_gamma(s_vec))[:, None, :]
        beta = self.film_beta(s_vec)[:, None, :]
        h = h * gamma + beta + pos + s_vec[:, None, :]

        vm_c = valid_mask.astype(compute_dtype)
        h = h * vm_c[:, :, None]

        # 3. Residual 1D Dilated-Conv stack
        for conv in self.conv_blocks:
            h = conv(h, vm_c)

        # 4. Axial Corridor Self-Attention Transformer stack
        attn_mask = self._build_attn_mask(valid_mask, L, compute_dtype)
        for blk in self.attn_blocks:
            h = blk(h, attn_mask=attn_mask, valid_mask=vm_c)

        # 5. Coherent Additive Distributional Head (always float32 for exact cumulative aggregation!)
        h_out = self.out_norm(h).astype(mx.float32)
        raw = self.hop_head(h_out)  # (B, L, 3)
        raw_p50_j = raw[:, :, 0]
        raw_lo_j = raw[:, :, 1]
        raw_hi_j = raw[:, :, 2]

        # Smooth physical lower bound: a hop cannot run faster than 30% of scheduled time
        # Ensures sched_cum_k + p50_k is strictly increasing along k=1..K!
        sched_f32 = sched_hop_sec.astype(mx.float32)
        floor_j = -0.70 * sched_f32
        delta_p50_j = floor_j + nn.softplus(raw_p50_j - floor_j)

        # Strictly positive per-hop lower & upper marginal spreads (scaled to realistic seconds)
        scale_lo_j = 15.0 * nn.softplus(raw_lo_j) + 1.5
        scale_hi_j = 20.0 * nn.softplus(raw_hi_j) + 1.5

        # Corridor-level correlation factor rho_corr in (0.02, 0.98)
        denom = mx.maximum(mx.sum(valid_mask, axis=1, keepdims=True), 1.0)
        pooled = mx.sum(h_out * valid_mask[:, :, None], axis=1) / denom  # (B, d_model)
        corr_in = mx.concatenate([pooled, s_vec.astype(mx.float32)], axis=-1)
        rho_corr = 0.02 + 0.96 * mx.sigmoid(self.corr_fc2(nn.gelu(self.corr_fc1(corr_in))))  # (B, 1)

        # Cumulative coherent aggregation along j = 1..k:
        # spread_k = sqrt((1 - rho) * sum_{j<=k} s_j^2 + rho * (sum_{j<=k} s_j)^2)
        # Guaranteed: p10 <= p50 <= p90 AND width_k strictly increasing in k!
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

    # 5-quantile split-normal CRPS approximation (tau in {0.10, 0.25, 0.50, 0.75, 0.90})
    p25 = p50 - _Z75_OVER_Z90 * (p50 - p10)
    p75 = p50 + _Z75_OVER_Z90 * (p90 - p50)
    pl25 = _pinball_mx(targets, p25, 0.25)
    pl75 = _pinball_mx(targets, p75, 0.75)
    # 2 * integral_0^1 pinball(tau) dtau approximated via trapezoid weights
    crps_approx = mx.sum((0.30 * pl10 + 0.40 * pl25 + 0.60 * pl50 + 0.40 * pl75 + 0.30 * pl90) * m) / denom

    # Smooth differentiable coverage regularization toward 0.80 (steepness normalized by interval width)
    width = mx.maximum(p90 - p10, 10.0)
    in_lo = mx.sigmoid(8.0 * (targets - p10) / width)
    in_hi = mx.sigmoid(8.0 * (p90 - targets) / width)
    soft_cov = mx.sum((in_lo * in_hi) * m) / denom
    calib_pen = calib_weight * mx.square(soft_cov - 0.80)

    # Mild boundary regularization on rho_corr to avoid numerical saturation
    rho_pen = 0.05 * mx.mean(mx.square(rho_corr - 0.35))

    return pinball_core + crps_weight * crps_approx + calib_pen + rho_pen


# ----------------------------------------------------------------------------- Training, Prediction, Checkpoints

@dataclass
class TrackGraphArtifacts:
    model: TrackGraphNet
    config: TrackGraphConfig
    vocab: CorridorVocab
    state_scaler: FeatureScaler
    hop_scaler: FeatureScaler
    cqr_by_k: dict[int, tuple[float, float]] = field(default_factory=dict)
    cqr_global: tuple[float, float] = (0.0, 0.0)
    history: list[dict] = field(default_factory=list)
    device: str = ""
    train_seconds: float = 0.0


def _iter_batches(ds: CorridorDataset, batch_size: int, shuffle: bool, rng: np.random.Generator):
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


def _predict_dataset_arrays(
    model: TrackGraphNet, ds: CorridorDataset, batch_size: int = 2048
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Run inference on a packed CorridorDataset -> numpy ``(p10, p50, p90, rho)``."""
    model.eval()
    n = ds.n_sequences
    if n == 0:
        z = np.zeros((0, ds.max_k), dtype=np.float32)
        return z, z, z, np.zeros((0, 1), dtype=np.float32)
    p10s, p50s, p90s, rhos = [], [], [], []
    rng = np.random.default_rng(0)
    for ts, hf, osid, hsid, rdid, sh, _y, _tm, vm in _iter_batches(ds, batch_size, shuffle=False, rng=rng):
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


def _eval_val_loss(model: TrackGraphNet, ds: CorridorDataset, batch_size: int = 2048) -> tuple[float, float]:
    model.eval()
    if ds.n_sequences == 0:
        return float("nan"), float("nan")
    tot_loss = 0.0
    tot_abs = 0.0
    tot_m = 0.0
    rng = np.random.default_rng(0)
    for ts, hf, osid, hsid, rdid, sh, y, tm, vm in _iter_batches(ds, batch_size, shuffle=False, rng=rng):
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


def _snapshot_weights(model: TrackGraphNet) -> list[tuple[str, mx.array]]:
    flat = tree_flatten(model.parameters())
    return [(k, mx.array(v)) for k, v in flat]


def train_track_graph_mlx(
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
    seed: int = 42,
) -> TrackGraphArtifacts:
    """Train ``TrackGraphNet`` natively on Apple MLX Metal GPU with chronological Val early stopping."""
    t0 = time.time()
    mx.random.seed(seed)
    rng = np.random.default_rng(seed)

    vocab = CorridorVocab.fit(train_df)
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
        conv_dilations=cfg.conv_dilations,
        n_attn_layers=cfg.n_attn_layers,
        n_heads=cfg.n_heads,
        dropout=cfg.dropout,
        causal_attn=cfg.causal_attn,
        dtype=cfg.dtype,
    )

    train_ds, sc_state, sc_hop = build_corridor_sequences(train_df, vocab, max_k=cfg.max_k, fit_scalers=True)
    if val_df is not None and not val_df.empty:
        val_ds, _, _ = build_corridor_sequences(val_df, vocab, max_k=cfg.max_k, state_scaler=sc_state, hop_scaler=sc_hop)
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
    best_weights = _snapshot_weights(model)
    stale = 0

    for ep in range(1, epochs + 1):
        ep_t0 = time.time()
        model.train()
        tr_loss_sum = 0.0
        tr_steps = 0
        for ts, hf, osid, hsid, rdid, sh, y, tm, vm in _iter_batches(train_ds, batch_size, shuffle=True, rng=rng):
            loss, grads = loss_and_grad(model, ts, hf, osid, hsid, rdid, sh, y, tm, vm)
            if grad_clip > 0:
                grads, _ = optim.clip_grad_norm(grads, max_norm=grad_clip)
            optimizer.update(model, grads)
            mx.eval(loss, model.parameters(), optimizer.state)
            tr_loss_sum += float(loss.item())
            tr_steps += 1

        tr_loss = tr_loss_sum / max(1, tr_steps)
        val_loss, val_mae = _eval_val_loss(model, val_ds, batch_size=max(batch_size, 1024)) if val_ds is not None and val_ds.n_sequences > 0 else (tr_loss, float("nan"))
        rec = {
            "epoch": ep,
            "train_loss": round(tr_loss, 4),
            "val_loss": round(val_loss, 4) if math.isfinite(val_loss) else None,
            "val_mae": round(val_mae, 2) if math.isfinite(val_mae) else None,
            "seconds": round(time.time() - ep_t0, 2),
        }
        history.append(rec)
        log.info("TrackGraphNet ep %d/%d: train_loss=%.3f val_loss=%.3f val_mae=%.2fs (%.2fs)",
                 ep, epochs, tr_loss, val_loss, val_mae if math.isfinite(val_mae) else -1.0, rec["seconds"])

        if math.isfinite(val_loss) and val_loss < best_val - 1e-4:
            best_val = val_loss
            best_weights = _snapshot_weights(model)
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
    if calibrate_cqr and val_ds is not None and val_ds.n_sequences > 0:
        vp10, vp50, vp90, _ = _predict_dataset_arrays(model, val_ds, batch_size=max(batch_size, 1024))
        v_p10 = vp10[val_ds.row_seq_idx, val_ds.row_hop_idx]
        v_p50 = vp50[val_ds.row_seq_idx, val_ds.row_hop_idx]
        v_p90 = vp90[val_ds.row_seq_idx, val_ds.row_hop_idx]
        cqr_by_k, cqr_global = fit_cqr(val_df["delta_sec"].values, v_p10, v_p50, v_p90, val_ds.row_orig_k)

    return TrackGraphArtifacts(
        model=model,
        config=cfg,
        vocab=vocab,
        state_scaler=sc_state,
        hop_scaler=sc_hop,
        cqr_by_k=cqr_by_k,
        cqr_global=cqr_global,
        history=history,
        device=str(mx.default_device()),
        train_seconds=round(time.time() - t0, 2),
    )


def predict_track_graph_mlx(
    artifacts: TrackGraphArtifacts,
    df: pd.DataFrame,
    *,
    batch_size: int = 2048,
    apply_cqr: bool = True,
) -> pd.DataFrame:
    """Predict ``p10, p50, p90`` (and corridor ``rho_corr``) aligned 1:1 with ``df.index``."""
    if df is None or df.empty:
        return pd.DataFrame(columns=["p10", "p50", "p90", "rho_corr"])
    ds, _, _ = build_corridor_sequences(
        df, artifacts.vocab, max_k=artifacts.config.max_k,
        state_scaler=artifacts.state_scaler, hop_scaler=artifacts.hop_scaler, fit_scalers=False,
    )
    p10_g, p50_g, p90_g, rho_g = _predict_dataset_arrays(artifacts.model, ds, batch_size=batch_size)
    p10 = p10_g[ds.row_seq_idx, ds.row_hop_idx].astype(np.float64)
    p50 = p50_g[ds.row_seq_idx, ds.row_hop_idx].astype(np.float64)
    p90 = p90_g[ds.row_seq_idx, ds.row_hop_idx].astype(np.float64)
    rho = rho_g[ds.row_seq_idx, 0].astype(np.float64)

    # Linear extrapolation if any test row has k > max_k
    over = ds.row_orig_k > artifacts.config.max_k
    if over.any():
        scale = ds.row_orig_k[over].astype(np.float64) / float(artifacts.config.max_k)
        p50[over] = p50[over] * scale
        p10[over] = p50[over] - (p50[over] / scale - p10[over]) * np.sqrt(scale)
        p90[over] = p50[over] + (p90[over] - p50[over] / scale) * np.sqrt(scale)

    if apply_cqr and (artifacts.cqr_by_k or artifacts.cqr_global != (0.0, 0.0)):
        p10, p50, p90 = _apply_cqr_and_monotone(p10, p50, p90, ds.row_orig_k, artifacts.cqr_by_k, artifacts.cqr_global)
    else:
        p10 = np.minimum(p10, p50)
        p90 = np.maximum(p90, p50)

    return pd.DataFrame({"p10": p10, "p50": p50, "p90": p90, "rho_corr": rho}, index=df.index)


def save_checkpoint(artifacts: TrackGraphArtifacts, path: str | Path) -> Path:
    """Save ``TrackGraphNet`` weights (``.safetensors``) and metadata (``.json``)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    weights_path = p if p.suffix == ".safetensors" else p.with_suffix(".safetensors")
    meta_path = weights_path.with_suffix(".meta.json")

    flat = dict(tree_flatten(artifacts.model.parameters()))
    mx.save_safetensors(str(weights_path), flat)
    meta = {
        "config": asdict(artifacts.config),
        "vocab": artifacts.vocab.to_dict(),
        "state_scaler": artifacts.state_scaler.to_dict(),
        "hop_scaler": artifacts.hop_scaler.to_dict(),
        "cqr_by_k": {str(k): [float(v[0]), float(v[1])] for k, v in artifacts.cqr_by_k.items()},
        "cqr_global": [float(artifacts.cqr_global[0]), float(artifacts.cqr_global[1])],
        "history": artifacts.history,
        "device": artifacts.device,
        "train_seconds": artifacts.train_seconds,
    }
    meta_path.write_text(json.dumps(meta, indent=1))
    return weights_path


def load_checkpoint(path: str | Path) -> TrackGraphArtifacts:
    """Restore ``TrackGraphNet`` weights and metadata from a ``.safetensors`` checkpoint."""
    p = Path(path)
    weights_path = p if p.suffix == ".safetensors" else p.with_suffix(".safetensors")
    meta_path = weights_path.with_suffix(".meta.json")
    meta = json.loads(meta_path.read_text())

    cfg_d = dict(meta["config"])
    cfg_d["conv_dilations"] = tuple(cfg_d["conv_dilations"])
    cfg = TrackGraphConfig(**cfg_d)
    model = TrackGraphNet(cfg)
    if cfg.dtype == "bfloat16":
        model.set_dtype(mx.bfloat16)
    loaded = mx.load(str(weights_path))
    model.load_weights(list(loaded.items()))
    model.eval()
    mx.eval(model.parameters())

    return TrackGraphArtifacts(
        model=model,
        config=cfg,
        vocab=CorridorVocab.from_dict(meta["vocab"]),
        state_scaler=FeatureScaler.from_dict(meta["state_scaler"]),
        hop_scaler=FeatureScaler.from_dict(meta["hop_scaler"]),
        cqr_by_k={int(k): (float(v[0]), float(v[1])) for k, v in (meta.get("cqr_by_k") or {}).items()},
        cqr_global=tuple(float(x) for x in meta.get("cqr_global", [0.0, 0.0])),
        history=meta.get("history") or [],
        device=str(mx.default_device()),
        train_seconds=float(meta.get("train_seconds", 0.0)),
    )


def benchmark_gpu_throughput(
    *,
    batch_size: int = 1024,
    n_warmup: int = 3,
    n_iters: int = 15,
    config: TrackGraphConfig | None = None,
) -> dict:
    """Benchmark forward and forward+backward throughput of ``TrackGraphNet`` on Apple MLX Metal GPU."""
    cfg = config or TrackGraphConfig()
    model = TrackGraphNet(cfg)
    if cfg.dtype == "bfloat16":
        model.set_dtype(mx.bfloat16)
    mx.eval(model.parameters())

    rng = np.random.default_rng(7)
    ts = mx.array(rng.standard_normal((batch_size, cfg.state_dim)).astype(np.float32))
    hf = mx.array(rng.standard_normal((batch_size, cfg.max_k, cfg.hop_dim)).astype(np.float32))
    osid = mx.array(rng.integers(0, cfg.n_stops, size=(batch_size,), dtype=np.int32))
    hsid = mx.array(rng.integers(0, cfg.n_stops, size=(batch_size, cfg.max_k), dtype=np.int32))
    rdid = mx.array(rng.integers(0, cfg.n_routes, size=(batch_size,), dtype=np.int32))
    sh = mx.array(rng.uniform(60.0, 180.0, size=(batch_size, cfg.max_k)).astype(np.float32))
    y = mx.array(rng.normal(0.0, 40.0, size=(batch_size, cfg.max_k)).astype(np.float32))
    tm = mx.ones((batch_size, cfg.max_k), dtype=mx.float32)
    vm = mx.ones((batch_size, cfg.max_k), dtype=mx.float32)

    # Forward benchmark
    model.eval()
    for _ in range(n_warmup):
        out = model(ts, hf, osid, hsid, rdid, sh, vm)
        mx.eval(*out)
    t0 = time.perf_counter()
    for _ in range(n_iters):
        out = model(ts, hf, osid, hsid, rdid, sh, vm)
        mx.eval(*out)
    fwd_sec = (time.perf_counter() - t0) / n_iters

    # Forward + backward + AdamW benchmark
    model.train()
    opt = optim.AdamW(learning_rate=1e-3)

    def _loss(m):
        q10, q50, q90, rho = m(ts, hf, osid, hsid, rdid, sh, vm)
        return coherent_pinball_crps_loss(q10, q50, q90, rho, y, tm)

    vg = nn.value_and_grad(model, _loss)
    for _ in range(n_warmup):
        l, g = vg(model)
        opt.update(model, g)
        mx.eval(l, model.parameters(), opt.state)
    t1 = time.perf_counter()
    for _ in range(n_iters):
        l, g = vg(model)
        opt.update(model, g)
        mx.eval(l, model.parameters(), opt.state)
    train_sec = (time.perf_counter() - t1) / n_iters

    return {
        "device": str(mx.default_device()),
        "dtype": cfg.dtype,
        "batch_size": int(batch_size),
        "max_k": int(cfg.max_k),
        "n_params": int(sum(v.size for _, v in tree_flatten(model.parameters()))),
        "forward_ms_per_batch": round(fwd_sec * 1000.0, 2),
        "forward_corridors_per_sec": round(batch_size / fwd_sec, 1),
        "forward_horizon_preds_per_sec": round(batch_size * cfg.max_k / fwd_sec, 1),
        "train_step_ms_per_batch": round(train_sec * 1000.0, 2),
        "train_corridors_per_sec": round(batch_size / train_sec, 1),
    }
