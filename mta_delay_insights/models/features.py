"""Training rows for the downstream arrival model.

One row per (trip, stop u, stop d) with d exactly ``k`` stops after ``u`` in the
trip's observed sequence. Everything in the row is strictly causal (known at the
moment the train serves ``u``, time ``t``):

* the train: route, direction, lateness at ``u``, how its lateness changed over
  the previous 1 and 3 stops (momentum), the scheduled run time ``u -> d``,
  ``sched_sec_per_stop``, ``log_sched_run``, whether it is on a different track
  than scheduled (``track_changed`` and modal-track ``reconstructed_track_changed``),
  where ``u`` sits on the line (index on the canonical stop sequence, stops left
  to the end, whether ``d`` is the last stop);
* the traffic ahead & behind: gap to the 1st and 2nd trains in front at ``u``,
  their latenesses and momentum, scheduled headway, ``headway_ratio``, and causal
  ``gap_behind_sec`` (observed follower headway at the most recent upstream stop
  whose follower already passed before ``t``);
* the segment right now: mean excess run time of the last three trains of the
  same ``(route_id, direction)`` that completed ``u -> d`` before ``t``, the last
  one's excess and staleness, ``downstream_recent_excess`` (sum of recent ``k=1``
  segment excesses across intermediate hops ``u -> d``), and ``dest_recent_lateness``
  (mean lateness at ``d`` strictly within ``[t - 900, t)``);
* the line right now: mean lateness of the route (same direction) over the last
  30 minutes, of the whole network over the last 15, and how many arrivals the
  route logged in the last 30 minutes (throughput);
* the feed's own forecast for ``d`` at that moment when an ETA sample exists
  (kept in the table for evaluation & fusion, excluded by default from the
  archive-trained state model via ``include_feed=False``);
* the calendar: hour (cyclic and plain), weekday, MTA service day type, time
  band, weekend / peak / holiday;
* the day's pattern: ``prof_seg_excess``, ``prof_route_lateness``, and
  ``sum_k1_prof`` (sum of elementary ``k=1`` shrunk segment profiles along ``u -> d``),
  fitted causally on the training span, plus alert-archive climatology;
* weather, alerts, and events from :mod:`.context`.

Target: ``delta_sec = lateness at d - lateness at u`` (the excess run time).
"""
from __future__ import annotations

from datetime import date
from typing import Callable

import numpy as np
import pandas as pd

from ..analysis.schedule_match import match_arrivals, service_date_of
from ..sources.gtfs_static import NY_TZ, StaticGTFS
from .context import FeatureContext, cached_context

# Dense horizon grid 1..20 (configurable e.g. 1..25) eliminates unseen-k sawtooth bias.
K_SET = tuple(range(1, 21))
GAP_BEHIND_MAX_LAGS = 8

CATEGORICAL = ["route_code", "direction_code", "cause_code"]
STATE = [
    "k", "sched_run_sec", "sched_sec_per_stop", "log_sched_run",
    "lateness_u", "mom1", "mom3",
    "gap_ahead_sec", "gap_behind_sec", "headway_ratio",
    "leader_lateness", "leader_same_route", "leader_mom1",
    "leader2_lateness", "gap_ahead_2",
    "sched_headway_sec",
    "seg_recent_excess", "seg_last_excess", "seg_staleness",
    "downstream_recent_excess", "dest_recent_lateness",
    "feed_excess", "track_changed", "reconstructed_track_changed",
    "pos_u", "stops_to_end", "d_is_last",
]
TIME = ["hour_sin", "hour_cos", "hour", "dow", "daytype", "band", "weekend", "peak", "holiday"]
PATTERNS = ["prof_seg_excess", "prof_route_lateness", "sum_k1_prof",
            "route_recent_lateness", "net_recent_lateness", "route_arrivals_30", "clim_rate"]
WEATHER = ["precip_mm", "heat", "temp_c", "precip_hr_mm", "precip_3h_mm", "snow_cm", "wind_kmh", "wcode_group", "nws_any", "nws_severe"]
EVENTS = ["alert_active", "planned_active", "alert_n", "alert_age_min", "net_alert_n", "venue_event_w", "street_event_w", "news_w"]
NUMERIC = STATE + TIME + PATTERNS + WEATHER + EVENTS
FEATURES = CATEGORICAL + NUMERIC
STATE_ONLY_FEATURES = [f for f in FEATURES if f != "feed_excess"]
PROFILE_FEATURES = ["prof_seg_excess", "prof_route_lateness", "sum_k1_prof"]

# Features computable on client devices / Cloudflare Worker (Tier 2 distilled GBDT).
CLIENT_FEATURES = [
    "route_code", "direction_code", "k", "sched_run_sec", "sched_sec_per_stop", "log_sched_run",
    "lateness_u", "pos_u", "stops_to_end", "d_is_last",
    "gap_ahead_sec", "headway_ratio", "leader_lateness", "leader_same_route", "sched_headway_sec",
    "route_recent_lateness", "hour_sin", "hour_cos", "daytype", "band",
    "sum_k1_prof", "seg_recent_excess", "feed_excess",
]

# the feature set the first deployed model used (for like-for-like comparisons)
LEGACY_FEATURES = CATEGORICAL + ["k", "sched_run_sec", "lateness_u", "mom1", "mom3", "gap_ahead_sec", "leader_lateness", "leader_same_route",
                                 "sched_headway_sec", "seg_recent_excess", "dest_recent_lateness", "feed_excess", "track_changed",
                                 "hour_sin", "hour_cos", "weekend", "peak", "alert_active", "planned_active",
                                 "precip_mm", "heat", "holiday", "venue_event_w", "street_event_w", "news_w", "nws_any", "nws_severe", "clim_rate"]
GROUPS = {"state": ["route_code", "direction_code"] + STATE, "time": TIME, "patterns": PATTERNS, "weather": WEATHER, "events": ["cause_code"] + EVENTS}
ROUTES = ["1", "2", "3", "4", "5", "6", "6X", "7", "7X", "A", "B", "C", "D", "E", "F", "FX", "G", "J", "L", "M", "N", "Q", "R", "S", "SI", "W", "Z", "FS", "GS", "H", "SS"]
ROUTE_CODE = {r: i for i, r in enumerate(ROUTES)}
PEAK_HOURS = {7, 8, 9, 16, 17, 18, 19}
KEY_COLUMNS = ["trip_key", "route_id", "direction", "u", "d", "t", "t_d", "sched_d", "source", "delta_sec"]

StaticProvider = StaticGTFS | Callable[[date], StaticGTFS | None]


def model_features(include_feed: bool = False) -> list[str]:
    """Default feature list for ArrivalModel: excludes 99%-NaN ``feed_excess`` unless ``include_feed=True``."""
    return list(FEATURES) if include_feed else list(STATE_ONLY_FEATURES)


def resolve_static(static: StaticProvider | object, d: date) -> StaticGTFS | None:
    """Resolve a StaticGTFS for service date ``d`` from a StaticGTFS, GTFSCache, or callable ``(date) -> StaticGTFS``."""
    if static is None:
        return None
    if isinstance(static, StaticGTFS):
        return static
    if callable(static):
        return static(d)
    if hasattr(static, "static_for"):
        return static.static_for(d)
    return static


def _match_multi_pick(arrivals: pd.DataFrame, static: StaticProvider) -> pd.DataFrame:
    """Match arrivals against a single StaticGTFS or a per-day static provider."""
    if isinstance(static, StaticGTFS):
        return match_arrivals(arrivals, static)
    sds = [service_date_of(t, s) for t, s in zip(arrivals["arrival_ts"], arrivals.get("start_date", [None] * len(arrivals)))]
    arr = arrivals.copy()
    arr["_sd"] = sds
    parts = []
    # Group days sharing the same resolved StaticGTFS object to minimize match_arrivals overhead
    by_pick: dict[int, tuple[StaticGTFS, list[date]]] = {}
    for d in sorted(set(sds)):
        st = resolve_static(static, d)
        if st is None:
            continue
        pid = id(st)
        if pid not in by_pick:
            by_pick[pid] = (st, [])
        by_pick[pid][1].append(d)
    for st, dlist in by_pick.values():
        sub = arr[arr["_sd"].isin(dlist)].drop(columns=["_sd"])
        if len(sub):
            parts.append(match_arrivals(sub, st))
    if not parts:
        out = arrivals.copy()
        out["lateness_sec"] = np.nan
        return out
    return pd.concat(parts, ignore_index=True)


def _recent_mean(m: pd.DataFrame, keys: list[str] | None, window: float, value: str = "lateness_sec") -> tuple[np.ndarray, np.ndarray]:
    """Mean of ``value`` and count over the arrivals strictly before each row's time within ``window`` seconds, per key group."""
    mean = np.full(len(m), np.nan)
    count = np.zeros(len(m))
    groups = m.groupby(keys, sort=False).indices.values() if keys else [np.arange(len(m))]
    ts_all = m["arrival_ts"].values.astype(float)
    val_all = m[value].values.astype(float)
    for idx in groups:
        idx = np.asarray(idx)
        order = np.argsort(ts_all[idx], kind="stable")
        idx = idx[order]
        ts = ts_all[idx]
        v = np.nan_to_num(val_all[idx])
        cs = np.concatenate([[0.0], np.cumsum(v)])
        lo = np.searchsorted(ts, ts - window, side="left")
        hi = np.searchsorted(ts, ts, side="left")
        n = hi - lo
        mean[idx] = np.where(n > 0, (cs[hi] - cs[lo]) / np.maximum(n, 1), np.nan)
        count[idx] = n
    return mean, count


def _recent_mean_at_queries(ref_stops: np.ndarray, ref_ts: np.ndarray, ref_val: np.ndarray,
                            query_stops: np.ndarray, query_ts: np.ndarray, window: float) -> np.ndarray:
    """Exact mean of ``ref_val`` for arrivals at ``query_stop`` strictly in ``[query_ts - window, query_ts)``.

    Matches live serving's ``[now - 900, now)`` definition with zero staleness leakage (fixes the 6.1-hour stale join).
    """
    out = np.full(len(query_ts), np.nan)
    if len(ref_ts) == 0 or len(query_ts) == 0:
        return out
    # Build per-stop sorted (ts, cumsum) index once
    ref_df = pd.DataFrame({"s": ref_stops, "t": ref_ts, "v": ref_val})
    q_df = pd.DataFrame({"s": query_stops, "t": query_ts})
    ref_groups = ref_df.groupby("s", sort=False).indices
    q_groups = q_df.groupby("s", sort=False).indices
    for sid, q_idx in q_groups.items():
        r_idx = ref_groups.get(sid)
        if r_idx is None:
            continue
        rt = ref_ts[r_idx]
        rv = ref_val[r_idx]
        fin = np.isfinite(rt) & np.isfinite(rv)
        if not fin.any():
            continue
        rt = rt[fin]
        rv = rv[fin]
        order = np.argsort(rt, kind="stable")
        rt = rt[order]
        rv = rv[order]
        cs = np.concatenate([[0.0], np.cumsum(rv)])
        qt = query_ts[q_idx]
        lo = np.searchsorted(rt, qt - window, side="left")
        hi = np.searchsorted(rt, qt, side="left")
        n = hi - lo
        out[q_idx] = np.where(n > 0, (cs[hi] - cs[lo]) / np.maximum(n, 1), np.nan)
    return out


def _band_for_ts(ts: np.ndarray) -> np.ndarray:
    if len(ts) == 0:
        return np.zeros(0, dtype=int)
    loc = pd.to_datetime(np.asarray(ts, dtype=float), unit="s", utc=True).tz_convert(NY_TZ)
    hour = loc.hour.values
    wd = loc.weekday.values
    return np.where(wd >= 5, np.where((hour >= 7) & (hour <= 21), 5, 6),
                    np.where(hour < 6, 0, np.where(hour <= 9, 1, np.where(hour <= 15, 2, np.where(hour <= 19, 3, 4)))))


def fit_modal_tracks(df: pd.DataFrame, min_count: int = 5, min_share: float = 0.6) -> dict:
    """Learn modal ``actual_track`` per ``(route_id, direction, stop_id, band)`` (and fallback without band).

    Used to reconstruct ``track_changed`` on archive days where ``sched_track`` is NULL while ``actual_track``
    is 99.96% populated. Multi-track terminals where tracks alternate evenly (share < ``min_share``) are omitted.
    """
    out: dict = {"by_band": {}, "by_stop": {}}
    if df is None or df.empty or "actual_track" not in df.columns:
        return out
    sub = df[df["actual_track"].notna()].copy()
    if sub.empty:
        return out
    sub["route_id"] = sub["route_id"].astype(str)
    sub["direction"] = sub["direction"].fillna("").astype(str) if "direction" in sub.columns else ""
    sub["stop_id"] = sub["stop_id"].astype(str)
    sub["actual_track"] = sub["actual_track"].astype(str)
    if "band" not in sub.columns:
        sub["band"] = _band_for_ts(sub["arrival_ts"].values)
    else:
        sub["band"] = sub["band"].fillna(-1).astype(int)

    for keys, target in ((["route_id", "direction", "stop_id", "band"], "by_band"),
                         (["route_id", "direction", "stop_id"], "by_stop")):
        counts = sub.groupby(keys + ["actual_track"], sort=False).size().reset_index(name="n")
        totals = counts.groupby(keys, sort=False)["n"].sum().rename("tot").reset_index()
        top = counts.sort_values("n", ascending=False).drop_duplicates(keys, keep="first").merge(totals, on=keys)
        ok = top[(top["tot"] >= min_count) & (top["n"] / top["tot"] >= min_share)]
        for row in ok.itertuples(index=False):
            k = tuple(getattr(row, c) for c in keys)
            out[target][k] = str(row.actual_track)
    return out


def compute_reconstructed_track_changed(m: pd.DataFrame, modal_tracks: dict | None = None) -> np.ndarray:
    """Return ``reconstructed_track_changed``: uses ``sched_track`` when present, else modal ``actual_track``."""
    n = len(m)
    out = np.full(n, np.nan)
    has_actual = "actual_track" in m.columns
    has_sched = "sched_track" in m.columns
    if not has_actual:
        return out
    actual = m["actual_track"]
    act_ok = actual.notna().values
    if not act_ok.any():
        return out
    if has_sched:
        sched = m["sched_track"]
        both = act_ok & sched.notna().values
        if both.any():
            out[both] = (actual.values[both].astype(str) != sched.values[both].astype(str)).astype(float)
    need = act_ok & np.isnan(out)
    if need.any() and modal_tracks:
        by_band = modal_tracks.get("by_band") or {}
        by_stop = modal_tracks.get("by_stop") or {}
        if by_band or by_stop:
            idx = np.flatnonzero(need)
            routes = m["route_id"].astype(str).values[idx]
            dirs = (m["direction"].fillna("").astype(str).values[idx] if "direction" in m.columns else np.full(len(idx), ""))
            stops = m["stop_id"].astype(str).values[idx]
            bands = _band_for_ts(m["arrival_ts"].values[idx])
            acts = actual.values[idx].astype(str)
            vals = np.full(len(idx), np.nan)
            for j in range(len(idx)):
                mt = by_band.get((routes[j], dirs[j], stops[j], int(bands[j])))
                if mt is None:
                    mt = by_stop.get((routes[j], dirs[j], stops[j]))
                if mt is not None:
                    vals[j] = float(acts[j] != mt)
            out[idx] = vals
    return out


def _causal_gap_behind(m: pd.DataFrame, max_lags: int = GAP_BEHIND_MAX_LAGS) -> np.ndarray:
    """Causal observed gap behind this train: for each row (trip, seq) at time ``t``, inspect its earlier stops
    ``seq - 1 .. seq - max_lags``; at the most recent earlier stop whose *next* arrival at that stop already
    happened strictly after our train passed it and ``<= t``, return ``next_arr - prev_t`` (NaN if > 3600 s or none).
    """
    n = len(m)
    if n == 0:
        return np.zeros(0, dtype=float)
    # m is currently sorted by ["stop_id", "arrival_ts", "trip_key"]
    gs = m.groupby("stop_id", sort=False)
    next_ts = gs["arrival_ts"].shift(-1).values.astype(float)
    next_trip = gs["trip_key"].shift(-1).values
    cur_ts = m["arrival_ts"].values.astype(float)
    cur_trip = m["trip_key"].values
    valid_next = np.isfinite(next_ts) & (next_ts > cur_ts) & (next_trip != cur_trip) & ((next_ts - cur_ts) <= 3600.0)
    tmp = pd.DataFrame({
        "trip_key": cur_trip,
        "seq": m["seq"].values,
        "t": cur_ts,
        "next_ts": np.where(valid_next, next_ts, np.nan),
        "next_gap": np.where(valid_next, next_ts - cur_ts, np.nan),
        "_orig": np.arange(n),
    }).sort_values(["trip_key", "seq"], kind="mergesort")
    gt = tmp.groupby("trip_key", sort=False)
    t_now = tmp["t"].values
    res = np.full(len(tmp), np.nan)
    for lag in range(1, max_lags + 1):
        nts = gt["next_ts"].shift(lag).values
        ng = gt["next_gap"].shift(lag).values
        ok = np.isnan(res) & np.isfinite(nts) & (nts <= t_now)
        res = np.where(ok, ng, res)
    out = np.full(n, np.nan)
    out[tmp["_orig"].values] = res
    return out


def build_training_rows(arrivals: pd.DataFrame, static: StaticProvider, alerts_df: pd.DataFrame | None = None,
                        weather_daily: pd.DataFrame | None = None, events_df: pd.DataFrame | None = None,
                        eta_samples: pd.DataFrame | None = None, k_set=K_SET, min_confidence: float = 0.6,
                        nws_df: pd.DataFrame | None = None, climatology: dict | None = None, *,
                        weather_hourly: pd.DataFrame | None = None, alerts_archive: pd.DataFrame | None = None,
                        ctx: FeatureContext | None = None, modal_tracks: dict | None = None) -> pd.DataFrame:
    """Vectorised, strictly causal construction of the training table from observed arrivals."""
    empty = pd.DataFrame(columns=KEY_COLUMNS + FEATURES)
    if arrivals is None or arrivals.empty:
        return empty
    a = arrivals[arrivals["confidence"] >= min_confidence].copy()
    if a.empty:
        return empty
    a = a.drop_duplicates(["trip_key", "stop_id"]).sort_values(["trip_key", "arrival_ts"])
    m = _match_multi_pick(a, static).dropna(subset=["lateness_sec"])
    if m.empty:
        return empty
    m["route_id"] = m["route_id"].astype(str)
    if "direction" not in m.columns:
        m["direction"] = m["stop_id"].astype(str).str[-1].where(m["stop_id"].astype(str).str[-1].isin(["N", "S"]), "")
    else:
        m["direction"] = m["direction"].fillna("").astype(str)
    m = m[(m["lateness_sec"] > -900) & (m["lateness_sec"] < 5400)]
    if m.empty:
        return empty
    m = m.sort_values(["trip_key", "arrival_ts", "stop_id"]).reset_index(drop=True)
    if "source" not in m.columns:
        m["source"] = "unknown"
    m["seq"] = m.groupby("trip_key").cumcount()

    # momentum: lateness change over the previous 1 and 3 observed stops of the same trip
    g = m.groupby("trip_key")["lateness_sec"]
    m["mom1"] = m["lateness_sec"] - g.shift(1)
    m["mom3"] = m["lateness_sec"] - g.shift(3)

    # traffic ahead (1st & 2nd leader) and causal gap behind at the same stop
    m = m.sort_values(["stop_id", "arrival_ts", "trip_key"]).reset_index(drop=True)
    gs = m.groupby("stop_id", sort=False)
    m["gap_ahead_sec"] = m["arrival_ts"] - gs["arrival_ts"].shift(1)
    m["leader_lateness"] = gs["lateness_sec"].shift(1)
    prev_route = gs["route_id"].shift(1)
    m["leader_same_route"] = np.where(prev_route.notna(), (prev_route == m["route_id"]).astype(float), np.nan)
    m["leader_mom1"] = gs["mom1"].shift(1)
    bad1 = m["gap_ahead_sec"].isna() | (m["gap_ahead_sec"] > 3600)
    m.loc[bad1, ["gap_ahead_sec", "leader_lateness", "leader_same_route", "leader_mom1"]] = np.nan

    m["gap_ahead_2"] = m["arrival_ts"] - gs["arrival_ts"].shift(2)
    m["leader2_lateness"] = gs["lateness_sec"].shift(2)
    bad2 = m["gap_ahead_2"].isna() | (m["gap_ahead_2"] > 7200)
    m.loc[bad2, ["gap_ahead_2", "leader2_lateness"]] = np.nan

    m["gap_behind_sec"] = _causal_gap_behind(m)
    m["headway_ratio"] = np.where(
        m["gap_ahead_sec"].notna() & m["sched_headway_sec"].notna(),
        m["gap_ahead_sec"] / np.maximum(m["sched_headway_sec"].astype(float), 60.0),
        np.nan,
    )

    # where the stop sits on the line: index on the route's canonical sequence and stops left to its end
    m["pos"] = np.nan
    m["line_len"] = np.nan
    rep_static = static if isinstance(static, StaticGTFS) else resolve_static(static, service_date_of(float(m["arrival_ts"].iloc[len(m) // 2]), None))
    seq_cache: dict[tuple[str, str], dict[str, int]] = {}
    if rep_static is not None:
        for (r, dr), idx in m.groupby(["route_id", "direction"], sort=False).indices.items():
            key = (str(r), str(dr or "N"))
            if key not in seq_cache:
                try:
                    seq_cache[key] = {sid: i for i, sid in enumerate(rep_static.canonical_stop_sequence(*key))}
                except Exception:
                    seq_cache[key] = {}
            sq = seq_cache[key]
            if sq:
                m.loc[m.index[idx], "pos"] = [sq.get(sid, np.nan) for sid in m["stop_id"].values[idx]]
                m.loc[m.index[idx], "line_len"] = float(len(sq))

    # the line and the network right now (strictly < arrival_ts)
    m["route_recent_lateness"], m["route_arrivals_30"] = _recent_mean(m, ["route_id", "direction"], 1800.0)
    m["net_recent_lateness"], _ = _recent_mean(m, None, 900.0)
    m = m.sort_values(["trip_key", "seq"]).reset_index(drop=True)

    tracks = ("sched_track" in m.columns) and ("actual_track" in m.columns)
    m["track_changed"] = ((m["actual_track"].notna()) & (m["sched_track"].notna()) & (m["actual_track"] != m["sched_track"])).astype(float) if tracks else 0.0
    if modal_tracks is None and "actual_track" in m.columns and m["actual_track"].notna().any():
        modal_tracks = fit_modal_tracks(m)
    m["reconstructed_track_changed"] = compute_reconstructed_track_changed(m, modal_tracks)

    # Elementary k=1 hop rolling-3 recent excess (route_id, direction, s_from, s_to) for downstream_recent_excess
    k_list = sorted(set(int(k) for k in k_set if int(k) >= 1))
    if not k_list:
        return empty
    max_k = max(k_list)

    h_u = m[["trip_key", "route_id", "direction", "stop_id", "arrival_ts", "lateness_sec", "sched_arrival_ts", "seq"]].rename(
        columns={"stop_id": "s_from", "arrival_ts": "t_from", "lateness_sec": "lat_from", "sched_arrival_ts": "sched_from"})
    h_v = m[["trip_key", "stop_id", "arrival_ts", "lateness_sec", "sched_arrival_ts", "seq"]].copy()
    h_v["seq"] = h_v["seq"] - 1
    h_v = h_v.rename(columns={"stop_id": "s_to", "arrival_ts": "t_to", "lateness_sec": "lat_to", "sched_arrival_ts": "sched_to"})
    hops1 = h_u.merge(h_v, on=["trip_key", "seq"], how="inner")
    hops1["sched_hop"] = hops1["sched_to"] - hops1["sched_from"]
    hops1 = hops1[(hops1["sched_hop"] > 0) & (hops1["sched_hop"] < 3 * 3600)].copy()
    hops1["delta_1"] = (hops1["lat_to"] - hops1["lat_from"]).clip(-900, 3600)
    hops1 = hops1.sort_values("t_to").reset_index(drop=True)
    hops1["e1_recent"] = hops1.groupby(["route_id", "direction", "s_from", "s_to"], sort=False)["delta_1"].transform(
        lambda s: s.rolling(3, min_periods=1).mean())
    hop1_ref = hops1[["route_id", "direction", "s_from", "s_to", "t_to", "e1_recent"]].rename(columns={"t_to": "t_ref"}).sort_values("t_ref")

    base_cols = [
        "trip_key", "route_id", "direction", "stop_id", "arrival_ts", "lateness_sec", "sched_arrival_ts", "sched_headway_sec",
        "mom1", "mom3", "gap_ahead_sec", "gap_behind_sec", "headway_ratio",
        "leader_lateness", "leader_same_route", "leader_mom1", "leader2_lateness", "gap_ahead_2",
        "track_changed", "reconstructed_track_changed", "seq", "source",
        "route_recent_lateness", "route_arrivals_30", "net_recent_lateness", "pos", "line_len",
    ]
    u = m[base_cols].rename(columns={"stop_id": "u", "arrival_ts": "t", "lateness_sec": "lateness_u", "sched_arrival_ts": "sched_u", "pos": "pos_u"})
    parts = []
    for k in k_list:
        d = m[["trip_key", "stop_id", "arrival_ts", "lateness_sec", "sched_arrival_ts", "seq", "pos"]].copy()
        d["seq"] = d["seq"] - k
        d = d.rename(columns={"stop_id": "d", "arrival_ts": "t_d", "lateness_sec": "lateness_d", "sched_arrival_ts": "sched_d", "pos": "pos_d"})
        j = u.merge(d, on=["trip_key", "seq"], how="inner")
        j["k"] = k
        parts.append(j)
    rows = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    if rows.empty:
        return empty
    rows["sched_run_sec"] = rows["sched_d"] - rows["sched_u"]
    rows = rows[(rows["sched_run_sec"] > 0) & (rows["sched_run_sec"] < 3 * 3600)].copy()
    if rows.empty:
        return empty
    rows["sched_sec_per_stop"] = rows["sched_run_sec"] / np.maximum(rows["k"].astype(float), 1.0)
    rows["log_sched_run"] = np.log1p(np.maximum(rows["sched_run_sec"].astype(float), 0.0))
    rows["delta_sec"] = (rows["lateness_d"] - rows["lateness_u"]).clip(-900, 3600)
    rows["stops_to_end"] = rows["line_len"] - 1 - rows["pos_u"]
    rows["d_is_last"] = (rows["pos_d"] >= rows["line_len"] - 1).astype(float).where(rows["pos_d"].notna() & rows["line_len"].notna(), np.nan)

    # dest_recent_lateness as of t: exact mean lateness at d for arrivals strictly in [t - 900, t)
    rows["dest_recent_lateness"] = _recent_mean_at_queries(
        m["stop_id"].values, m["arrival_ts"].values.astype(float), m["lateness_sec"].values.astype(float),
        rows["d"].values, rows["t"].values.astype(float), window=900.0,
    )

    # recent excess over the same (route_id, direction, u, d) — eliminates 71% express/local pooling!
    seg = rows[["route_id", "direction", "u", "d", "t_d", "delta_sec"]].sort_values("t_d").copy()
    seg["seg_recent_excess"] = seg.groupby(["route_id", "direction", "u", "d"], sort=False)["delta_sec"].transform(
        lambda s: s.rolling(3, min_periods=1).mean())
    seg = seg.rename(columns={"t_d": "t_ref", "delta_sec": "seg_last_excess"})[
        ["route_id", "direction", "u", "d", "t_ref", "seg_recent_excess", "seg_last_excess"]
    ].sort_values("t_ref")
    rows = rows.sort_values("t")
    rows = pd.merge_asof(rows, seg, left_on="t", right_on="t_ref", by=["route_id", "direction", "u", "d"],
                         direction="backward", allow_exact_matches=False)
    rows["seg_staleness"] = (rows["t"] - rows["t_ref"]).clip(upper=7200.0)
    rows = rows.drop(columns=["t_ref"])
    stale = rows["seg_staleness"].isna() | (rows["seg_staleness"] > 3600)
    rows.loc[stale, ["seg_recent_excess", "seg_last_excess"]] = np.nan

    # downstream_recent_excess: cumulative sum of causal k=1 recent excess across intermediate hops s_0->s_1->...->s_k
    rows["downstream_recent_excess"] = np.nan
    if not hop1_ref.empty:
        # Build all intermediate hops (trip_key, seq_u, j, s_from, s_to, route_id, direction, t) for j = 1..max_k
        u_key = u[["trip_key", "route_id", "direction", "seq", "t"]]
        trip_stops = m[["trip_key", "seq", "stop_id"]]
        # Attach next stop on each trip stop -> (trip_key, seq_h, s_from, s_to)
        ts_next = trip_stops.copy()
        ts_next["seq"] = ts_next["seq"] - 1
        trip_edges = trip_stops.rename(columns={"stop_id": "s_from"}).merge(
            ts_next.rename(columns={"stop_id": "s_to"}), on=["trip_key", "seq"], how="inner")
        q_parts = []
        for j in range(1, max_k + 1):
            ej = trip_edges.copy()
            ej["seq"] = ej["seq"] - (j - 1)
            qj = u_key.merge(ej, on=["trip_key", "seq"], how="inner")
            qj["j"] = j
            q_parts.append(qj)
        if q_parts:
            hq = pd.concat(q_parts, ignore_index=True).sort_values("t")
            hq = pd.merge_asof(hq, hop1_ref, left_on="t", right_on="t_ref",
                               by=["route_id", "direction", "s_from", "s_to"],
                               direction="backward", allow_exact_matches=False, tolerance=3600.0)
            hq = hq.sort_values(["trip_key", "seq", "j"], kind="mergesort")
            hq["_val"] = hq["e1_recent"].fillna(0.0)
            hq["_cnt"] = hq["e1_recent"].notna().astype(np.int32)
            ghq = hq.groupby(["trip_key", "seq"], sort=False)
            hq["downstream_recent_excess"] = np.where(ghq["_cnt"].cumsum() > 0, ghq["_val"].cumsum(), np.nan)
            rows = rows.drop(columns=["downstream_recent_excess"]).merge(
                hq[["trip_key", "seq", "j", "downstream_recent_excess"]].rename(columns={"j": "k"}),
                on=["trip_key", "seq", "k"], how="left",
            )

    # the feed's own forecast at that moment, when sampled
    rows["feed_excess"] = np.nan
    if eta_samples is not None and not eta_samples.empty:
        es = eta_samples.rename(columns={"stop_id": "d", "at_stop": "u"})[["trip_key", "u", "d", "at_ts", "eta_ts"]].dropna()
        es = es[es["trip_key"].isin(rows["trip_key"].unique())].sort_values("at_ts")
        if not es.empty:
            rows = rows.sort_values("t")
            rows = pd.merge_asof(rows, es, left_on="t", right_on="at_ts", by=["trip_key", "u", "d"],
                                 direction="backward", tolerance=1200.0)
            rows["feed_excess"] = rows["eta_ts"] - (rows["sched_d"] + rows["lateness_u"])
            rows = rows.drop(columns=["eta_ts", "at_ts"])
    rows = rows.reset_index(drop=True)

    # context: calendar, alerts, events, weather, NWS, climatology (vectorised)
    ctx = ctx or FeatureContext.build(alerts_df, weather_daily, events_df, nws_df, climatology, weather_hourly, alerts_archive)
    cf = ctx.frame(rows["t"].values, rows["route_id"].values)
    for c in cf.columns:
        rows[c] = cf[c].values
    for c in PROFILE_FEATURES:
        rows[c] = np.nan            # filled by the model's day-pattern profiles (fitted on the training span)
    rows["route_code"] = rows["route_id"].map(lambda r: ROUTE_CODE.get(str(r), len(ROUTES)))
    rows["direction_code"] = rows["direction"].map({"N": 0, "S": 1}).fillna(2).astype(int)
    return rows[KEY_COLUMNS + FEATURES].reset_index(drop=True)


def _fill_derived_features(df: pd.DataFrame) -> pd.DataFrame:
    """Populate derived numeric features consistently at serving when callers omit them."""
    if "sched_sec_per_stop" not in df.columns or df["sched_sec_per_stop"].isna().all():
        if "sched_run_sec" in df.columns and "k" in df.columns:
            sr = pd.to_numeric(df["sched_run_sec"], errors="coerce")
            kv = np.maximum(pd.to_numeric(df["k"], errors="coerce"), 1.0)
            df["sched_sec_per_stop"] = sr / kv
    if "log_sched_run" not in df.columns or df["log_sched_run"].isna().all():
        if "sched_run_sec" in df.columns:
            sr = pd.to_numeric(df["sched_run_sec"], errors="coerce")
            df["log_sched_run"] = np.log1p(np.maximum(sr, 0.0))
    if "headway_ratio" not in df.columns or df["headway_ratio"].isna().all():
        if "gap_ahead_sec" in df.columns and "sched_headway_sec" in df.columns:
            ga = pd.to_numeric(df["gap_ahead_sec"], errors="coerce")
            sh = pd.to_numeric(df["sched_headway_sec"], errors="coerce")
            df["headway_ratio"] = np.where(ga.notna() & sh.notna(), ga / np.maximum(sh, 60.0), np.nan)
    if "reconstructed_track_changed" not in df.columns or df["reconstructed_track_changed"].isna().all():
        if "track_changed" in df.columns:
            df["reconstructed_track_changed"] = pd.to_numeric(df["track_changed"], errors="coerce")
    return df


def batch_live_features(rows: list[dict], ctx: FeatureContext) -> pd.DataFrame:
    """Feature frame for serving rows that carry the state columns plus route_id, direction, u, d and t; the
    calendar, weather, alert and event columns are added in one vectorised pass. Profile columns are left NaN
    for the model to fill from its day-pattern profiles."""
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    cf = ctx.frame(df["t"].values.astype(float), df["route_id"].astype(str).values)
    for c in cf.columns:
        df[c] = cf[c].values
    for c in PROFILE_FEATURES:
        if c not in df.columns:
            df[c] = np.nan
    df["route_code"] = df["route_id"].map(lambda r: ROUTE_CODE.get(str(r), len(ROUTES)))
    df["direction_code"] = df["direction"].map({"N": 0, "S": 1}).fillna(2).astype(int)
    df = _fill_derived_features(df)
    if "frac_outdoor_ahead" in df.columns:
        from .physics import attach_weather_physics_interactions
        attach_weather_physics_interactions(df)
    for c in FEATURES:
        if c not in df.columns:
            df[c] = np.nan
    return df


def live_features(route_id: str, direction: str | None, k: int, sched_run_sec: float, lateness_u: float, mom1: float | None,
                  mom3: float | None, gap_ahead_sec: float | None, leader_lateness: float | None, leader_same_route: float | None,
                  sched_headway_sec: float | None, seg_recent_excess: float | None, dest_recent_lateness: float | None,
                  feed_excess: float | None, track_changed: float, t: float, alerts_df=None, weather_daily=None, events_df=None,
                  nws_df=None, climatology: dict | None = None, *, weather_hourly=None, alerts_archive=None, ctx: FeatureContext | None = None,
                  route_recent_lateness: float | None = None, net_recent_lateness: float | None = None, route_arrivals_30: float | None = None,
                  u: str | None = None, d: str | None = None, leader_mom1: float | None = None, seg_last_excess: float | None = None,
                  seg_staleness: float | None = None, pos_u: float | None = None, stops_to_end: float | None = None, d_is_last: float | None = None,
                  gap_behind_sec: float | None = None, leader2_lateness: float | None = None, gap_ahead_2: float | None = None,
                  downstream_recent_excess: float | None = None, reconstructed_track_changed: float | None = None) -> dict:
    """A single feature row for serving, mirroring build_training_rows (profile features are added by the model)."""
    ctx = ctx or cached_context(alerts_df, weather_daily, events_df, nws_df, climatology, weather_hourly, alerts_archive, now=float(t))
    cf = ctx.frame(np.array([float(t)]), np.array([str(route_id)])).iloc[0].to_dict()
    nan = float("nan")

    def f(v):
        return nan if v is None else float(v)

    sr = float(sched_run_sec)
    kf = max(float(k), 1.0)
    hw_ratio = (float(gap_ahead_sec) / max(float(sched_headway_sec), 60.0)) if (
        gap_ahead_sec is not None and sched_headway_sec is not None and np.isfinite(gap_ahead_sec) and np.isfinite(sched_headway_sec)
    ) else nan
    tc = float(track_changed or 0.0)
    rtc = tc if reconstructed_track_changed is None else float(reconstructed_track_changed)

    row = {"route_id": str(route_id), "direction": direction, "u": u, "d": d, "t": float(t),
           "route_code": ROUTE_CODE.get(str(route_id), len(ROUTES)), "direction_code": {"N": 0, "S": 1}.get(direction or "", 2),
           "k": k, "sched_run_sec": sr, "sched_sec_per_stop": sr / kf, "log_sched_run": float(np.log1p(max(sr, 0.0))),
           "lateness_u": float(lateness_u), "mom1": f(mom1), "mom3": f(mom3),
           "gap_ahead_sec": f(gap_ahead_sec), "gap_behind_sec": f(gap_behind_sec), "headway_ratio": float(hw_ratio),
           "leader_lateness": f(leader_lateness), "leader_same_route": f(leader_same_route), "leader_mom1": f(leader_mom1),
           "leader2_lateness": f(leader2_lateness), "gap_ahead_2": f(gap_ahead_2),
           "sched_headway_sec": f(sched_headway_sec),
           "seg_recent_excess": f(seg_recent_excess), "seg_last_excess": f(seg_last_excess), "seg_staleness": f(seg_staleness),
           "downstream_recent_excess": f(downstream_recent_excess), "dest_recent_lateness": f(dest_recent_lateness),
           "feed_excess": f(feed_excess), "track_changed": tc, "reconstructed_track_changed": rtc,
           "route_recent_lateness": f(route_recent_lateness), "net_recent_lateness": f(net_recent_lateness), "route_arrivals_30": f(route_arrivals_30),
           "pos_u": f(pos_u), "stops_to_end": f(stops_to_end), "d_is_last": f(d_is_last)}
    row.update({c: float(cf[c]) for c in cf})
    for c in PROFILE_FEATURES:
        row[c] = nan
    return row
