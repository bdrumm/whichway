"""Client prediction engine: tables fitted at build time that the browser and the phone apply to the live feeds.

The server-side engine (learned quantile model, look-back propagation model, forward simulation) needs the
arrival store. The clients only have the feeds, the timetable extract and the published tables, so the
prediction engine they run is table-driven and fitted here from the collected history:

* **ETA calibration** — the feed's error (arrival − feed ETA) by route and forecast horizon: bias and the
  p10/p90 spread from the ETA samples matched to arrivals, shrunk toward the all-routes value. The arrivals are
  the store's times, which run into the dwell; the phone takes the line's recorded lag off to get the train
  coming in (PlatformTiming.recordedLag). A separate table covers trips the feed is only playing the timetable
  for (every stop time on the timetable's 30 s grid: a train that is not tracked yet), whose real train runs
  ahead of or behind the timetable unseen (Nov 4 2026: a G at 4 Av-9 St minutes before its timetable time).
* **Hold survival** — from the hold log: given a train has already been held ``t`` seconds, the expected
  (winsorized at 30 min), median and p90 remaining hold (the fixed "10 more minutes" scenario was +11 min
  biased on the scored live forecasts) and the chance it clears within two minutes.
* **Lateness carry** — from the arrivals: how lateness at the train's current stop maps to lateness ``k``
  stops later, per route (slope, intercept, residual spread), shrunk toward slope 1 / intercept 0, and per
  route × time band (night, AM peak, midday, PM peak, evening, weekend day / night) shrunk toward the route:
  the same lateness grows differently at 8 am than at 10 pm. Lookups fall back route-band → route → band → all.

``predict_line`` is the reference implementation of what the clients compute (``site/rt-client.js`` and the
iOS app port it and are tested against it): per train and downstream stop a calibrated feed ETA, a state
ETA from the lateness carry, their inverse-variance blend, the hold correction for held trains, and the
headway cascade (no train arrives within ``min_headway_sec`` of the one ahead) under the scenarios
``baseline`` (expected remaining hold), ``hold_persists`` (p90 remaining hold) and ``clears_now``.
"""
from __future__ import annotations

import math
import zlib
from datetime import datetime

import numpy as np
import pandas as pd

from ..analysis.holds import terminals
from ..analysis.schedule_match import match_arrivals
from ..analysis.survival_hazard import (
    HOLD_LOGISTIC_COVARIATES,
    STALL_LOGISTIC_COVARIATES,
    DiscreteSurvivalHazardModel,
    is_valid_hazard_payload,
    prepare_station_hold_events,
    prepare_tunnel_stall_events,
    score_logistic_hazard,
)
from ..collect.dwells import HOLD_SEC
from ..sources.gtfs_static import NY_TZ

VERSION = 4
HORIZON_EDGES = [0, 120, 300, 600, 1200, 2400, 3600]     # the last bucket is open-ended
ELAPSED_GRID = [150, 240, 360, 600, 900, 1800]           # seconds already held
PRIOR_N = 20.0
MAX_K = 20
MIN_HEADWAY_SEC = 90.0
MIN_STOP_GAP_SEC = 30.0
SCENARIOS = ("baseline", "hold_persists", "clears_now")
PRIOR_HOLD = {"expected": 300.0, "p50": 180.0, "p90": 720.0, "clears_2min": 0.35}
WINSOR_REMAINING_SEC = 1800.0
MAX_HOLD_SEC = 3600.0            # anything over an hour is a layup or dropout artefact, not an in-service hold
MAX_P90_REMAINING_SEC = 2700.0   # cap p90 remaining hold below 1 h (never +110 min from terminal layups)
DEFAULT_BLEND_RHO = 0.85         # empirical correlation between feed and state ETA errors
BAND_NAMES = ["night", "am_peak", "midday", "pm_peak", "evening", "weekend_day", "weekend_night"]
MIN_BAND_N = 150
TIMETABLE_GRID_SEC = 30          # NYCT timetables run on half minutes; a tracked train's times are to the second
TIMETABLE_MIN_STOPS = 3          # this many remaining stop times on the grid (all of them, when fewer remain)


def band_of_hour(hour: int, weekday: int) -> int:
    """Time band index (see BAND_NAMES) for a local hour and weekday (Monday = 0); no holiday rule, the clients share it."""
    if weekday >= 5:
        return 5 if 7 <= hour <= 21 else 6
    if hour < 6:
        return 0
    if hour <= 9:
        return 1
    if hour <= 15:
        return 2
    if hour <= 19:
        return 3
    return 4


def band_at(ts: float) -> str:
    local = datetime.fromtimestamp(ts, NY_TZ)
    return BAND_NAMES[band_of_hour(local.hour, local.weekday())]


def prior_spread(h: float) -> tuple[float, float]:
    """Default p10/p90 of the feed's ETA error (seconds) at horizon h: widens with lead time."""
    return (-45.0 - 0.05 * h, 60.0 + 0.15 * h)


def horizon_index(h: float) -> int:
    for i in range(len(HORIZON_EDGES) - 1):
        if HORIZON_EDGES[i] <= h < HORIZON_EDGES[i + 1]:
            return i
    return 0 if h < 0 else len(HORIZON_EDGES) - 2


def _bucket_mid(i: int) -> float:
    lo = HORIZON_EDGES[i]
    hi = HORIZON_EDGES[i + 1] if i + 1 < len(HORIZON_EDGES) else lo + 1200
    return (lo + hi) / 2


def _prior_buckets() -> list[dict]:
    out = []
    for i in range(len(HORIZON_EDGES) - 1):
        p10, p90 = prior_spread(_bucket_mid(i))
        out.append({"n": 0, "bias": 0.0, "p10": round(p10, 1), "p90": round(p90, 1)})
    return out


def _shrink(g: pd.Series, prior: dict) -> dict:
    n = int(len(g))
    w = n / (n + PRIOR_N)
    if n == 0:
        return {"n": 0, "bias": prior["bias"], "p10": prior["p10"], "p90": prior["p90"]}
    bias = w * float(g.median()) + (1 - w) * prior["bias"]
    p10 = w * float(g.quantile(0.1)) + (1 - w) * prior["p10"]
    p90 = w * float(g.quantile(0.9)) + (1 - w) * prior["p90"]
    p10, p90 = min(p10, bias - 5.0), max(p90, bias + 5.0)
    return {"n": n, "bias": round(bias, 1), "p10": round(p10, 1), "p90": round(p90, 1)}


def on_timetable_grid(ts) -> bool:
    """A feed time on the timetable's half-minute grid."""
    try:
        return float(ts) % TIMETABLE_GRID_SEC == 0
    except (TypeError, ValueError):
        return False


def is_timetable_trip(stop_times: list) -> bool:
    """The feed is playing the timetable for this trip: its remaining stop times all sit on the half-minute grid
    (TIMETABLE_MIN_STOPS of them, or every one when fewer remain, two at least). A tracked train's predictions are
    to the second, so three on the grid by chance is about one in 27,000. The clients port this rule."""
    ts = [t for t in stop_times if t is not None][:TIMETABLE_MIN_STOPS]
    return len(ts) >= 2 and all(on_timetable_grid(t) for t in ts)


def _calibration_tables(j: pd.DataFrame, min_route_n: int) -> tuple[list[dict], dict]:
    prior = _prior_buckets()
    all_ = [_shrink(j.loc[j["b"] == i, "err"], prior[i]) for i in range(len(prior))]
    by_route = {}
    for r, gr in j.groupby("route_id"):
        if len(gr) < min_route_n or not isinstance(r, str) or not r:
            continue
        by_route[r] = [_shrink(gr.loc[gr["b"] == i, "err"], all_[i]) for i in range(len(prior))]
    return all_, by_route


def _mark_timetable_samples(df: pd.DataFrame) -> pd.Series:
    """Identify ETA samples from trips where the feed is only playing the timetable, matching ``is_timetable_trip``.

    Within each ``(trip_key, at_stop)`` observation (or ``trip_key`` when ``at_stop`` is absent), require at least
    two distinct downstream stops and consecutive stop ETAs (first ``TIMETABLE_MIN_STOPS`` ordered by
    ``stops_ahead``/``eta_ts``) all sitting on the 30-second timetable grid—never a single-stop ``eta_ts % 30 == 0``
    coincidence on a tracked train.
    """
    if df.empty:
        return pd.Series(False, index=df.index)
    eta_vals = pd.to_numeric(df["eta_ts"], errors="coerce").to_numpy(dtype=float)
    finite = np.isfinite(eta_vals)
    rounded = np.rint(np.where(finite, eta_vals, 0.0)).astype(np.int64)
    on_grid = pd.Series(finite & ((rounded % TIMETABLE_GRID_SEC) == 0), index=df.index)
    is_tt = pd.Series(False, index=df.index)
    gcols = ["trip_key", "at_stop"] if "at_stop" in df.columns and df["at_stop"].notna().any() else ["trip_key"]
    order_col = "stops_ahead" if "stops_ahead" in df.columns and df["stops_ahead"].notna().any() else "eta_ts"
    gkey = gcols if len(gcols) > 1 else gcols[0]
    # Only groups that have >= 2 on-grid rows can possibly satisfy is_timetable_trip
    cand_counts = df.loc[on_grid].groupby(gkey, sort=False).size()
    cand_keys = set(cand_counts[cand_counts >= 2].index)
    if not cand_keys:
        return is_tt
    if len(gcols) == 1:
        sub = df.loc[df[gcols[0]].isin(cand_keys)]
    else:
        sub = df.loc[pd.MultiIndex.from_frame(df[gcols]).isin(cand_keys)]
    for _, g in sub.groupby(gkey, sort=False):
        if "stop_id" in g.columns and g["stop_id"].nunique() < 2:
            continue
        gs = g.sort_values([order_col, "eta_ts"] if order_col != "eta_ts" else ["eta_ts"])
        if "stop_id" in gs.columns:
            # First prediction per distinct downstream stop (in approach order)
            per_stop = gs.drop_duplicates("stop_id", keep="first")["eta_ts"].tolist()
        else:
            per_stop = gs["eta_ts"].tolist()
        if is_timetable_trip(per_stop):
            is_tt.loc[g.index] = on_grid.loc[g.index]
    return is_tt


def fit_eta_calibration(eta_samples: pd.DataFrame | None, arrivals: pd.DataFrame | None, min_route_n: int = 30) -> dict:
    """Feed ETA error by route × horizon bucket; samples from trips whose consecutive stop ETAs sit on the
    timetable grid (the feed playing the timetable for a trip it does not track yet) get their own table
    (``timetable``), shrunk toward the tracked one."""
    out = {"horizons": list(HORIZON_EDGES), "n": 0, "all": _prior_buckets(), "by_route": {},
           "timetable": {"n": 0, "all": _prior_buckets(), "by_route": {}}}
    if eta_samples is None or eta_samples.empty or arrivals is None or arrivals.empty:
        return out
    arr = arrivals[["trip_key", "stop_id", "arrival_ts"]].drop_duplicates(["trip_key", "stop_id"])
    j = eta_samples.merge(arr, on=["trip_key", "stop_id"])
    if j.empty:
        return out
    j = j.assign(err=j["arrival_ts"] - j["eta_ts"], h=j["eta_ts"] - j["at_ts"])
    j = j[(j["err"].abs() < 3600) & (j["h"] >= -60) & (j["h"] < 7200)]
    if j.empty:
        return out
    j = j.assign(b=j["h"].map(horizon_index), grid=_mark_timetable_samples(j))
    tracked, timetable = j[~j["grid"]], j[j["grid"]]
    out["n"] = int(len(tracked))
    if len(tracked):
        out["all"], out["by_route"] = _calibration_tables(tracked, min_route_n)
    out["timetable"]["n"] = int(len(timetable))
    if len(timetable):
        # shrink the timetable table toward the tracked one where it is thin, not toward the bare prior
        prior = out["all"]
        out["timetable"]["all"] = [_shrink(timetable.loc[timetable["b"] == i, "err"], prior[i]) for i in range(len(prior))]
        out["timetable"]["by_route"] = {r: [_shrink(gr.loc[gr["b"] == i, "err"], out["timetable"]["all"][i]) for i in range(len(prior))]
                                        for r, gr in timetable.groupby("route_id") if isinstance(r, str) and r and len(gr) >= min_route_n}
    return out


def _all_trip_terminal_pairs(static, routes) -> set[tuple[str, str]]:
    """Every (route_id, stop_id) that is an origin or destination terminal of any scheduled trip on ``routes``
    (including short-turn and branch terminals in ``static.stop_times``, plus canonical sequence endpoints)."""
    pairs: set[tuple[str, str]] = set()
    if static is None:
        return pairs
    route_set = {str(r) for r in routes if pd.notna(r)}
    for r in route_set:
        for sid in terminals(static, [r]):
            pairs.add((r, sid))
    st = getattr(static, "stop_times", None)
    tr = getattr(static, "trips", None)
    if st is not None and not st.empty and tr is not None and not tr.empty and {"trip_id", "stop_id", "stop_sequence"} <= set(st.columns):
        t_sub = tr[tr["route_id"].astype(str).isin(route_set)][["trip_id", "route_id"]] if route_set else tr[["trip_id", "route_id"]]
        if not t_sub.empty:
            t_route = dict(zip(t_sub["trip_id"], t_sub["route_id"].astype(str)))
            st_sub = st[st["trip_id"].isin(t_route)][["trip_id", "stop_sequence", "stop_id"]].sort_values(["trip_id", "stop_sequence"])
            if not st_sub.empty:
                ends = st_sub.groupby("trip_id", sort=False)["stop_id"].agg(["first", "last"])
                for tid, first_s, last_s in zip(ends.index, ends["first"], ends["last"]):
                    r = t_route[tid]
                    pairs.add((r, str(first_s)))
                    pairs.add((r, str(last_s)))
    return pairs


def _km_remaining_stats(rem: np.ndarray, cens: np.ndarray, winsor_sec: float = WINSOR_REMAINING_SEC,
                        max_p90_sec: float = MAX_P90_REMAINING_SEC) -> tuple[float, float, float, float]:
    """Kaplan-Meier restricted mean, p50, p90, and P(R <= 120s) on conditional remaining hold times ``rem``."""
    n = len(rem)
    if n == 0:
        return 0.0, 0.0, 0.0, 0.0
    ev_times = np.unique(rem[~cens]) if (~cens).any() else np.array([], dtype=float)
    s = 1.0
    ts = [0.0]
    sv = [1.0]
    for t in ev_times:
        at_risk = int(np.sum(rem >= t))
        events = int(np.sum((rem == t) & (~cens)))
        if at_risk > 0 and events > 0:
            s *= 1.0 - events / at_risk
            ts.append(float(t))
            sv.append(float(max(0.0, min(1.0, s))))
    # Restricted mean survival time up to winsor_sec (exact winsorized mean when uncensored)
    rmst = 0.0
    prev_t, prev_s = 0.0, 1.0
    for t, cur_s in zip(ts[1:], sv[1:]):
        if t >= winsor_sec:
            rmst += prev_s * (winsor_sec - prev_t)
            prev_t = winsor_sec
            break
        rmst += prev_s * (t - prev_t)
        prev_t, prev_s = t, cur_s
    if prev_t < winsor_sec:
        rmst += prev_s * (winsor_sec - prev_t)
    # P(R <= 120s) = 1 - S(120)
    s_120 = 1.0
    for t, cur_s in zip(ts[1:], sv[1:]):
        if t <= 120.0:
            s_120 = cur_s
        else:
            break
    clears_2min = float(max(0.0, min(1.0, 1.0 - s_120)))

    def _km_quantile(q: float, cap: float) -> float:
        target = 1.0 - q
        for t, cur_s in zip(ts[1:], sv[1:]):
            if cur_s <= target + 1e-12:
                return float(min(cap, t))
        return float(min(cap, float(np.max(rem))))

    p50 = _km_quantile(0.5, winsor_sec)
    p90 = max(p50, _km_quantile(0.9, max_p90_sec))
    return float(min(winsor_sec, rmst)), p50, p90, clears_2min


def fit_hold_survival(holds: pd.DataFrame | None, static=None, hold_sec: float = HOLD_SEC) -> dict:
    """Remaining hold given the time already held, from the hold log (all trip origin/destination stops, single-poll
    glitches and >1 h layups excluded; Kaplan-Meier survival estimation with right-censoring awareness)."""
    out = {"elapsed": list(ELAPSED_GRID), "n": [], "expected": [], "p50": [], "p90": [], "clears_2min": [], "n_holds": 0}
    d = np.array([], dtype=float)
    cens = np.array([], dtype=bool)
    if holds is not None and not holds.empty and "dwell_sec" in holds:
        h = holds.copy()
        h["dwell_sec"] = pd.to_numeric(h["dwell_sec"], errors="coerce")
        h = h[h["dwell_sec"].notna() & (h["dwell_sec"] >= hold_sec) & (h["dwell_sec"] > 0) & (h["dwell_sec"] <= MAX_HOLD_SEC)]
        if "polls" in h.columns:
            polls = pd.to_numeric(h["polls"], errors="coerce")
            h = h[polls.isna() | (polls > 1)]
        if static is not None and not h.empty and "route_id" in h and "stop_id" in h:
            routes_u = h["route_id"].dropna().unique()
            if callable(static):
                term_pairs: set[tuple[str, str]] = set()
                seen_ids: set[int] = set()
                hold_dates = set()
                if "stopped_from_ts" in h.columns:
                    for ts_v in pd.to_numeric(h["stopped_from_ts"], errors="coerce").dropna().tolist():
                        hold_dates.add(datetime.fromtimestamp(float(ts_v), NY_TZ).date())
                if not hold_dates:
                    hold_dates.add(datetime.now(NY_TZ).date())
                for d_h in sorted(hold_dates):
                    st_d = static(d_h)
                    if st_d is not None and id(st_d) not in seen_ids:
                        seen_ids.add(id(st_d))
                        term_pairs |= _all_trip_terminal_pairs(st_d, routes_u)
            else:
                term_pairs = _all_trip_terminal_pairs(static, routes_u)
            if term_pairs:
                keep = [(str(r), str(s)) not in term_pairs for r, s in zip(h["route_id"], h["stop_id"])]
                h = h[keep]
        if not h.empty:
            d = h["dwell_sec"].to_numpy(dtype=float)
            if "censored" in h.columns:
                cens = h["censored"].fillna(False).astype(bool).to_numpy(dtype=bool)
            else:
                cens = np.zeros(len(d), dtype=bool)
    out["n_holds"] = int(len(d))
    for e in ELAPSED_GRID:
        mask = d >= e if len(d) else np.array([], dtype=bool)
        n = int(mask.sum()) if len(d) else 0
        w = n / (n + PRIOR_N)
        if n > 0:
            mean, p50, p90, clears = _km_remaining_stats(d[mask] - e, cens[mask])
        else:
            mean = p50 = p90 = clears = 0.0
        exp_val = round(min(WINSOR_REMAINING_SEC, w * mean + (1 - w) * PRIOR_HOLD["expected"]), 1)
        p50_val = round(min(WINSOR_REMAINING_SEC, w * p50 + (1 - w) * PRIOR_HOLD["p50"]), 1)
        p90_val = round(min(MAX_P90_REMAINING_SEC, max(p50_val, w * p90 + (1 - w) * PRIOR_HOLD["p90"])), 1)
        out["n"].append(n)
        out["expected"].append(exp_val)
        out["p50"].append(p50_val)
        out["p90"].append(p90_val)
        out["clears_2min"].append(round(w * clears + (1 - w) * PRIOR_HOLD["clears_2min"], 3))
    return out


def remaining_hold(survival: dict | None, elapsed: float) -> dict:
    """Expected / p50 / p90 remaining hold for a train held ``elapsed`` seconds (linear between grid points)."""
    if not survival or not survival.get("elapsed"):
        return {"expected": PRIOR_HOLD["expected"], "p50": PRIOR_HOLD["p50"], "p90": PRIOR_HOLD["p90"], "clears_2min": PRIOR_HOLD["clears_2min"]}
    grid = survival["elapsed"]
    keys = ("expected", "p50", "p90", "clears_2min")
    if elapsed <= grid[0]:
        return {k: survival[k][0] for k in keys}
    if elapsed >= grid[-1]:
        return {k: survival[k][-1] for k in keys}
    for i in range(len(grid) - 1):
        if grid[i] <= elapsed < grid[i + 1]:
            f = (elapsed - grid[i]) / (grid[i + 1] - grid[i])
            return {k: survival[k][i] + f * (survival[k][i + 1] - survival[k][i]) for k in keys}
    return {k: survival[k][-1] for k in keys}


def fit_hold_hazard(
    holds: pd.DataFrame | None,
    static=None,
    *,
    stations=None,
    alerts: pd.DataFrame | None = None,
    weather_hourly: pd.DataFrame | None = None,
    hold_sec: float = HOLD_SEC,
    bin_sec: float = 60.0,
    n_bins: int = 60,
    l2_reg: float = 2.0,
    min_events: int = 30,
) -> dict | None:
    """Fit compact covariate-conditioned discrete-time logistic hazard on station holds (< 15 KB JSON).

    Applies identical terminal exclusion, single-poll glitch filtering, and >1 h layup exclusion as
    :func:`fit_hold_survival`, with exact left-truncation at ``hold_sec`` and right-censoring support.
    Returns ``None`` when fewer than ``min_events`` clean interior holds are available.
    """
    if holds is None or holds.empty or "dwell_sec" not in holds:
        return None
    h = holds.copy()
    h["dwell_sec"] = pd.to_numeric(h["dwell_sec"], errors="coerce")
    h = h[h["dwell_sec"].notna() & (h["dwell_sec"] >= hold_sec) & (h["dwell_sec"] > 0) & (h["dwell_sec"] <= MAX_HOLD_SEC)]
    if "polls" in h.columns:
        polls = pd.to_numeric(h["polls"], errors="coerce")
        h = h[polls.isna() | (polls > 1)]
    if h.empty:
        return None
    if static is not None and "route_id" in h and "stop_id" in h:
        routes_u = h["route_id"].dropna().unique()
        if callable(static):
            term_pairs: set[tuple[str, str]] = set()
            seen_ids: set[int] = set()
            hold_dates = set()
            if "stopped_from_ts" in h.columns:
                for ts_v in pd.to_numeric(h["stopped_from_ts"], errors="coerce").dropna().tolist():
                    hold_dates.add(datetime.fromtimestamp(float(ts_v), NY_TZ).date())
            if not hold_dates:
                hold_dates.add(datetime.now(NY_TZ).date())
            for d_h in sorted(hold_dates):
                st_d = static(d_h)
                if st_d is not None and id(st_d) not in seen_ids:
                    seen_ids.add(id(st_d))
                    term_pairs |= _all_trip_terminal_pairs(st_d, routes_u)
        else:
            term_pairs = _all_trip_terminal_pairs(static, routes_u)
        if term_pairs:
            keep = [(str(r), str(s)) not in term_pairs for r, s in zip(h["route_id"], h["stop_id"])]
            h = h[keep]
    if len(h) < min_events:
        return None
    ev = prepare_station_hold_events(
        h, static=None, stations=stations, weather_hourly=weather_hourly, alerts=alerts,
        min_hold_sec=hold_sec, max_horizon_sec=bin_sec * n_bins,
    )
    if len(ev) < min_events or int(ev["event"].sum()) < 5:
        return None
    usable_covs = [c for c in HOLD_LOGISTIC_COVARIATES if c in ev.columns and ev[c].nunique(dropna=True) >= 2]
    mdl = DiscreteSurvivalHazardModel(
        bin_sec=bin_sec, n_bins=n_bins, backend="logistic", covariates=usable_covs, l2_reg=l2_reg,
    ).fit(ev)
    return mdl.to_dict() if mdl.ready else None


def fit_stall_hazard(
    feature_k1_df: pd.DataFrame | None,
    *,
    stall_threshold_sec: float = 120.0,
    bin_sec: float = 60.0,
    n_bins: int = 60,
    l2_reg: float = 2.0,
    min_events: int = 30,
) -> dict | None:
    """Fit compact covariate-conditioned discrete-time logistic hazard on tunnel stalls (``k=1`` excess)."""
    ev = prepare_tunnel_stall_events(feature_k1_df, stall_threshold_sec=stall_threshold_sec, max_horizon_sec=bin_sec * n_bins)
    if len(ev) < min_events or int(ev["event"].sum()) < 5:
        return None
    usable_covs = [c for c in STALL_LOGISTIC_COVARIATES if c in ev.columns and ev[c].nunique(dropna=True) >= 2]
    mdl = DiscreteSurvivalHazardModel(
        bin_sec=bin_sec, n_bins=n_bins, backend="logistic", covariates=usable_covs, l2_reg=l2_reg,
    ).fit(ev)
    return mdl.to_dict() if mdl.ready else None


def remaining_hold_hazard(
    model_or_hazard: dict | None,
    elapsed: float,
    *,
    covariates: dict | None = None,
    kind: str = "hold",
    fallback_survival: dict | None = None,
) -> dict:
    """Covariate-conditioned remaining hold/stall duration from compact logistic hazard weights,
    falling back cleanly to Kaplan-Meier :func:`remaining_hold` when weights or covariates are absent."""
    hazard_payload = None
    surv = fallback_survival
    if is_valid_hazard_payload(model_or_hazard):
        hazard_payload = model_or_hazard
    elif isinstance(model_or_hazard, dict):
        if kind == "stall":
            cand = model_or_hazard.get("stall_hazard")
            hazard_payload = cand if is_valid_hazard_payload(cand) else model_or_hazard.get("hold_hazard")
        else:
            hazard_payload = model_or_hazard.get("hold_hazard")
        if surv is None:
            surv = model_or_hazard.get("hold_survival")

    if is_valid_hazard_payload(hazard_payload) and isinstance(covariates, dict) and len(covariates) > 0:
        sc = score_logistic_hazard(
            hazard_payload,
            covariates,
            elapsed_sec=max(0.0, float(elapsed)),
            horizons_sec=(120.0,),
            max_expected_sec=WINSOR_REMAINING_SEC,
            max_p90_sec=MAX_P90_REMAINING_SEC,
        )
        p50_val = round(min(WINSOR_REMAINING_SEC, max(0.0, float(sc["p50_remaining_sec"]))), 1)
        p90_val = round(min(MAX_P90_REMAINING_SEC, max(p50_val, float(sc["p90_remaining_sec"]))), 1)
        exp_val = round(min(WINSOR_REMAINING_SEC, max(0.0, float(sc["expected_remaining_sec"]))), 1)
        return {
            "expected": exp_val,
            "p50": p50_val,
            "p90": p90_val,
            "clears_2min": round(max(0.0, min(1.0, float(sc["p_clear_120s"]))), 3),
        }
    return remaining_hold(surv, elapsed)


def _prior_resid(k: int) -> float:
    return 60.0 + 20.0 * k


def _match_for_model(arrivals: pd.DataFrame | None, static, max_rows: int = 200000) -> pd.DataFrame:
    if arrivals is None or arrivals.empty or static is None:
        return pd.DataFrame()
    a = arrivals.dropna(subset=["trip_key", "stop_id", "arrival_ts"]).sort_values("arrival_ts")
    if len(a) > max_rows:
        a = a.tail(max_rows)
    try:
        m = match_arrivals(a, static)
    except Exception:
        return pd.DataFrame()
    m = m[np.isfinite(m["lateness_sec"].astype(float))]
    return m[m["lateness_sec"].abs() < 1800]


def _robust_carry_fit(u: np.ndarray, d: np.ndarray) -> tuple[float, float, float, float, float]:
    """Huber-IRLS slope clamped to [0, 1.5], median-recentered intercept (p50), and asymmetric (p10_off, p90_off)
    plus robust residual spread."""
    if float(u.std()) <= 1e-6:
        slope = 1.0
    else:
        slope = 1.0
        intercept = float(np.median(d - u))
        r = d - (slope * u + intercept)
        scale = max(30.0, 1.4826 * float(np.median(np.abs(r - np.median(r)))))
        cutoff = 1.345 * scale
        for _ in range(10):
            ar = np.abs(r)
            wt = np.where(ar <= cutoff, 1.0, cutoff / np.maximum(ar, 1e-9))
            w_sum = float(wt.sum())
            if w_sum <= 0:
                break
            u_bar = float(np.dot(wt, u) / w_sum)
            d_bar = float(np.dot(wt, d) / w_sum)
            du = u - u_bar
            denom = float(np.dot(wt, du * du))
            if denom <= 1e-6:
                slope = 1.0
                break
            new_slope = float(np.dot(wt, du * (d - d_bar)) / denom)
            new_intercept = d_bar - new_slope * u_bar
            r = d - (new_slope * u + new_intercept)
            if abs(new_slope - slope) < 1e-4:
                slope = new_slope
                break
            slope = new_slope
    slope = float(min(max(slope, 0.0), 1.5))
    # Always re-center intercept on the clamped slope so the median residual is 0 (p50 alignment, zero clamp bias)
    intercept = float(np.median(d - slope * u))
    resid = d - (slope * u + intercept)
    p10_off = float(np.quantile(resid, 0.1))
    p90_off = float(np.quantile(resid, 0.9))
    resid_std = max(15.0, (p90_off - p10_off) / 2.56)
    return slope, intercept, resid_std, p10_off, p90_off


def fit_lateness_carry(arrivals: pd.DataFrame | None, static, max_rows: int = 200000, max_k: int = MAX_K,
                       min_route_n: int = 200, _matched: pd.DataFrame | None = None) -> dict:
    """Lateness k stops ahead as a robust function of lateness now, per route and time band (shrunk toward
    carry-through). Subsamples at most one pair per (trip_key, k) deterministically so PRIOR_N reflects
    independent trips, uses Huber-IRLS + median recentering, and exports asymmetric (p10_off, p90_off)."""
    prior_res = [_prior_resid(k) for k in range(1, max_k + 1)]
    prior = {"slope": [1.0] * max_k, "intercept": [0.0] * max_k, "resid_std": prior_res,
             "p10_off": [round(-1.28 * r, 1) for r in prior_res], "p90_off": [round(1.28 * r, 1) for r in prior_res],
             "n": [0] * max_k}
    out = {"max_k": max_k, "all": prior, "by_route": {}, "by_band": {}, "by_route_band": {}, "n": 0}
    m = _matched if _matched is not None else _match_for_model(arrivals, static, max_rows)
    if m.empty:
        return out
    seq_cache: dict[tuple[int, str, str], dict[str, int]] = {}
    sd_static_cache: dict = {}
    static_is_callable = callable(static)

    def seq_index(route: str, direction: str, sd=None) -> dict[str, int]:
        st = static
        if static_is_callable:
            if sd not in sd_static_cache:
                sd_static_cache[sd] = static(sd) if sd is not None else None
            st = sd_static_cache[sd]
        if st is None:
            return {}
        key = (id(st), route, direction)
        if key not in seq_cache:
            try:
                seq_cache[key] = {s: i for i, s in enumerate(st.canonical_stop_sequence(route, direction))}
            except Exception:
                seq_cache[key] = {}
        return seq_cache[key]

    pairs: dict[str, dict[int, list[tuple[float, float]]]] = {}
    pairs_band: dict[tuple[str, str], dict[int, list[tuple[float, float]]]] = {}
    has_sd = "service_date" in m.columns
    for (tk, route, direction), g in m.groupby(["trip_key", "route_id", "direction"], sort=False):
        if not isinstance(route, str) or len(g) < 2:
            continue
        g = g.sort_values("arrival_ts")
        sd = g["service_date"].iloc[0] if has_sd else datetime.fromtimestamp(float(g["arrival_ts"].iloc[0]), NY_TZ).date()
        idx = seq_index(route, str(direction or "N"), sd)
        pos = [idx.get(s) for s in g["stop_id"]]
        lat = g["lateness_sec"].astype(float).tolist()
        ts = g["arrival_ts"].astype(float).tolist()
        if any(p is None for p in pos):
            pos = list(range(len(lat)))
        # Collect candidate pairs per k for this trip, then deterministically pick at most one pair per (trip_key, k)
        trip_k: dict[int, list[tuple[float, float, float]]] = {}
        for i in range(len(lat)):
            for j in range(i + 1, len(lat)):
                k = pos[j] - pos[i]
                if k < 1:
                    continue
                if k > max_k:
                    break
                trip_k.setdefault(k, []).append((lat[i], lat[j], ts[i]))
        bucket = pairs.setdefault(route, {})
        tk_str = str(tk)
        for k, cands in trip_k.items():
            pick = zlib.crc32(f"{tk_str}|{k}".encode("utf-8")) % len(cands)
            u_val, d_val, t_val = cands[pick]
            bucket.setdefault(k, []).append((u_val, d_val))
            band = band_at(t_val)
            pairs_band.setdefault((route, band), {}).setdefault(k, []).append((u_val, d_val))

    def fit(rows: dict[int, list[tuple[float, float]]], base: dict) -> dict:
        res = {"slope": [], "intercept": [], "resid_std": [], "p10_off": [], "p90_off": [], "n": []}
        for k in range(1, max_k + 1):
            pts = rows.get(k, [])
            n = len(pts)
            w = n / (n + PRIOR_N)
            b_slope, b_int, b_res = base["slope"][k - 1], base["intercept"][k - 1], base["resid_std"][k - 1]
            b_p10 = base["p10_off"][k - 1] if "p10_off" in base else -1.28 * b_res
            b_p90 = base["p90_off"][k - 1] if "p90_off" in base else 1.28 * b_res
            if n >= 3:
                u = np.array([p[0] for p in pts], dtype=float)
                d = np.array([p[1] for p in pts], dtype=float)
                slope, intercept, resid, p10_off, p90_off = _robust_carry_fit(u, d)
            else:
                slope, intercept, resid, p10_off, p90_off = b_slope, b_int, b_res, b_p10, b_p90
            s_out = round(w * slope + (1 - w) * b_slope, 3)
            i_out = round(w * float(intercept) + (1 - w) * b_int, 1)
            p10_out = round(min(-10.0, w * p10_off + (1 - w) * b_p10), 1)
            p90_out = round(max(10.0, w * p90_off + (1 - w) * b_p90), 1)
            r_out = round(max(15.0, (p90_out - p10_out) / 2.56), 1)
            res["slope"].append(s_out)
            res["intercept"].append(i_out)
            res["resid_std"].append(r_out)
            res["p10_off"].append(p10_out)
            res["p90_off"].append(p90_out)
            res["n"].append(int(n))
        return res

    all_rows: dict[int, list[tuple[float, float]]] = {}
    for rows in pairs.values():
        for k, pts in rows.items():
            all_rows.setdefault(k, []).extend(pts)
    out["n"] = int(sum(len(v) for v in all_rows.values()))
    out["all"] = fit(all_rows, prior)
    for route, rows in pairs.items():
        if sum(len(v) for v in rows.values()) >= min_route_n:
            out["by_route"][route] = fit(rows, out["all"])
    # time bands: all routes per band (prior: all), then route × band (prior: the route's own table)
    band_rows: dict[str, dict[int, list[tuple[float, float]]]] = {}
    for (route, band), rows in pairs_band.items():
        for k, pts in rows.items():
            band_rows.setdefault(band, {}).setdefault(k, []).extend(pts)
    out["by_band"] = {band: fit(rows, out["all"]) for band, rows in band_rows.items() if sum(len(v) for v in rows.values()) >= min_route_n}
    out["by_route_band"] = {}
    for (route, band), rows in pairs_band.items():
        if sum(len(v) for v in rows.values()) >= MIN_BAND_N and route in out["by_route"]:
            out["by_route_band"].setdefault(route, {})[band] = fit(rows, out["by_route"][route])
    return out


def fit_segment_profiles(arrivals: pd.DataFrame | None, static, max_rows: int = 200000, min_seg_n: int = 10,
                         min_band_n: int = 10, _matched: pd.DataFrame | None = None) -> dict:
    """Tier 1 elementary k=1 segment excess profiles: shrunk median excess per ``(route, from>to, band)`` centered
    against the route/band's baseline 1-stop drift so summing across ``next_idx..idx`` captures stop-specific
    bottlenecks and padded recovery segments without double-counting ``lateness_carry.intercept``."""
    out: dict = {"n": 0, "by_route": {}, "by_route_band": {}}
    m = _matched if _matched is not None else _match_for_model(arrivals, static, max_rows)
    if m.empty:
        return out
    seq_cache: dict[tuple[int, str, str], dict[str, int]] = {}
    sd_static_cache: dict = {}
    static_is_callable = callable(static)

    def seq_index(route: str, direction: str, sd=None) -> dict[str, int]:
        st = static
        if static_is_callable:
            if sd not in sd_static_cache:
                sd_static_cache[sd] = static(sd) if sd is not None else None
            st = sd_static_cache[sd]
        if st is None:
            return {}
        key = (id(st), route, direction)
        if key not in seq_cache:
            try:
                seq_cache[key] = {s: i for i, s in enumerate(st.canonical_stop_sequence(route, direction))}
            except Exception:
                seq_cache[key] = {}
        return seq_cache[key]

    by_r: dict[str, dict[str, list[float]]] = {}
    by_rb: dict[tuple[str, str], dict[str, list[float]]] = {}
    all_r: dict[str, list[float]] = {}
    all_rb: dict[tuple[str, str], list[float]] = {}
    n_obs = 0
    has_sd = "service_date" in m.columns
    for (_, route, direction), g in m.groupby(["trip_key", "route_id", "direction"], sort=False):
        if not isinstance(route, str) or len(g) < 2:
            continue
        g = g.sort_values("arrival_ts")
        sd = g["service_date"].iloc[0] if has_sd else datetime.fromtimestamp(float(g["arrival_ts"].iloc[0]), NY_TZ).date()
        idx = seq_index(route, str(direction or "N"), sd)
        if not idx:
            continue
        stops = g["stop_id"].astype(str).tolist()
        pos = [idx.get(s) for s in stops]
        lat = g["lateness_sec"].astype(float).tolist()
        ts = g["arrival_ts"].astype(float).tolist()
        r_map = by_r.setdefault(route, {})
        r_all = all_r.setdefault(route, [])
        for i in range(len(stops) - 1):
            p0, p1 = pos[i], pos[i + 1]
            if p0 is None or p1 is None or p1 != p0 + 1:
                continue
            delta = lat[i + 1] - lat[i]
            if abs(delta) >= 1800:
                continue
            seg_key = f"{stops[i]}>{stops[i + 1]}"
            r_map.setdefault(seg_key, []).append(delta)
            r_all.append(delta)
            band = band_at(ts[i])
            by_rb.setdefault((route, band), {}).setdefault(seg_key, []).append(delta)
            all_rb.setdefault((route, band), []).append(delta)
            n_obs += 1
    out["n"] = int(n_obs)
    for route, segs in by_r.items():
        base_r = float(np.median(all_r[route])) if all_r.get(route) else 0.0
        kept: dict[str, float] = {}
        for sk, vals in segs.items():
            if len(vals) < min_seg_n:
                continue
            w = len(vals) / (len(vals) + PRIOR_N)
            val = round(float(np.clip(w * (float(np.median(vals)) - base_r), -180.0, 300.0)), 1)
            if abs(val) >= 2.0:
                kept[sk] = val
        if kept:
            out["by_route"][route] = kept
    for (route, band), segs in by_rb.items():
        base_rb = float(np.median(all_rb[(route, band)])) if all_rb.get((route, band)) else 0.0
        parent_map = out["by_route"].get(route, {})
        kept = {}
        for sk, vals in segs.items():
            if len(vals) < min_band_n:
                continue
            w = len(vals) / (len(vals) + PRIOR_N)
            parent_val = parent_map.get(sk, 0.0)
            raw_off = float(np.median(vals)) - base_rb
            val = round(float(np.clip(w * raw_off + (1.0 - w) * parent_val, -180.0, 300.0)), 1)
            if abs(val) >= 2.0 and abs(val - parent_val) >= 1.5:
                kept[sk] = val
        if kept:
            out["by_route_band"].setdefault(route, {})[band] = kept
    return out


def fit_client_model(eta_samples, arrivals, holds, static, now_iso: str | None = None, *,
                     stations=None, alerts: pd.DataFrame | None = None,
                     weather_hourly: pd.DataFrame | None = None,
                     stall_k1: pd.DataFrame | None = None) -> dict:
    matched = _match_for_model(arrivals, static)
    out = {"version": VERSION, "generated_at": now_iso, "eta_calibration": fit_eta_calibration(eta_samples, arrivals),
           "hold_survival": fit_hold_survival(holds, static), "lateness_carry": fit_lateness_carry(arrivals, static, _matched=matched),
           "segment_excess": fit_segment_profiles(arrivals, static, _matched=matched),
           "blend_rho": DEFAULT_BLEND_RHO,
           "constants": {"min_headway_sec": MIN_HEADWAY_SEC, "min_stop_gap_sec": MIN_STOP_GAP_SEC, "hold_sec": HOLD_SEC, "max_k": MAX_K,
                         "blend_rho": DEFAULT_BLEND_RHO}}
    hold_hz = fit_hold_hazard(holds, static, stations=stations, alerts=alerts, weather_hourly=weather_hourly)
    if hold_hz is not None:
        out["hold_hazard"] = hold_hz
    stall_hz = fit_stall_hazard(stall_k1) if stall_k1 is not None else None
    if stall_hz is not None:
        out["stall_hazard"] = stall_hz
    return out


# ---------------------------------------------------------------- reference predictor

def calibration_at(model: dict, route: str, horizon_sec: float, timetable: bool = False) -> dict:
    """The feed's ETA error at this horizon for the route; ``timetable``: for a trip the feed only plays the
    timetable for (``is_timetable_trip``), from its own table when the model has one."""
    cal = (model or {}).get("eta_calibration") or {}
    if timetable and (cal.get("timetable") or {}).get("all"):
        cal = cal["timetable"]
    i = horizon_index(horizon_sec)
    table = (cal.get("by_route") or {}).get(route) or cal.get("all")
    if table and i < len(table):
        return table[i]
    p10, p90 = prior_spread(max(0.0, horizon_sec))
    return {"n": 0, "bias": 0.0, "p10": p10, "p90": p90}


def carry_at(model: dict, route: str, k: int, band: str | None = None) -> dict | None:
    """Lateness-carry coefficients for k stops ahead: route × band, else route, else band, else all routes."""
    lc = (model or {}).get("lateness_carry") or {}
    table = None
    if band:
        table = ((lc.get("by_route_band") or {}).get(route) or {}).get(band)
    if table is None:
        table = (lc.get("by_route") or {}).get(route)
    if table is None and band:
        table = (lc.get("by_band") or {}).get(band)
    if table is None:
        table = lc.get("all")
    if not table or k < 1 or k > len(table.get("slope", [])):
        return None
    rstd = float(table["resid_std"][k - 1])
    p10_arr = table.get("p10_off")
    p90_arr = table.get("p90_off")
    p10_off = float(p10_arr[k - 1]) if p10_arr and k <= len(p10_arr) and p10_arr[k - 1] is not None else -1.28 * rstd
    p90_off = float(p90_arr[k - 1]) if p90_arr and k <= len(p90_arr) and p90_arr[k - 1] is not None else 1.28 * rstd
    return {"slope": table["slope"][k - 1], "intercept": table["intercept"][k - 1], "resid_std": rstd,
            "p10_off": p10_off, "p90_off": p90_off}


def segment_excess_at(model: dict | None, route: str, from_stop: str, to_stop: str, band: str | None = None) -> float:
    """Centered k=1 segment excess offset (seconds) for ``from_stop -> to_stop`` on ``route`` in ``band``, or 0.0."""
    seg = (model or {}).get("segment_excess") or {}
    if not seg:
        return 0.0
    sk = f"{from_stop}>{to_stop}"
    if band:
        v = ((seg.get("by_route_band") or {}).get(route) or {}).get(band, {}).get(sk)
        if v is not None:
            return float(v)
    v = ((seg.get("by_route") or {}).get(route) or {}).get(sk)
    return float(v) if v is not None else 0.0


def blend_rho_at(model: dict | None, k: int) -> float:
    """Empirical error correlation rho between feed and state estimates at horizon k (default 0.85)."""
    raw = (model or {}).get("blend_rho")
    if raw is None:
        raw = ((model or {}).get("constants") or {}).get("blend_rho")
    if isinstance(raw, (list, tuple)):
        if 1 <= k <= len(raw) and raw[k - 1] is not None:
            return float(min(max(float(raw[k - 1]), 0.0), 0.99))
        return DEFAULT_BLEND_RHO
    if isinstance(raw, (int, float)):
        return float(min(max(float(raw), 0.0), 0.99))
    return DEFAULT_BLEND_RHO


def _line_run_sec(line: dict | None, band: str | None) -> list:
    if not line:
        return []
    if band and line.get("run_sec_by_band"):
        b = line["run_sec_by_band"].get(band)
        if b:
            return b
    return line.get("run_sec") or []


def predict_train(train: dict, line: dict, model: dict, now: float, scenario: str = "baseline") -> dict:
    """Unconstrained projection of one train over its remaining stops.

    ``train``: {"trip_id", "route", "next_idx", "points": [[idx, feed_eta_ts], ...] (ascending idx),
    "lateness_sec", "effective_lateness_sec", "sched_ts" (schedule at next_idx) or None,
    "position": {"status", "since_sec", "holding", "stalled", "expected_run_sec"?} or None, "timetable": bool (optional)}.
    ``line``: {"stops", "run_sec", "run_sec_by_band"?}. A timetable trip (the feed is only playing the timetable for it)
    takes the timetable calibration and no lateness carry: its lateness is the timetable's, not the train's.
    """
    route = str(train.get("route") or "")
    pts = [(int(i), float(t)) for i, t in (train.get("points") or []) if t is not None]
    pts.sort()
    timetable = bool(train.get("timetable"))
    out = {"trip_id": train.get("trip_id"), "points": [], "hold_extra_sec": 0.0, "knock_on_sec": 0.0, "scenario": scenario}
    if not pts:
        return out
    next_idx = int(train.get("next_idx") if train.get("next_idx") is not None else pts[0][0])
    lat = train.get("lateness_sec")
    eff = train.get("effective_lateness_sec")
    if eff is None:
        eff = lat
    optimistic = max(0.0, float(eff) - float(lat)) if (eff is not None and lat is not None) and not timetable else 0.0
    band = band_at(now)
    run = _line_run_sec(line, band)
    stops = (line or {}).get("stops") or []
    pos = train.get("position") or {}
    # a timetable trip's position is the timetable's too: it neither holds nor stalls
    held = bool(pos.get("holding") or pos.get("stalled")) and not timetable
    extra = 0.0
    if held:
        elapsed = max(0.0, float(pos.get("since_sec") or 0.0))
        is_stall = bool(pos.get("stalled") and not pos.get("holding"))
        if is_stall:
            exp_run = pos.get("expected_run_sec")
            if exp_run is None and next_idx > 0 and next_idx - 1 < len(run) and run[next_idx - 1] is not None:
                exp_run = run[next_idx - 1]
            elapsed = max(0.0, elapsed - float(exp_run or 0.0))
        covs = train.get("covariates") or pos.get("covariates")
        rem = remaining_hold_hazard(model, elapsed, covariates=covs, kind="stall" if is_stall else "hold")
        extra = {"baseline": rem["expected"], "hold_persists": rem["p90"], "clears_now": 0.0}.get(scenario, rem["expected"])
    out["hold_extra_sec"] = extra
    sched_next = train.get("sched_ts")
    prev_t = None
    prev_lo = None
    prev_hi = None
    for idx, feed in pts:
        h = feed - now
        cal = calibration_at(model, route, h, timetable)
        bias_f = float(cal["bias"])
        p10_f = float(cal["p10"])
        p90_f = float(cal["p90"])
        eta_f = feed + bias_f + optimistic
        lo_off_f = p10_f - bias_f
        hi_off_f = p90_f - bias_f
        width_f = max(hi_off_f - lo_off_f, 1.0)
        sd_f = max(width_f / 2.56, 1.0)
        var_f = sd_f * sd_f
        eta, lo, hi, source = eta_f, feed + p10_f + optimistic, feed + p90_f + optimistic, "feed"
        k = idx - next_idx
        if sched_next is not None and eff is not None and k >= 1 and not timetable:
            run_sum, ok = 0.0, True
            for s in range(next_idx, idx):
                r = run[s] if s < len(run) else None
                if r is None:
                    ok = False
                    break
                run_sum += float(r)
            carry = carry_at(model, route, k, band)
            if ok and carry is not None:
                seg_sum = 0.0
                for s in range(next_idx, idx):
                    if s + 1 < len(stops):
                        seg_sum += segment_excess_at(model, route, stops[s], stops[s + 1], band)
                sched_d = float(sched_next) + run_sum
                eta_s = sched_d + float(carry["intercept"]) + float(carry["slope"]) * float(eff) + seg_sum
                sd_s = max(float(carry["resid_std"]), 1.0)
                var_s = sd_s * sd_s
                w = var_f / (var_f + var_s)               # weight on the state estimate
                eta = w * eta_s + (1.0 - w) * eta_f
                rho = blend_rho_at(model, k)
                var_b = w * w * var_s + (1.0 - w) * (1.0 - w) * var_f + 2.0 * w * (1.0 - w) * rho * sd_s * sd_f
                sd_b = math.sqrt(max(var_b, 1.0))
                width_b = 2.56 * sd_b
                lo_off_s = float(carry["p10_off"])
                hi_off_s = float(carry["p90_off"])
                lo_share_f = max(0.0, -lo_off_f) / max(hi_off_f - lo_off_f, 1e-6)
                lo_share_s = max(0.0, -lo_off_s) / max(hi_off_s - lo_off_s, 1e-6)
                lo_share = min(max(w * lo_share_s + (1.0 - w) * lo_share_f, 0.05), 0.95)
                lo = eta - lo_share * width_b
                hi = eta + (1.0 - lo_share) * width_b
                source = "blend"
        eta, lo, hi = eta + extra, lo + extra, hi + extra
        t = max(eta, now)
        if prev_t is not None and t < prev_t + MIN_STOP_GAP_SEC:
            t = prev_t + MIN_STOP_GAP_SEC
        shift = t - eta
        lo_t = max(now, min(t, lo + shift))
        hi_t = max(t, hi + shift)
        if prev_lo is not None:
            lo_t = max(lo_t, min(t, prev_lo))
        if prev_hi is not None:
            hi_t = max(hi_t, prev_hi)
        out["points"].append({"idx": idx, "feed_ts": feed, "eta_ts": t, "lo_ts": lo_t, "hi_ts": hi_t, "source": source})
        prev_t, prev_lo, prev_hi = t, lo_t, hi_t
    return out


def predict_line(trains: list[dict], line: dict, model: dict, now: float, scenario: str = "baseline",
                 min_headway_sec: float = MIN_HEADWAY_SEC, horizon_sec: float = 3600.0) -> dict:
    """All trains of one line direction, furthest along first, with the headway cascade applied."""
    order = sorted(trains, key=lambda t: (-(t.get("next_idx") if t.get("next_idx") is not None else 0), min((p[1] for p in t.get("points") or []), default=now)))
    projs = []
    last_at: dict[int, float] = {}
    for t in order:
        p = predict_train(t, line, model, now, scenario)
        shift, knock = 0.0, 0.0
        for pt in p["points"]:
            want = pt["eta_ts"] + shift
            ahead = last_at.get(pt["idx"])
            if ahead is not None and want < ahead + min_headway_sec:
                delta = ahead + min_headway_sec - want
                shift += delta
                knock += delta
                want = ahead + min_headway_sec
            pt["eta_ts"], pt["lo_ts"], pt["hi_ts"] = want, pt["lo_ts"] + shift, pt["hi_ts"] + shift
            last_at[pt["idx"]] = want
        p["knock_on_sec"] = knock
        p["points"] = [pt for pt in p["points"] if pt["eta_ts"] <= now + horizon_sec + 900]
        projs.append(p)
    stops = line.get("stops") or []
    per_stop, worst = [], None
    for i in range(len(stops)):
        arr = sorted(pt["eta_ts"] for p in projs for pt in p["points"] if pt["idx"] == i and pt["eta_ts"] <= now + horizon_sec)
        hws = [b - a for a, b in zip(arr[:-1], arr[1:])]
        gap = max(hws) if hws else None
        if gap and (worst is None or gap > worst["gap_sec"]):
            worst = {"gap_sec": gap, "idx": i, "at_ts": arr[hws.index(gap) + 1]}
        per_stop.append({"idx": i, "n_arrivals": len(arr), "next_ts": arr[0] if arr else None, "max_headway_sec": gap})
    return {"scenario": scenario, "now": now, "trains": projs, "per_stop": per_stop, "worst_gap": worst,
            "n_knock_on": sum(1 for p in projs if p["knock_on_sec"] >= 60), "knock_on_total_sec": sum(p["knock_on_sec"] for p in projs)}
