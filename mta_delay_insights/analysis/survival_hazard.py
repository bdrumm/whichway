"""Production Covariate-Conditioned Discrete-Time Survival Hazard Models.

Promotes the left-truncated, right-censored discrete-time logistic survival hazard from R&D
into production for:
  1. **Alert clearance** (5-min bins up to 360 min) in ``pipeline/delay_model.py`` &
     ``mta_delay_insights/realtime/delay_service.py``;
  2. **Station holds** (``STOPPED_AT``, 1-min bins up to 60 min) & **tunnel stalls**
     (``IN_TRANSIT_TO`` excess, 1-min bins up to 60 min) in
     ``mta_delay_insights/realtime/client_model.py``.

Design properties:
  - Maximizes the exact left-truncated, right-censored discrete-time hazard log-likelihood
    via person-period expansion with L2 regularization + baseline-bin smoothness penalty.
  - Serializes to a compact JSON dictionary (< 15 KB, typically 2-4 KB) with ZERO external
    runtime dependencies (:func:`score_logistic_hazard` uses only Python's ``math`` stdlib!).
  - Evaluates strictly out-of-sample against Marginal Kaplan-Meier via IPCW Brier Score,
    IPCW Expected Calibration Error (ECE), and Harrell's C-index.
"""
from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from ..models.features import ROUTE_CODE, ROUTES
from ..models.physics import MAX_VALID_DWELL_SEC, MIN_VALID_TS, load_station_topology, parent_stop_id
from ..sources.gtfs_static import NY_TZ, StaticGTFS
from .holds import terminals as gtfs_terminals

log = logging.getLogger("mta_delay_insights.analysis.survival_hazard")

HAZARD_PAYLOAD_TYPE = "discrete_logistic_hazard"
HAZARD_PAYLOAD_VERSION = 1

CAUSE_CATEGORIES = [
    "unknown", "rolling_stock", "track", "police", "signal",
    "medical", "planned_work", "person_on_track", "switch", "power",
    "fire_smoke", "water_weather", "weather", "crew",
]
CAUSE_CODE = {c: i for i, c in enumerate(CAUSE_CATEGORIES)}

# One-hot cause indicators for linear/logistic alert hazard (unknown/other = reference baseline)
ALERT_CAUSE_DUMMIES: tuple[str, ...] = (
    "rolling_stock", "track", "police", "signal", "medical",
    "planned_work", "person_on_track", "switch", "power",
    "fire_smoke", "water_weather", "crew",
)

ALERT_LOGISTIC_COVARIATES: list[str] = [f"cause_{c}" for c in ALERT_CAUSE_DUMMIES] + [
    "n_routes", "is_delay_type", "is_reroute_type", "is_suspend_type",
    "hour_sin", "hour_cos", "peak", "weekend", "concurrent_alerts",
    "precip_3h_mm", "snow_cm", "temp_c",
]

IRT_ROUTES = frozenset({"1", "2", "3", "4", "5", "6", "6X", "7", "7X", "GS"})

HOLD_LOGISTIC_COVARIATES: list[str] = [
    "dir_south", "is_irt", "stop_outdoor", "stop_cbtc", "stop_activity",
    "hour_sin", "hour_cos", "peak", "weekend",
    "alert_active", "precip_3h_mm", "snow_cm", "temp_c",
]

STALL_LOGISTIC_COVARIATES: list[str] = [
    "dir_south", "is_irt", "stop_outdoor", "stop_cbtc", "n_river_cross",
    "sched_run_sec", "hour_sin", "hour_cos", "peak", "weekend",
    "alert_active", "precip_3h_mm", "snow_cm",
]

# Legacy / GBDT covariate lists preserved for full compatibility
HOLD_COVARIATES = [
    "route_code", "dir_code", "stop_outdoor", "stop_cbtc", "stop_activity",
    "hour_sin", "hour_cos", "peak", "weekend",
    "alert_active", "precip_3h_mm", "snow_cm", "temp_c",
]

STALL_COVARIATES = [
    "route_code", "dir_code", "stop_outdoor", "stop_cbtc", "n_river_cross",
    "sched_run_sec", "hour_sin", "hour_cos", "peak", "weekend",
    "alert_active", "precip_3h_mm", "snow_cm",
]

ALERT_COVARIATES = [
    "cause_code", "n_routes", "is_delay_type", "is_reroute_type", "is_suspend_type",
    "hour_sin", "hour_cos", "peak", "weekend", "concurrent_alerts",
    "precip_3h_mm", "snow_cm", "temp_c",
]


def _expit_np(x: np.ndarray) -> np.ndarray:
    xc = np.clip(np.asarray(x, dtype=np.float64), -40.0, 40.0)
    return 1.0 / (1.0 + np.exp(-xc))


# ----------------------------------------------------------------------------- Exact Person-Period Expansion

def expand_person_period(
    duration_sec: np.ndarray,
    event: np.ndarray,
    X: np.ndarray,
    *,
    bin_sec: float,
    n_bins: int,
    entry_sec: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Expand survival records ``(entry_i, duration_i, event_i, x_i)`` into exact person-period rows."""
    dur = np.asarray(duration_sec, dtype=np.float64)
    ev = np.asarray(event, dtype=np.int32)
    X_arr = np.asarray(X, dtype=np.float32)
    n = len(dur)
    if n == 0:
        return (
            np.zeros((0, X_arr.shape[1]), dtype=np.float32),
            np.zeros((0,), dtype=np.int32),
            np.zeros((0,), dtype=np.float32),
            np.zeros((0,), dtype=np.int32),
        )
    ent = np.zeros(n, dtype=np.float64) if entry_sec is None else np.asarray(entry_sec, dtype=np.float64)
    entry_bin = np.clip(np.floor(np.maximum(ent, 0.0) / bin_sec).astype(np.int32), 0, n_bins - 1)
    over = dur >= n_bins * bin_sec
    exit_bin = np.clip(np.floor(np.maximum(dur, 1e-6) / bin_sec).astype(np.int32), 0, n_bins - 1)
    exit_bin = np.maximum(exit_bin, entry_bin)
    eff_event = np.where(over, 0, ev).astype(np.int32)

    lengths = (exit_bin - entry_bin + 1).astype(np.int64)
    tot = int(lengths.sum())
    subj_idx = np.repeat(np.arange(n, dtype=np.int32), lengths)
    starts = np.cumsum(lengths) - lengths
    offsets = np.arange(tot, dtype=np.int64) - np.repeat(starts, lengths)
    bin_idx = (np.repeat(entry_bin, lengths) + offsets).astype(np.int32)

    is_last = np.zeros(tot, dtype=bool)
    is_last[starts + lengths - 1] = True
    y_pp = (is_last & (np.repeat(eff_event, lengths) == 1)).astype(np.float32)
    X_pp = X_arr[subj_idx]
    return X_pp, bin_idx, y_pp, subj_idx


def discrete_hazard_loglik(
    hazards_matrix: np.ndarray,
    duration_sec: np.ndarray,
    event: np.ndarray,
    *,
    bin_sec: float,
    entry_sec: np.ndarray | None = None,
) -> float:
    """Compute exact left-truncated, right-censored discrete-time log-likelihood."""
    H = np.clip(np.asarray(hazards_matrix, dtype=np.float64), 1e-7, 1.0 - 1e-7)
    n, B = H.shape
    if n == 0:
        return 0.0
    dur = np.asarray(duration_sec, dtype=np.float64)
    ev = np.asarray(event, dtype=np.int32)
    ent = np.zeros(n, dtype=np.float64) if entry_sec is None else np.asarray(entry_sec, dtype=np.float64)
    e_bin = np.clip(np.floor(np.maximum(ent, 0.0) / bin_sec).astype(np.int32), 0, B - 1)
    over = dur >= B * bin_sec
    b_bin = np.maximum(np.clip(np.floor(np.maximum(dur, 1e-6) / bin_sec).astype(np.int32), 0, B - 1), e_bin)
    eff_ev = np.where(over, 0, ev)

    log1m = np.log(1.0 - H)
    logh = np.log(H)
    cs = np.concatenate([np.zeros((n, 1), dtype=np.float64), np.cumsum(log1m, axis=1)], axis=1)
    rows = np.arange(n)
    ll_surv_before = cs[rows, b_bin] - cs[rows, e_bin]
    ll_exit = np.where(eff_ev == 1, logh[rows, b_bin], log1m[rows, b_bin])
    return float(np.sum(ll_surv_before + ll_exit))


# ----------------------------------------------------------------------------- Marginal Kaplan-Meier Baseline

@dataclass
class MarginalKaplanMeier:
    """Left-truncated, right-censored discrete Kaplan-Meier baseline."""
    bin_sec: float
    n_bins: int
    hazards: np.ndarray = field(default_factory=lambda: np.array([], dtype=np.float64))

    def fit(self, duration_sec: np.ndarray, event: np.ndarray, entry_sec: np.ndarray | None = None) -> "MarginalKaplanMeier":
        dur = np.asarray(duration_sec, dtype=np.float64)
        ev = np.asarray(event, dtype=np.int32)
        n = len(dur)
        if n == 0:
            self.hazards = np.full(self.n_bins, 1.0 / max(1, self.n_bins), dtype=np.float64)
            return self
        ent = np.zeros(n, dtype=np.float64) if entry_sec is None else np.asarray(entry_sec, dtype=np.float64)
        e_bin = np.clip(np.floor(np.maximum(ent, 0.0) / self.bin_sec).astype(np.int32), 0, self.n_bins - 1)
        over = dur >= self.n_bins * self.bin_sec
        b_bin = np.maximum(np.clip(np.floor(np.maximum(dur, 1e-6) / self.bin_sec).astype(np.int32), 0, self.n_bins - 1), e_bin)
        eff_ev = np.where(over, 0, ev)

        diff = np.zeros(self.n_bins + 1, dtype=np.float64)
        np.add.at(diff, e_bin, 1.0)
        np.add.at(diff, b_bin + 1, -1.0)
        at_risk = np.cumsum(diff[:-1])
        events = np.bincount(b_bin[eff_ev == 1], minlength=self.n_bins).astype(np.float64)
        prior_h = float(events.sum() / max(1.0, at_risk.sum()))
        self.hazards = np.clip((events + 0.5 * prior_h) / np.maximum(at_risk + 0.5, 1.0), 1e-5, 1.0 - 1e-5)
        return self

    def predict_hazards(self, n_rows: int) -> np.ndarray:
        return np.broadcast_to(self.hazards[None, :], (int(n_rows), self.n_bins)).copy()


# ----------------------------------------------------------------------------- Discrete-Time Survival Hazard Model

@dataclass
class DiscreteSurvivalHazardModel:
    """Covariate-conditioned discrete-time survival hazard model.

    Defaults to ``backend="logistic"`` (compact JSON-serializable weights < 15 KB, zero external
    runtime dependencies, exact L2-regularized left-truncated right-censored MLE with adjacent-bin
    smoothness penalty). Also supports ``backend="lightgbm"`` for offline tree exploration.
    """
    bin_sec: float = 60.0
    n_bins: int = 60
    backend: str = "logistic"
    covariates: list[str] = field(default_factory=list)
    l2_reg: float = 1.0
    smooth_reg: float = 0.5
    max_iter: int = 250
    learning_rate: float = 0.05
    num_leaves: int = 31
    seed: int = 42

    # Fitted state
    _model: object | None = None
    _coef_alpha: np.ndarray | None = None
    _coef_beta: np.ndarray | None = None
    _x_mean: np.ndarray | None = None
    _x_std: np.ndarray | None = None
    _prior_hazards: np.ndarray | None = None
    n_train: int = 0
    n_events: int = 0

    @property
    def ready(self) -> bool:
        return (self._coef_alpha is not None and self._coef_beta is not None) or (self._model is not None)

    def _extract_X(self, df: pd.DataFrame, fit_norm: bool = False) -> np.ndarray:
        n = len(df)
        mat = np.zeros((n, len(self.covariates)), dtype=np.float32)
        for j, c in enumerate(self.covariates):
            if c in df.columns:
                mat[:, j] = pd.to_numeric(df[c], errors="coerce").values.astype(np.float32)
            else:
                mat[:, j] = np.nan
        if fit_norm or self._x_mean is None:
            with np.errstate(all="ignore"):
                mu = np.nanmean(mat, axis=0)
                sd = np.nanstd(mat, axis=0)
            self._x_mean = np.where(np.isfinite(mu), mu, 0.0).astype(np.float32)
            self._x_std = np.where(np.isfinite(sd) & (sd > 1e-5), sd, 1.0).astype(np.float32)
        out = (mat - self._x_mean) / self._x_std
        out = np.where(np.isfinite(out), out, 0.0)
        return np.clip(out, -10.0, 10.0).astype(np.float32)

    def _augment_pp_features(self, X_pp: np.ndarray, bin_idx: np.ndarray) -> np.ndarray:
        b = bin_idx.astype(np.float32)
        b_norm = b / float(max(1, self.n_bins))
        log_b = np.log1p(b)
        prior_h = self._prior_hazards[bin_idx].astype(np.float32)
        prior_logit = np.log(np.clip(prior_h, 1e-5, 1.0 - 1e-5) / np.clip(1.0 - prior_h, 1e-5, 1.0 - 1e-5))
        return np.column_stack([b, b_norm, log_b, prior_logit, X_pp]).astype(np.float32)

    def fit(
        self,
        train_df: pd.DataFrame,
        val_df: pd.DataFrame | None = None,
        *,
        duration_col: str = "duration_sec",
        event_col: str = "event",
        entry_col: str | None = "entry_sec",
    ) -> "DiscreteSurvivalHazardModel":
        if not self.covariates:
            skip = {duration_col, event_col, "start_ts", "end_ts", "trip_key", "stop_id", "alert_id", "route_id", entry_col}
            self.covariates = [c for c in train_df.columns if c not in skip and pd.api.types.is_numeric_dtype(train_df[c])]

        dur_tr = train_df[duration_col].values.astype(np.float64)
        ev_tr = train_df[event_col].values.astype(np.int32)
        ent_tr = train_df[entry_col].values.astype(np.float64) if (entry_col and entry_col in train_df.columns) else None

        self.n_train = int(len(train_df))
        self.n_events = int(ev_tr.sum())

        km = MarginalKaplanMeier(self.bin_sec, self.n_bins).fit(dur_tr, ev_tr, ent_tr)
        self._prior_hazards = km.hazards.copy()

        X_tr_raw = self._extract_X(train_df, fit_norm=True)
        X_pp, b_pp, y_pp, _ = expand_person_period(
            dur_tr, ev_tr, X_tr_raw, bin_sec=self.bin_sec, n_bins=self.n_bins, entry_sec=ent_tr
        )
        if len(y_pp) == 0 or y_pp.sum() < 2 or y_pp.sum() == len(y_pp):
            self._model = None
            init_alpha = np.log(np.clip(self._prior_hazards, 1e-4, 1.0 - 1e-4) / np.clip(1.0 - self._prior_hazards, 1e-4, 1.0 - 1e-4))
            self._coef_alpha = init_alpha.astype(np.float64)
            self._coef_beta = np.zeros(len(self.covariates), dtype=np.float64)
            return self

        if self.backend == "lightgbm":
            try:
                import inspect
                import lightgbm as lgb
                Z_tr = self._augment_pp_features(X_pp, b_pp)
                n_jobs = int(os.environ.get("OMP_NUM_THREADS") or max(1, os.cpu_count() or 1))
                mdl = lgb.LGBMClassifier(
                    objective="binary",
                    n_estimators=self.max_iter,
                    learning_rate=self.learning_rate,
                    num_leaves=self.num_leaves,
                    min_child_samples=max(20, min(80, len(y_pp) // 200)),
                    reg_lambda=self.l2_reg,
                    subsample=0.85,
                    colsample_bytree=0.85,
                    n_jobs=n_jobs,
                    random_state=self.seed,
                    verbose=-1,
                )
                if val_df is not None and len(val_df) >= 20:
                    X_va_raw = self._extract_X(val_df, fit_norm=False)
                    ent_va = val_df[entry_col].values.astype(np.float64) if (entry_col and entry_col in val_df.columns) else None
                    Xv_pp, bv_pp, yv_pp, _ = expand_person_period(
                        val_df[duration_col].values, val_df[event_col].values, X_va_raw,
                        bin_sec=self.bin_sec, n_bins=self.n_bins, entry_sec=ent_va,
                    )
                    if len(yv_pp) >= 20 and 0 < yv_pp.sum() < len(yv_pp):
                        Z_va = self._augment_pp_features(Xv_pp, bv_pp)
                        cbs = [lgb.early_stopping(25, verbose=False)]
                        sig = inspect.signature(mdl.fit).parameters
                        if "eval_X" in sig and "eval_y" in sig:
                            mdl.fit(Z_tr, y_pp, eval_X=Z_va, eval_y=yv_pp, callbacks=cbs)
                        else:
                            mdl.fit(Z_tr, y_pp, eval_set=[(Z_va, yv_pp)], callbacks=cbs)
                    else:
                        mdl.fit(Z_tr, y_pp)
                else:
                    mdl.fit(Z_tr, y_pp)
                self._model = mdl
                return self
            except ImportError:
                self.backend = "logistic"

        from scipy.optimize import minimize

        B = self.n_bins
        D = X_pp.shape[1]
        init_alpha = np.log(np.clip(self._prior_hazards, 1e-4, 1.0 - 1e-4) / np.clip(1.0 - self._prior_hazards, 1e-4, 1.0 - 1e-4))
        w0 = np.concatenate([init_alpha, np.zeros(D, dtype=np.float64)])
        X_pp64 = X_pp.astype(np.float64)
        y_pp64 = y_pp.astype(np.float64)
        n_pp = float(len(y_pp64))
        reg = float(self.l2_reg) / max(1.0, n_pp)
        s_reg = float(self.smooth_reg) * reg

        def _obj_grad(w: np.ndarray) -> tuple[float, np.ndarray]:
            alpha = w[:B]
            beta = w[B:]
            eta = alpha[b_pp] + (X_pp64 @ beta if D > 0 else 0.0)
            p = _expit_np(eta)
            nll = np.mean(np.logaddexp(0.0, eta) - y_pp64 * eta)
            diff_a = np.diff(alpha) if B > 1 else np.zeros(0, dtype=np.float64)
            loss = float(nll + 0.5 * reg * np.sum(beta * beta) + 0.5 * s_reg * np.sum(diff_a * diff_a))

            resid = (p - y_pp64) / n_pp
            g_alpha = np.bincount(b_pp, weights=resid, minlength=B)
            if B > 1:
                g_alpha[:-1] -= s_reg * diff_a
                g_alpha[1:] += s_reg * diff_a
            g_beta = (X_pp64.T @ resid + reg * beta) if D > 0 else np.zeros(0, dtype=np.float64)
            return loss, np.concatenate([g_alpha, g_beta])

        res = minimize(_obj_grad, w0, jac=True, method="L-BFGS-B", options={"maxiter": self.max_iter})
        self._coef_alpha = res.x[:B].copy()
        self._coef_beta = res.x[B:].copy()
        return self

    def predict_hazards(self, df: pd.DataFrame) -> np.ndarray:
        """Return predicted discrete hazard matrix ``H`` of shape ``(N, n_bins)``."""
        n = len(df)
        B = self.n_bins
        if n == 0:
            return np.zeros((0, B), dtype=np.float64)
        if self._model is None and self._coef_alpha is None:
            h = self._prior_hazards if self._prior_hazards is not None else np.full(B, 1.0 / B)
            return np.broadcast_to(h[None, :], (n, B)).copy()

        X = self._extract_X(df, fit_norm=False)
        if self._model is not None:
            out = np.empty((n, B), dtype=np.float64)
            chunk = max(1, 200_000 // max(1, B))
            bins_template = np.tile(np.arange(B, dtype=np.int32), chunk)
            for s in range(0, n, chunk):
                e = min(n, s + chunk)
                m = e - s
                X_rep = np.repeat(X[s:e], B, axis=0)
                b_rep = bins_template[: m * B]
                Z = self._augment_pp_features(X_rep, b_rep)
                probs = self._model.predict_proba(Z)[:, 1]
                out[s:e] = np.clip(probs.reshape(m, B), 1e-6, 1.0 - 1e-6)
            return out

        lin = (X.astype(np.float64) @ self._coef_beta) if len(self._coef_beta) else np.zeros(n, dtype=np.float64)
        eta = self._coef_alpha[None, :] + lin[:, None]
        return np.clip(_expit_np(eta), 1e-6, 1.0 - 1e-6)

    def to_dict(self) -> dict:
        """Serialize compact logistic hazard weights to a JSON-safe dictionary (< 15 KB)."""
        if self._coef_alpha is None or self._coef_beta is None:
            raise ValueError("to_dict() requires a fitted logistic DiscreteSurvivalHazardModel")
        return {
            "version": HAZARD_PAYLOAD_VERSION,
            "type": HAZARD_PAYLOAD_TYPE,
            "bin_sec": float(self.bin_sec),
            "n_bins": int(self.n_bins),
            "covariates": list(self.covariates),
            "alpha": [round(float(x), 6) for x in self._coef_alpha],
            "beta": [round(float(x), 6) for x in self._coef_beta],
            "x_mean": [round(float(x), 6) for x in (self._x_mean if self._x_mean is not None else np.zeros(len(self.covariates)))],
            "x_std": [round(float(x), 6) for x in (self._x_std if self._x_std is not None else np.ones(len(self.covariates)))],
            "n_train": int(self.n_train),
            "n_events": int(self.n_events),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DiscreteSurvivalHazardModel":
        """Restore a logistic :class:`DiscreteSurvivalHazardModel` from its compact JSON dict."""
        if not is_valid_hazard_payload(d):
            raise ValueError("invalid discrete_logistic_hazard payload")
        mdl = cls(
            bin_sec=float(d["bin_sec"]),
            n_bins=int(d["n_bins"]),
            backend="logistic",
            covariates=list(d["covariates"]),
        )
        mdl._coef_alpha = np.asarray(d["alpha"], dtype=np.float64)
        mdl._coef_beta = np.asarray(d["beta"], dtype=np.float64)
        mdl._x_mean = np.asarray(d["x_mean"], dtype=np.float32)
        mdl._x_std = np.asarray(d["x_std"], dtype=np.float32)
        mdl._prior_hazards = np.clip(_expit_np(mdl._coef_alpha), 1e-6, 1.0 - 1e-6)
        mdl.n_train = int(d.get("n_train", 0))
        mdl.n_events = int(d.get("n_events", 0))
        return mdl


def is_valid_hazard_payload(payload: object) -> bool:
    """Return True iff ``payload`` is a well-formed serialized ``discrete_logistic_hazard`` dict."""
    if not isinstance(payload, dict):
        return False
    if payload.get("type") != HAZARD_PAYLOAD_TYPE:
        return False
    alpha = payload.get("alpha")
    beta = payload.get("beta")
    covs = payload.get("covariates")
    x_mean = payload.get("x_mean")
    x_std = payload.get("x_std")
    bin_sec = payload.get("bin_sec")
    n_bins = payload.get("n_bins")
    if not (isinstance(alpha, list) and len(alpha) >= 1 and isinstance(beta, list) and isinstance(covs, list)):
        return False
    if not (isinstance(x_mean, list) and isinstance(x_std, list)):
        return False
    if not (len(beta) == len(covs) == len(x_mean) == len(x_std)):
        return False
    if not isinstance(bin_sec, (int, float)) or float(bin_sec) <= 0.0:
        return False
    if not isinstance(n_bins, int) or n_bins != len(alpha):
        return False
    return True


# ----------------------------------------------------------------------------- Zero-Dependency Runtime Scorer

def score_logistic_hazard(
    payload: dict,
    covariates: dict[str, float | int | None] | None = None,
    *,
    elapsed_sec: float = 0.0,
    horizons_sec: tuple[float, ...] = (900.0, 1800.0, 3600.0),
    max_expected_sec: float | None = None,
    max_p90_sec: float | None = None,
) -> dict:
    """Score a single live incident/hold directly from compact JSON weights with ZERO external deps.

    Uses piecewise-constant continuous-time hazard integration inside each discrete bin so:
      - At integer bin boundaries ``elapsed_sec = b * bin_sec`` and ``h_sec = m * bin_sec``,
        probabilities match exact discrete products ``prod_{j=b}^{b+m-1} (1 - h_j)`` identically.
      - Between bin boundaries, probabilities and quantiles vary smoothly and monotonically.
    """
    if not is_valid_hazard_payload(payload):
        raise ValueError("invalid discrete_logistic_hazard payload")
    bin_sec = float(payload["bin_sec"])
    alpha = payload["alpha"]
    beta = payload["beta"]
    cov_names = payload["covariates"]
    x_mean = payload["x_mean"]
    x_std = payload["x_std"]
    B = len(alpha)

    lin = 0.0
    if covariates:
        for name, b_w, mu, sd in zip(cov_names, beta, x_mean, x_std):
            raw = covariates.get(name)
            if raw is None:
                continue
            try:
                v = float(raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(v):
                continue
            s = float(sd) if float(sd) > 1e-5 else 1.0
            z = (v - float(mu)) / s
            if z > 10.0:
                z = 10.0
            elif z < -10.0:
                z = -10.0
            lin += float(b_w) * z

    hazards = [0.0] * B
    rates = [0.0] * B  # per-bin cumulative hazard -log(1 - h_b)
    for b in range(B):
        eta = float(alpha[b]) + lin
        if eta > 30.0:
            eta = 30.0
        elif eta < -30.0:
            eta = -30.0
        h = 1.0 / (1.0 + math.exp(-eta))
        if h < 1e-6:
            h = 1e-6
        elif h > 1.0 - 1e-6:
            h = 1.0 - 1e-6
        hazards[b] = h
        rates[b] = -math.log(1.0 - h)

    el = max(0.0, float(elapsed_sec))
    el_bins = el / bin_sec
    tail_rate = rates[B - 1]
    tail_h = hazards[B - 1]

    def _cum_hazard_from_zero(u_bins: float) -> float:
        if u_bins <= 0.0:
            return 0.0
        if u_bins >= B:
            return sum(rates) + (u_bins - B) * tail_rate
        full = int(math.floor(u_bins))
        frac = u_bins - full
        tot = 0.0
        for j in range(full):
            tot += rates[j]
        if frac > 0.0 and full < B:
            tot += frac * rates[full]
        return tot

    h0 = _cum_hazard_from_zero(el_bins)

    def _cond_surv_at(delta_sec: float) -> float:
        if delta_sec <= 0.0:
            return 1.0
        dh = _cum_hazard_from_zero(el_bins + delta_sec / bin_sec) - h0
        return math.exp(-max(0.0, dh))

    out: dict[str, float] = {}
    for h_sec in horizons_sec:
        p_surv = _cond_surv_at(float(h_sec))
        out[f"p_clear_{int(h_sec)}s"] = max(0.0, min(1.0, 1.0 - p_surv))

    # Exact integral of conditional survival S_cond(t) dt over piecewise-exponential bins (with optional winsor cap)
    cap_bins = (float(max_expected_sec) / bin_sec) if (max_expected_sec is not None and max_expected_sec > 0) else None
    rem_area_bins = 0.0
    cur_u = el_bins
    cur_s = 1.0
    elapsed_int_bins = 0.0

    # Integrate across remaining finite bins
    start_b = min(B, int(math.floor(cur_u)))
    for b in range(start_b, B):
        seg_end = float(b + 1)
        seg_len = seg_end - cur_u
        if seg_len <= 0.0:
            continue
        if cap_bins is not None and elapsed_int_bins + seg_len >= cap_bins:
            seg_len = max(0.0, cap_bins - elapsed_int_bins)
            r = rates[b]
            if r > 1e-9:
                rem_area_bins += cur_s * (1.0 - math.exp(-r * seg_len)) / r
            else:
                rem_area_bins += cur_s * seg_len
            cur_s *= math.exp(-r * seg_len)
            elapsed_int_bins = cap_bins
            break
        r = rates[b]
        if r > 1e-9:
            rem_area_bins += cur_s * (1.0 - math.exp(-r * seg_len)) / r
        else:
            rem_area_bins += cur_s * seg_len
        cur_s *= math.exp(-r * seg_len)
        elapsed_int_bins += seg_len
        cur_u = seg_end

    # Geometric / exponential tail beyond last finite bin
    eff_tail_rate = max(tail_rate, -math.log(1.0 - max(tail_h, 0.02)))
    if cap_bins is not None:
        left = max(0.0, cap_bins - elapsed_int_bins)
        if left > 0.0:
            rem_area_bins += cur_s * (1.0 - math.exp(-eff_tail_rate * left)) / eff_tail_rate
    else:
        rem_area_bins += cur_s / eff_tail_rate

    exp_sec = max(0.0, rem_area_bins * bin_sec)
    if max_expected_sec is not None:
        exp_sec = min(exp_sec, float(max_expected_sec))
    out["expected_remaining_sec"] = exp_sec

    # Exact conditional quantile inversion for p50 (S = 0.50) and p90 (S = 0.10)
    def _cond_quantile(q_surv: float, cap_sec: float | None = None) -> float:
        target_dh = -math.log(max(q_surv, 1e-9))
        acc_dh = 0.0
        u = el_bins
        delta_bins = 0.0
        b_start = min(B, int(math.floor(u)))
        for b in range(b_start, B):
            seg_len = float(b + 1) - u
            if seg_len <= 0.0:
                continue
            r = rates[b]
            seg_dh = r * seg_len
            if acc_dh + seg_dh >= target_dh:
                need = (target_dh - acc_dh) / max(r, 1e-9)
                val = (delta_bins + need) * bin_sec
                return min(val, float(cap_sec)) if cap_sec is not None else val
            acc_dh += seg_dh
            delta_bins += seg_len
            u = float(b + 1)
        need_tail = (target_dh - acc_dh) / max(eff_tail_rate, 1e-9)
        val = (delta_bins + min(need_tail, 120.0)) * bin_sec
        return min(val, float(cap_sec)) if cap_sec is not None else val

    p50_sec = _cond_quantile(0.50, cap_sec=max_expected_sec)
    p90_sec = max(p50_sec, _cond_quantile(0.10, cap_sec=max_p90_sec))
    out["p50_remaining_sec"] = p50_sec
    out["p90_remaining_sec"] = p90_sec
    return out


# ----------------------------------------------------------------------------- Vectorized Batch Summary & Metrics

def conditional_survival_summary(
    hazards: np.ndarray,
    *,
    bin_sec: float,
    elapsed_sec: float | np.ndarray = 0.0,
    horizons_sec: tuple[float, ...] = (900.0, 1800.0, 3600.0),
) -> pd.DataFrame:
    """From discrete hazards ``(N, B)``, compute conditional clearance probs & expected remaining duration."""
    H = np.clip(np.asarray(hazards, dtype=np.float64), 1e-6, 1.0 - 1e-6)
    n, B = H.shape
    if n == 0:
        cols = [f"p_clear_{int(h)}s" for h in horizons_sec] + ["expected_remaining_sec", "p50_remaining_sec", "p90_remaining_sec"]
        return pd.DataFrame(columns=cols)

    el = np.broadcast_to(np.asarray(elapsed_sec, dtype=np.float64), (n,))
    b0 = np.clip(np.floor(np.maximum(el, 0.0) / bin_sec).astype(np.int32), 0, B - 1)

    log_surv = np.cumsum(np.log(1.0 - H), axis=1)
    surv_full = np.exp(log_surv)
    rows = np.arange(n)
    denom = np.where(b0 > 0, surv_full[rows, np.maximum(b0 - 1, 0)], 1.0)
    denom = np.maximum(denom, 1e-9)

    bin_grid = np.arange(B)[None, :]
    valid = bin_grid >= b0[:, None]
    S_cond = np.where(valid, np.clip(surv_full / denom[:, None], 0.0, 1.0), 1.0)

    out: dict[str, np.ndarray] = {}
    for h_sec in horizons_sec:
        n_steps = max(1, int(round(h_sec / bin_sec)))
        target_bin = np.minimum(b0 + n_steps - 1, B - 1)
        p_surv = S_cond[rows, target_bin]
        extra_bins = np.maximum(0, (b0 + n_steps - 1) - (B - 1))
        tail_h = H[:, -1]
        p_surv = p_surv * np.power(1.0 - tail_h, extra_bins)
        out[f"p_clear_{int(h_sec)}s"] = np.clip(1.0 - p_surv, 0.0, 1.0)

    surv_sum = np.sum(np.where(valid, S_cond, 0.0), axis=1)
    tail_surv = S_cond[:, -1]
    tail_exp = bin_sec * tail_surv / np.maximum(H[:, -1], 0.02)
    exp_rem = bin_sec * (0.5 + surv_sum - 0.5 * tail_surv) + tail_exp
    out["expected_remaining_sec"] = np.maximum(0.0, exp_rem)

    for q_name, q_surv in (("p50_remaining_sec", 0.50), ("p90_remaining_sec", 0.10)):
        q_vals = np.empty(n, dtype=np.float64)
        for i in range(n):
            sb = S_cond[i, b0[i] :]
            below = np.where(sb <= q_surv)[0]
            if len(below):
                k = int(below[0])
                s_hi = 1.0 if k == 0 else float(sb[k - 1])
                s_lo = float(sb[k])
                frac = (s_hi - q_surv) / max(s_hi - s_lo, 1e-9)
                q_vals[i] = (k + np.clip(frac, 0.0, 1.0)) * bin_sec
            else:
                rem_bins = len(sb)
                s_end = max(float(sb[-1]), 1e-9)
                extra = math.log(q_surv / s_end) / math.log(max(1.0 - float(H[i, -1]), 1e-6)) if s_end > q_surv else 0.0
                q_vals[i] = (rem_bins + min(extra, 60.0)) * bin_sec
        out[q_name] = q_vals
    return pd.DataFrame(out)


def _fit_censoring_km(duration_sec: np.ndarray, event: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    dur = np.asarray(duration_sec, dtype=np.float64)
    cens = (1 - np.asarray(event, dtype=np.int32)).astype(np.int32)
    order = np.argsort(dur)
    dur_s = dur[order]
    cens_s = cens[order]
    uniq_t, idx, _counts = np.unique(dur_s, return_index=True, return_counts=True)
    n_tot = len(dur_s)
    at_risk = n_tot - idx
    d_cens = np.add.reduceat(cens_s, idx).astype(np.float64)
    surv = np.cumprod(1.0 - d_cens / np.maximum(at_risk, 1.0))
    return uniq_t, np.clip(surv, 0.05, 1.0)


def _eval_step(times: np.ndarray, vals: np.ndarray, q: np.ndarray, left_limit: bool = False) -> np.ndarray:
    if len(times) == 0:
        return np.ones_like(q, dtype=np.float64)
    side = "left" if left_limit else "right"
    pos = np.searchsorted(times, q, side=side) - 1
    return np.where(pos >= 0, vals[np.clip(pos, 0, len(vals) - 1)], 1.0)


def ipcw_brier_and_ece(
    duration_sec: np.ndarray,
    event: np.ndarray,
    pred_clear_prob: np.ndarray,
    horizon_sec: float,
    *,
    cens_km: tuple[np.ndarray, np.ndarray] | None = None,
    n_ece_bins: int = 10,
) -> tuple[float, float]:
    """Compute IPCW Brier Score and IPCW Expected Calibration Error at ``horizon_sec``."""
    dur = np.asarray(duration_sec, dtype=np.float64)
    ev = np.asarray(event, dtype=np.int32)
    p = np.clip(np.asarray(pred_clear_prob, dtype=np.float64), 0.0, 1.0)
    if len(dur) == 0:
        return float("nan"), float("nan")
    ct, cg = cens_km if cens_km is not None else _fit_censoring_km(dur, ev)

    cleared_by_h = (dur <= horizon_sec) & (ev == 1)
    survived_past_h = dur > horizon_sec
    weights = np.zeros(len(dur), dtype=np.float64)
    y_bin = np.zeros(len(dur), dtype=np.float64)

    if cleared_by_h.any():
        g_t = _eval_step(ct, cg, dur[cleared_by_h], left_limit=True)
        weights[cleared_by_h] = 1.0 / np.maximum(g_t, 0.05)
        y_bin[cleared_by_h] = 1.0
    if survived_past_h.any():
        g_h = float(_eval_step(ct, cg, np.array([horizon_sec]), left_limit=False)[0])
        weights[survived_past_h] = 1.0 / max(g_h, 0.05)
        y_bin[survived_past_h] = 0.0

    w_sum = float(weights.sum())
    if w_sum <= 0.0:
        return float("nan"), float("nan")
    brier = float(np.sum(weights * np.square(y_bin - p)) / w_sum)

    mask = weights > 0.0
    pm, ym, wm = p[mask], y_bin[mask], weights[mask]
    edges = np.unique(np.quantile(pm, np.linspace(0.0, 1.0, n_ece_bins + 1)))
    if len(edges) < 2:
        ece = float(abs(np.sum(wm * ym) / w_sum - np.sum(wm * pm) / w_sum))
    else:
        b_id = np.clip(np.digitize(pm, edges[1:-1], right=True), 0, len(edges) - 2)
        ece = 0.0
        for b in range(len(edges) - 1):
            bm = b_id == b
            if not bm.any():
                continue
            wb = float(wm[bm].sum())
            ece += (wb / w_sum) * abs(float(np.sum(wm[bm] * ym[bm]) / wb) - float(np.sum(wm[bm] * pm[bm]) / wb))
    return brier, float(ece)


def harrells_c_index(
    duration_sec: np.ndarray,
    event: np.ndarray,
    predicted_duration_sec: np.ndarray,
    *,
    max_samples: int = 4000,
    seed: int = 42,
) -> float:
    """Harrell's concordance index for right-censored survival times."""
    dur = np.asarray(duration_sec, dtype=np.float64)
    ev = np.asarray(event, dtype=np.int32)
    pred = np.asarray(predicted_duration_sec, dtype=np.float64)
    fin = np.isfinite(dur) & np.isfinite(pred)
    dur, ev, pred = dur[fin], ev[fin], pred[fin]
    if len(dur) < 2 or ev.sum() == 0:
        return 0.5
    if len(dur) > max_samples:
        rng = np.random.default_rng(seed)
        idx = rng.choice(len(dur), size=max_samples, replace=False)
        dur, ev, pred = dur[idx], ev[idx], pred[idx]

    ev_idx = np.where(ev == 1)[0]
    concordant = 0.0
    comparable = 0.0
    for s in range(0, len(ev_idx), 512):
        bi = ev_idx[s : s + 512]
        comp = dur[bi, None] < dur[None, :]
        comparable += float(comp.sum())
        if comp.any():
            p_diff = pred[None, :] - pred[bi, None]
            concordant += float(np.sum(comp & (p_diff > 1e-9))) + 0.5 * float(np.sum(comp & (np.abs(p_diff) <= 1e-9)))
    return float(concordant / comparable) if comparable > 0 else 0.5


def evaluate_survival_model(
    events_df: pd.DataFrame,
    *,
    covariates: list[str],
    bin_sec: float,
    n_bins: int,
    eval_horizons_sec: tuple[float, ...],
    backend: str = "logistic",
    test_share: float = 0.25,
    val_share: float = 0.15,
    seed: int = 42,
) -> dict:
    """Strict chronological out-of-sample evaluation comparing Covariate Hazard vs Marginal KM."""
    if events_df is None or len(events_df) < 30:
        return {"status": "insufficient_data", "n_total": 0 if events_df is None else int(len(events_df))}

    df = events_df.sort_values("start_ts").reset_index(drop=True)
    n = len(df)
    n_test = max(8, int(round(n * test_share)))
    n_val = max(6, int(round((n - n_test) * val_share))) if backend == "lightgbm" else 0
    n_tr = n - n_test - n_val
    if n_tr < 15:
        return {"status": "insufficient_data", "n_total": n}

    tr = df.iloc[:n_tr].reset_index(drop=True)
    va = df.iloc[n_tr : n_tr + n_val].reset_index(drop=True) if n_val > 0 else None
    te = df.iloc[n_tr + n_val :].reset_index(drop=True)

    ent_tr = tr["entry_sec"].values if "entry_sec" in tr.columns else None
    ent_te = te["entry_sec"].values if "entry_sec" in te.columns else np.zeros(len(te))
    km = MarginalKaplanMeier(bin_sec, n_bins).fit(tr["duration_sec"].values, tr["event"].values, ent_tr)

    usable_covs = [c for c in covariates if c in tr.columns and tr[c].nunique(dropna=True) >= 2]
    model = DiscreteSurvivalHazardModel(
        bin_sec=bin_sec, n_bins=n_bins, backend=backend, covariates=usable_covs, seed=seed,
    ).fit(tr, va)

    h_km = km.predict_hazards(len(te))
    h_mod = model.predict_hazards(te)
    sum_km = conditional_survival_summary(h_km, bin_sec=bin_sec, elapsed_sec=ent_te, horizons_sec=eval_horizons_sec)
    sum_mod = conditional_survival_summary(h_mod, bin_sec=bin_sec, elapsed_sec=ent_te, horizons_sec=eval_horizons_sec)

    rem_dur = np.maximum(0.0, te["duration_sec"].values.astype(np.float64) - np.asarray(ent_te, dtype=np.float64))
    ev_te = te["event"].values.astype(np.int32)
    rem_tr = np.maximum(0.0, tr["duration_sec"].values.astype(np.float64) - (np.zeros(len(tr)) if ent_tr is None else ent_tr))
    cens_km = _fit_censoring_km(rem_tr, tr["event"].values)

    per_h = []
    for h_sec in eval_horizons_sec:
        col = f"p_clear_{int(h_sec)}s"
        b_km, e_km = ipcw_brier_and_ece(rem_dur, ev_te, sum_km[col].values, h_sec, cens_km=cens_km)
        b_mod, e_mod = ipcw_brier_and_ece(rem_dur, ev_te, sum_mod[col].values, h_sec, cens_km=cens_km)
        bss = (1.0 - b_mod / b_km) if (math.isfinite(b_km) and b_km > 1e-9) else float("nan")
        per_h.append({
            "horizon_sec": int(h_sec),
            "km_ipcw_brier": round(b_km, 5),
            "model_ipcw_brier": round(b_mod, 5),
            "brier_skill_score": round(bss, 5) if math.isfinite(bss) else None,
            "km_ece": round(e_km, 5),
            "model_ece": round(e_mod, 5),
        })

    c_mod = harrells_c_index(rem_dur, ev_te, sum_mod["expected_remaining_sec"].values, seed=seed)
    c_km = harrells_c_index(rem_dur, ev_te, sum_km["expected_remaining_sec"].values, seed=seed)
    ll_mod = discrete_hazard_loglik(h_mod, te["duration_sec"].values, ev_te, bin_sec=bin_sec, entry_sec=ent_te) / len(te)
    ll_km = discrete_hazard_loglik(h_km, te["duration_sec"].values, ev_te, bin_sec=bin_sec, entry_sec=ent_te) / len(te)

    mean_brier_mod = float(np.nanmean([x["model_ipcw_brier"] for x in per_h]))
    mean_brier_km = float(np.nanmean([x["km_ipcw_brier"] for x in per_h]))
    mean_ece_mod = float(np.nanmean([x["model_ece"] for x in per_h]))
    mean_ece_km = float(np.nanmean([x["km_ece"] for x in per_h]))

    return {
        "status": "ok",
        "backend": model.backend,
        "n_train": int(len(tr)),
        "n_val": int(len(va)) if va is not None else 0,
        "n_test": int(len(te)),
        "event_rate_test": round(float(ev_te.mean()), 4),
        "mean_ipcw_brier_model": round(mean_brier_mod, 5),
        "mean_ipcw_brier_km": round(mean_brier_km, 5),
        "brier_skill_vs_km": round(1.0 - mean_brier_mod / mean_brier_km, 5) if mean_brier_km > 1e-9 else None,
        "mean_ece_model": round(mean_ece_mod, 5),
        "mean_ece_km": round(mean_ece_km, 5),
        "c_index_model": round(c_mod, 5),
        "c_index_km": round(c_km, 5),
        "loglik_per_event_model": round(ll_mod, 5),
        "loglik_per_event_km": round(ll_km, 5),
        "by_horizon": per_h,
        "model": model,
        "km": km,
    }


# ----------------------------------------------------------------------------- Shared Train/Serve Covariate Builders

def _time_covs(ts: float) -> tuple[float, float, float, float]:
    local = datetime.fromtimestamp(float(ts), NY_TZ)
    hour = local.hour + local.minute / 60.0
    dow = local.weekday()
    h_sin = math.sin(2.0 * math.pi * hour / 24.0)
    h_cos = math.cos(2.0 * math.pi * hour / 24.0)
    wknd = 1.0 if dow >= 5 else 0.0
    peak = 1.0 if (dow < 5 and ((7 <= local.hour <= 9) or (16 <= local.hour <= 19))) else 0.0
    return h_sin, h_cos, peak, wknd


def alert_covariates_from_record(
    alert: dict,
    created_ts: float,
    *,
    cause: str | None = None,
    concurrent_alerts: float = 0.0,
    weather: dict | None = None,
) -> dict[str, float]:
    """Build exact live covariate dictionary for a single delay alert (zero train-serve skew)."""
    c = str(cause or alert.get("cause_category") or alert.get("cause") or "unknown").lower().strip()
    if c == "weather":
        c = "water_weather"
    routes = alert.get("routes") or []
    n_routes = float(max(1, len(routes))) if isinstance(routes, (list, tuple, set)) else 1.0
    atype = str(alert.get("alert_type") or "").lower()
    h_sin, h_cos, peak, wknd = _time_covs(created_ts)

    out: dict[str, float] = {f"cause_{nm}": (1.0 if c == nm else 0.0) for nm in ALERT_CAUSE_DUMMIES}
    out.update({
        "cause_code": float(CAUSE_CODE.get(c, 0)),
        "n_routes": n_routes,
        "is_delay_type": 1.0 if ("delay" in atype or not atype) else 0.0,
        "is_reroute_type": 1.0 if any(k in atype for k in ("reroute", "express", "local")) else 0.0,
        "is_suspend_type": 1.0 if any(k in atype for k in ("suspend", "part")) else 0.0,
        "hour_sin": h_sin,
        "hour_cos": h_cos,
        "peak": peak,
        "weekend": wknd,
        "concurrent_alerts": float(max(0.0, concurrent_alerts)),
    })
    if weather:
        for k in ("precip_3h_mm", "snow_cm", "temp_c"):
            if k in weather and weather[k] is not None:
                out[k] = float(weather[k])
    return out


def hold_covariates_from_record(
    route_id: str | None,
    direction: str | None,
    ts: float,
    *,
    stop_outdoor: float | None = None,
    stop_cbtc: float | None = None,
    stop_activity: float | None = None,
    alert_active: float = 0.0,
    n_river_cross: float | None = None,
    sched_run_sec: float | None = None,
    weather: dict | None = None,
) -> dict[str, float]:
    """Build exact live covariate dictionary for a station hold or tunnel stall."""
    r = str(route_id or "").strip()
    dr = str(direction or "").strip().upper()
    h_sin, h_cos, peak, wknd = _time_covs(ts)
    out: dict[str, float] = {
        "dir_south": 1.0 if dr == "S" else 0.0,
        "is_irt": 1.0 if r in IRT_ROUTES else 0.0,
        "hour_sin": h_sin,
        "hour_cos": h_cos,
        "peak": peak,
        "weekend": wknd,
        "alert_active": float(alert_active or 0.0),
    }
    if stop_outdoor is not None and math.isfinite(float(stop_outdoor)):
        out["stop_outdoor"] = float(stop_outdoor)
    if stop_cbtc is not None and math.isfinite(float(stop_cbtc)):
        out["stop_cbtc"] = float(stop_cbtc)
    if stop_activity is not None and math.isfinite(float(stop_activity)):
        out["stop_activity"] = float(stop_activity)
    if n_river_cross is not None and math.isfinite(float(n_river_cross)):
        out["n_river_cross"] = float(n_river_cross)
    if sched_run_sec is not None and math.isfinite(float(sched_run_sec)):
        out["sched_run_sec"] = float(sched_run_sec)
    if weather:
        for k in ("precip_3h_mm", "snow_cm", "temp_c"):
            if k in weather and weather[k] is not None:
                out[k] = float(weather[k])
    return out


def _attach_weather_covs(df: pd.DataFrame, ts_col: str, weather_hourly: pd.DataFrame | None) -> pd.DataFrame:
    out = df.copy()
    t = pd.to_numeric(out[ts_col], errors="coerce").values.astype(np.float64)
    loc = pd.to_datetime(t, unit="s", utc=True).tz_convert(NY_TZ)
    hour = loc.hour.values + loc.minute.values / 60.0
    dow = loc.weekday.values
    out["hour_sin"] = np.sin(2.0 * math.pi * hour / 24.0).astype(np.float32)
    out["hour_cos"] = np.cos(2.0 * math.pi * hour / 24.0).astype(np.float32)
    out["weekend"] = (dow >= 5).astype(np.float32)
    out["peak"] = ((dow < 5) & (((loc.hour.values >= 7) & (loc.hour.values <= 9)) | ((loc.hour.values >= 16) & (loc.hour.values <= 19)))).astype(np.float32)

    out["precip_3h_mm"] = np.float32(0.0)
    out["snow_cm"] = np.float32(0.0)
    out["temp_c"] = np.float32(15.0)
    if weather_hourly is not None and not weather_hourly.empty:
        wh = weather_hourly.copy()
        ts_dt = pd.to_datetime(wh["ts"])
        if ts_dt.dt.tz is None:
            ts_dt = ts_dt.dt.tz_localize(NY_TZ, ambiguous="NaT", nonexistent="shift_forward")
        wh["_ts"] = ts_dt.astype("int64") / 1e9
        wh = wh[wh["_ts"].notna()].sort_values("_ts").reset_index(drop=True)
        wh["_p3h"] = pd.to_numeric(wh.get("precip_mm", 0.0), errors="coerce").fillna(0.0).rolling(3, min_periods=1).sum()
        idx = np.clip(np.searchsorted(wh["_ts"].values, t, side="right") - 1, 0, len(wh) - 1)
        valid = np.abs(t - wh["_ts"].values[idx]) <= 7200.0
        out["precip_3h_mm"] = np.where(valid, wh["_p3h"].values[idx], 0.0).astype(np.float32)
        out["snow_cm"] = np.where(valid, pd.to_numeric(wh.get("snow_cm", 0.0), errors="coerce").fillna(0.0).values[idx], 0.0).astype(np.float32)
        out["temp_c"] = np.where(valid, pd.to_numeric(wh.get("temp_c", 15.0), errors="coerce").fillna(15.0).values[idx], 15.0).astype(np.float32)
    return out


def prepare_lifecycle_alert_events(
    events: pd.DataFrame,
    *,
    weather_hourly: pd.DataFrame | None = None,
    max_horizon_sec: float = 21600.0,
) -> pd.DataFrame:
    """Convert ``delay_lifecycle.live_events`` output into survival-ready alert clearance events."""
    if events is None or events.empty:
        return pd.DataFrame()
    ev = events[pd.to_numeric(events["duration_min"], errors="coerce").fillna(0.0) > 0.0].copy()
    if ev.empty:
        return pd.DataFrame()
    ev = ev.sort_values("start_ts").reset_index(drop=True)

    dur = pd.to_numeric(ev["duration_min"], errors="coerce").values.astype(np.float64) * 60.0
    cens = ev["censored"].fillna(False).astype(bool).values
    is_event = (~cens) & (dur < max_horizon_sec)

    out = pd.DataFrame()
    out["alert_id"] = ev["alert_id"].astype(str).values if "alert_id" in ev.columns else np.arange(len(ev)).astype(str)
    out["start_ts"] = pd.to_numeric(ev["start_ts"], errors="coerce").values.astype(np.float64)
    out["entry_sec"] = 0.0
    out["duration_sec"] = np.minimum(dur, max_horizon_sec)
    out["event"] = is_event.astype(np.int32)

    cause_col = "cause" if "cause" in ev.columns else ("cause_category" if "cause_category" in ev.columns else None)
    causes = ev[cause_col].fillna("unknown").astype(str).str.lower().replace({"weather": "water_weather"}) if cause_col else pd.Series("unknown", index=ev.index)
    out["cause_code"] = causes.map(lambda c: CAUSE_CODE.get(c, 0)).astype(np.float32)
    for nm in ALERT_CAUSE_DUMMIES:
        out[f"cause_{nm}"] = (causes == nm).astype(np.float32)

    def _n_rts(v) -> float:
        if isinstance(v, (list, tuple, set)):
            return float(max(1, len(v)))
        if isinstance(v, str) and v.startswith("["):
            return float(max(1, v.count(",") + 1)) if len(v) > 2 else 1.0
        return 1.0

    out["n_routes"] = ev["routes"].map(_n_rts).astype(np.float32) if "routes" in ev.columns else np.float32(1.0)
    atype = ev["alert_type"].fillna("delays").astype(str).str.lower() if "alert_type" in ev.columns else pd.Series("delays", index=ev.index)
    out["is_delay_type"] = atype.str.contains("delay").astype(np.float32)
    out["is_reroute_type"] = (atype.str.contains("reroute") | atype.str.contains("express") | atype.str.contains("local")).astype(np.float32)
    out["is_suspend_type"] = (atype.str.contains("suspend") | atype.str.contains("part")).astype(np.float32)

    starts = out["start_ts"].values
    ends = starts + dur
    conc = np.zeros(len(out), dtype=np.float32)
    for i in range(len(out)):
        t_i = starts[i]
        conc[i] = float(np.sum((starts < t_i) & (ends > t_i)))
    out["concurrent_alerts"] = conc
    out = _attach_weather_covs(out, "start_ts", weather_hourly)
    return out


def prepare_station_hold_events(
    dwells: pd.DataFrame,
    *,
    static: StaticGTFS | None = None,
    stations: str | Path | pd.DataFrame | None = None,
    weather_hourly: pd.DataFrame | None = None,
    alerts: pd.DataFrame | None = None,
    min_hold_sec: float = 120.0,
    max_horizon_sec: float = 3600.0,
) -> pd.DataFrame:
    """Build clean station-hold survival events (1-min bins up to 60m) with terminal & glitch exclusion."""
    if dwells is None or dwells.empty:
        return pd.DataFrame()
    d = dwells.copy()
    d["dwell_sec"] = pd.to_numeric(d["dwell_sec"], errors="coerce")
    has_ts = "stopped_from_ts" in d.columns
    if has_ts:
        d["stopped_from_ts"] = pd.to_numeric(d["stopped_from_ts"], errors="coerce")
        # Allow synthetic unit-test timestamps only if ALL timestamps are < MIN_VALID_TS; filter 1970 corruption when mixed
        real_mask = d["stopped_from_ts"].notna() & (d["stopped_from_ts"] >= MIN_VALID_TS)
        if real_mask.any():
            d = d[real_mask]
        else:
            d = d[d["stopped_from_ts"].notna()]
    else:
        d["stopped_from_ts"] = float(MIN_VALID_TS)

    d = d[d["dwell_sec"].notna() & (d["dwell_sec"] >= min_hold_sec) & (d["dwell_sec"] <= 7200.0)].copy()
    if "polls" in d.columns:
        polls = pd.to_numeric(d["polls"], errors="coerce")
        d = d[polls.isna() | (polls > 1)]
    if d.empty:
        return pd.DataFrame()

    if static is not None and "route_id" in d.columns and "stop_id" in d.columns:
        if hasattr(static, "all_trip_terminals"):
            rt_terms = {(r, sid) for r, _dr, sid in static.all_trip_terminals()}
            keep = [(str(r), str(sid)) not in rt_terms for r, sid in zip(d["route_id"].fillna(""), d["stop_id"].fillna(""))]
            d = d.loc[keep].copy()
        else:
            term_stops = gtfs_terminals(static, d["route_id"].dropna().unique())
            d = d[~d["stop_id"].isin(term_stops)].copy()
    if d.empty:
        return pd.DataFrame()

    d["start_ts"] = d["stopped_from_ts"].astype(np.float64)
    d["entry_sec"] = float(min_hold_sec)
    cens_col = d["censored"].fillna(False).astype(bool).values if "censored" in d.columns else np.zeros(len(d), dtype=bool)
    d["event"] = ((~cens_col) & (d["dwell_sec"].values < max_horizon_sec)).astype(np.int32)
    d["duration_sec"] = np.minimum(d["dwell_sec"].values.astype(np.float64), max_horizon_sec)

    rt_s = d["route_id"].fillna("").astype(str) if "route_id" in d.columns else pd.Series("", index=d.index)
    dr_s = d["direction"].fillna("").astype(str).str.upper() if "direction" in d.columns else pd.Series("", index=d.index)
    d["route_code"] = rt_s.map(lambda r: ROUTE_CODE.get(r, len(ROUTES))).astype(np.float32)
    d["dir_code"] = dr_s.map({"N": 0.0, "S": 1.0}).fillna(2.0).astype(np.float32)
    d["dir_south"] = (dr_s == "S").astype(np.float32)
    d["is_irt"] = rt_s.isin(IRT_ROUTES).astype(np.float32)

    st_tbl = load_station_topology(stations)
    if not st_tbl.empty and "stop_id" in d.columns:
        d["_psid"] = d["stop_id"].map(parent_stop_id)
        d = d.merge(st_tbl[["parent_stop_id", "outdoor", "cbtc", "station_activity"]], left_on="_psid", right_on="parent_stop_id", how="left")
        d["stop_outdoor"] = d["outdoor"].fillna(0.0).astype(np.float32)
        d["stop_cbtc"] = d["cbtc"].fillna(0.0).astype(np.float32)
        d["stop_activity"] = d["station_activity"].fillna(1.0).astype(np.float32)
    else:
        d["stop_outdoor"] = np.float32(0.0)
        d["stop_cbtc"] = np.float32(0.0)
        d["stop_activity"] = np.float32(1.0)

    d["alert_active"] = np.float32(0.0)
    if alerts is not None and not alerts.empty and "active_start" in alerts.columns:
        al = alerts[~alerts["planned"].fillna(False).astype(bool)].copy() if "planned" in alerts.columns else alerts.copy()
        al_s = pd.to_numeric(al["active_start"], errors="coerce").values
        al_e = pd.to_numeric(al["active_end"].fillna(al.get("last_seen_ts")), errors="coerce").values
        ok = np.isfinite(al_s) & np.isfinite(al_e) & (al_e >= al_s)
        if ok.any():
            by_rt: dict[str, tuple[list[float], list[float]]] = {}
            for s_t, e_t, rts in zip(al_s[ok], al_e[ok], al.loc[ok, "routes"]):
                rlist = rts if isinstance(rts, (list, tuple)) else []
                for r in rlist:
                    by_rt.setdefault(str(r), ([], []))[0].append(float(s_t))
                    by_rt[str(r)][1].append(float(e_t))
            act = np.zeros(len(d), dtype=np.float32)
            t_arr = d["start_ts"].values
            r_arr = rt_s.values
            for r, (ss, ee) in by_rt.items():
                m = r_arr == r
                if not m.any():
                    continue
                ss_a = np.asarray(ss, dtype=np.float64)
                ee_a = np.asarray(ee, dtype=np.float64)
                tr_v = t_arr[m]
                hit = np.zeros(len(tr_v), dtype=bool)
                for k0 in range(0, len(ss_a), 256):
                    hit |= np.any((tr_v[:, None] >= ss_a[None, k0 : k0 + 256]) & (tr_v[:, None] <= ee_a[None, k0 : k0 + 256]), axis=1)
                act[m] = hit.astype(np.float32)
            d["alert_active"] = act

    d = _attach_weather_covs(d, "start_ts", weather_hourly)
    keep_cols = ["start_ts", "entry_sec", "duration_sec", "event", "route_id", "stop_id"] + list(
        dict.fromkeys(HOLD_LOGISTIC_COVARIATES + HOLD_COVARIATES)
    )
    return d[[c for c in keep_cols if c in d.columns]].reset_index(drop=True)


def prepare_tunnel_stall_events(
    feature_k1_df: pd.DataFrame,
    *,
    stall_threshold_sec: float = 120.0,
    max_horizon_sec: float = 3600.0,
) -> pd.DataFrame:
    """Build tunnel-stall survival events (``IN_TRANSIT_TO`` excess >= ``stall_threshold_sec``) from ``k=1`` hops."""
    if feature_k1_df is None or feature_k1_df.empty:
        return pd.DataFrame()
    df = feature_k1_df[feature_k1_df["k"] == 1] if "k" in feature_k1_df.columns else feature_k1_df
    if df.empty or "delta_sec" not in df.columns:
        return pd.DataFrame()

    excess = pd.to_numeric(df["delta_sec"], errors="coerce").values.astype(np.float64)
    if "recent_stop_dwell_sec" in df.columns:
        dw_ex = np.maximum(0.0, pd.to_numeric(df["recent_stop_dwell_sec"], errors="coerce").fillna(40.0).values - 40.0)
        excess = excess - 0.5 * dw_ex
    mask = np.isfinite(excess) & (excess >= stall_threshold_sec) & (excess <= 7200.0)
    if not mask.any():
        return pd.DataFrame()
    sub = df.loc[mask].copy().reset_index(drop=True)
    ex_sub = excess[mask]

    rt_s = sub["route_id"].astype(str)
    dr_s = sub["direction"].fillna("").astype(str).str.upper() if "direction" in sub.columns else pd.Series("", index=sub.index)
    out = pd.DataFrame()
    out["start_ts"] = pd.to_numeric(sub["t"], errors="coerce").values.astype(np.float64)
    out["entry_sec"] = float(stall_threshold_sec)
    out["event"] = (ex_sub < max_horizon_sec).astype(np.int32)
    out["duration_sec"] = np.minimum(ex_sub, max_horizon_sec)
    out["route_id"] = rt_s.values
    out["stop_id"] = sub["u"].astype(str).values
    out["route_code"] = rt_s.map(lambda r: ROUTE_CODE.get(r, len(ROUTES))).astype(np.float32)
    out["dir_code"] = dr_s.map({"N": 0.0, "S": 1.0}).fillna(2.0).astype(np.float32)
    out["dir_south"] = (dr_s == "S").astype(np.float32)
    out["is_irt"] = rt_s.isin(IRT_ROUTES).astype(np.float32)
    out["stop_outdoor"] = pd.to_numeric(sub.get("frac_outdoor_ahead", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["stop_cbtc"] = pd.to_numeric(sub.get("cbtc_frac_ahead", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["n_river_cross"] = pd.to_numeric(sub.get("n_river_crossings_ahead", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["sched_run_sec"] = pd.to_numeric(sub.get("sched_run_sec", 120.0), errors="coerce").fillna(120.0).astype(np.float32)
    out["hour_sin"] = pd.to_numeric(sub.get("hour_sin", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["hour_cos"] = pd.to_numeric(sub.get("hour_cos", 1.0), errors="coerce").fillna(1.0).astype(np.float32)
    out["peak"] = pd.to_numeric(sub.get("peak", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["weekend"] = pd.to_numeric(sub.get("weekend", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["alert_active"] = pd.to_numeric(sub.get("alert_active", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["precip_3h_mm"] = pd.to_numeric(sub.get("precip_3h_mm", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    out["snow_cm"] = pd.to_numeric(sub.get("snow_cm", 0.0), errors="coerce").fillna(0.0).astype(np.float32)
    return out


def prepare_alert_clearance_events(
    alerts: pd.DataFrame,
    *,
    weather_hourly: pd.DataFrame | None = None,
    max_horizon_sec: float = 21600.0,
) -> pd.DataFrame:
    """Build unplanned alert clearance survival events (5-min bins up to 360m) from raw lake alerts."""
    if alerts is None or alerts.empty:
        return pd.DataFrame()
    a = alerts.copy()
    if "planned" in a.columns:
        a = a[~a["planned"].fillna(False).astype(bool)].copy()
    a["active_start"] = pd.to_numeric(a["active_start"], errors="coerce")
    a["active_end"] = pd.to_numeric(a.get("active_end"), errors="coerce")
    a["last_seen_ts"] = pd.to_numeric(a.get("last_seen_ts"), errors="coerce")
    a = a[a["active_start"].notna() & (a["active_start"] >= MIN_VALID_TS)].copy()
    if a.empty:
        return pd.DataFrame()

    obs_horizon = float(np.nanmax(a["last_seen_ts"].values)) if a["last_seen_ts"].notna().any() else float(a["active_start"].max())
    has_end = a["active_end"].notna() & (a["active_end"] > a["active_start"])
    end_ts = np.where(has_end, a["active_end"].values, a["last_seen_ts"].values)
    dur = end_ts - a["active_start"].values
    valid = np.isfinite(dur) & (dur >= 60.0) & (dur <= 86400.0)
    a = a.loc[valid].copy().reset_index(drop=True)
    dur = dur[valid]
    has_end = has_end.values[valid]
    end_ts = end_ts[valid]

    still_open = (~has_end) & (end_ts >= obs_horizon - 600.0)
    event = (~still_open) & (dur < max_horizon_sec)

    out = pd.DataFrame()
    out["alert_id"] = a["alert_id"].astype(str).values if "alert_id" in a.columns else np.arange(len(a)).astype(str)
    out["start_ts"] = a["active_start"].values.astype(np.float64)
    out["entry_sec"] = 0.0
    out["duration_sec"] = np.minimum(dur, max_horizon_sec).astype(np.float64)
    out["event"] = event.astype(np.int32)

    cause = a["cause_category"].fillna("unknown").astype(str).str.lower().replace({"weather": "water_weather"}) if "cause_category" in a.columns else pd.Series("unknown", index=a.index)
    out["cause_code"] = cause.map(lambda c: CAUSE_CODE.get(c, 0)).astype(np.float32)
    for nm in ALERT_CAUSE_DUMMIES:
        out[f"cause_{nm}"] = (cause == nm).astype(np.float32)

    def _n_rts(v) -> float:
        if isinstance(v, (list, tuple, set)):
            return float(max(1, len(v)))
        if isinstance(v, str) and v.startswith("["):
            return float(max(1, v.count(",") + 1)) if len(v) > 2 else 1.0
        return 1.0

    out["n_routes"] = a["routes"].map(_n_rts).astype(np.float32) if "routes" in a.columns else np.float32(1.0)
    atype = a["alert_type"].fillna("").astype(str).str.lower() if "alert_type" in a.columns else pd.Series("", index=a.index)
    out["is_delay_type"] = atype.str.contains("delay").astype(np.float32)
    out["is_reroute_type"] = (atype.str.contains("reroute") | atype.str.contains("express") | atype.str.contains("local")).astype(np.float32)
    out["is_suspend_type"] = (atype.str.contains("suspend") | atype.str.contains("part")).astype(np.float32)

    starts = out["start_ts"].values
    ends = starts + dur
    conc = np.zeros(len(out), dtype=np.float32)
    for i in range(len(out)):
        t_i = starts[i]
        conc[i] = float(np.sum((starts < t_i) & (ends > t_i)))
    out["concurrent_alerts"] = conc
    out = _attach_weather_covs(out, "start_ts", weather_hourly)
    return out.sort_values("start_ts").reset_index(drop=True)
