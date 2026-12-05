"""Journey-time model and live trip planner.

A *journey* is a chain of legs (ride on a set of routes from one platform to
another; a transfer walk between legs). For each leg the model learns, from the
collected arrival history, how actual ride time relates to the schedule and to
conditions at departure:

    excess_ride_sec = f(lateness at origin, unplanned alert on the route,
                        holiday / weekend / peak, venue and street events,
                        news mentions, precipitation, heat) + residual

The mean is a ridge regression (shrunk to zero with little data), residual
spread comes from empirical quantiles per route and period, and typical waits
come from observed headways. The live planner enumerates the trains a rider
can actually catch (from the realtime snapshot), estimates each leg's ride from
the feed and the model, chains legs through transfers, and returns options with
arrival windows plus the data for a time-distance ("stringline") chart.

The training table is exported so richer models can be trained elsewhere.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from .. import config
from ..analysis.schedule_match import match_arrivals
from ..sources import alerts as alerts_src
from ..sources import events as events_src
from ..sources.gtfs_static import NY_TZ, StaticGTFS
from ..storage.db import Store

PEAK_HOURS = {7, 8, 9, 16, 17, 18, 19}
FEATURES = ["lateness_at_from_min", "alert_active", "holiday", "weekend", "peak", "venue_event_w",
            "street_event_w", "news_w", "precip_mm", "heat"]
RIDGE_LAMBDA = 25.0
PRIOR_N = 15.0


# --------------------------------------------------------------------------- #
# Specs
# --------------------------------------------------------------------------- #
@dataclass
class LegSpec:
    from_stop: str
    to_stop: str
    routes: list[str]
    from_name: str = ""
    to_name: str = ""
    transfer_min: float = 0.0            # walk before boarding this leg (0 for the first leg)
    stops: list[str] = field(default_factory=list)   # ordered stop ids from from_stop to to_stop

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class JourneySpec:
    id: str
    label: str
    legs: list[LegSpec]

    def as_dict(self) -> dict:
        return {"id": self.id, "label": self.label, "legs": [l.as_dict() for l in self.legs]}


def _platform(static: StaticGTFS, station: str, direction: str, routes: list[str]) -> tuple[str, str]:
    st = static.find_stations(station)
    if st.empty:
        raise ValueError(f"no station matches {station!r}")
    for r in st.itertuples(index=False):
        try:
            pid = static.platform_for(r.stop_id, direction)
        except KeyError:
            continue
        if set(routes) & set(static.routes_serving(pid)):
            return pid, r.stop_name
    raise ValueError(f"no {direction} platform at {station!r} serving {routes}")


def leg_stops(static: StaticGTFS, from_stop: str, to_stop: str, routes: list[str], direction: str) -> list[str]:
    for r in routes:
        seq = static.canonical_stop_sequence(r, direction)
        if from_stop in seq and to_stop in seq:
            i, j = seq.index(from_stop), seq.index(to_stop)
            if i < j:
                return seq[i:j + 1]
    return [from_stop, to_stop]


def resolve_journeys(static: StaticGTFS, cfg: dict) -> list[JourneySpec]:
    """``cfg['journeys']`` items: {id, label, legs: [{from: {station, direction, routes}, to: {...}, transfer_min?}]}."""
    out = []
    for j in cfg.get("journeys", []):
        legs = []
        for lg in j["legs"]:
            routes = [str(r) for r in lg["from"].get("routes", lg.get("routes", []))]
            direction = lg["from"].get("direction", "N")
            f_id, f_name = _platform(static, lg["from"]["station"], direction, routes)
            t_id, t_name = _platform(static, lg["to"]["station"], lg["to"].get("direction", direction), routes)
            legs.append(LegSpec(f_id, t_id, routes, f_name, t_name, float(lg.get("transfer_min", 0.0)),
                                leg_stops(static, f_id, t_id, routes, direction)))
        out.append(JourneySpec(j["id"], j.get("label", j["id"]), legs))
    return out


# --------------------------------------------------------------------------- #
# Training data
# --------------------------------------------------------------------------- #
def _sched_ride(static: StaticGTFS, trip_id: str, from_stop: str, to_stop: str, service_date) -> float | None:
    a = static.scheduled_arrival(trip_id, from_stop, service_date)
    b = static.scheduled_arrival(trip_id, to_stop, service_date)
    return (b - a) if (a is not None and b is not None) else None


def build_leg_training(store: Store, static: StaticGTFS, leg: LegSpec, alerts_df: pd.DataFrame | None,
                       weather_daily: pd.DataFrame | None, events_df: pd.DataFrame | None, now: float,
                       lookback_days: int = 30) -> pd.DataFrame:
    """One row per trip observed at both ends of the leg, with the model features."""
    cols = ["trip_key", "route_id", "depart_ts", "arrive_ts", "ride_sec", "sched_ride_sec", "excess_sec", "hour", "dow"] + FEATURES
    a = store.arrivals(leg.from_stop, now - lookback_days * 86400, now, leg.routes)
    b = store.arrivals(leg.to_stop, now - lookback_days * 86400, now + 7200, leg.routes)
    if a.empty or b.empty:
        return pd.DataFrame(columns=cols)
    am = match_arrivals(a, static)
    j = am.merge(b[["trip_key", "arrival_ts"]].rename(columns={"arrival_ts": "arrive_ts"}), on="trip_key", how="inner")
    j = j[(j["arrive_ts"] > j["arrival_ts"]) & (j["arrive_ts"] - j["arrival_ts"] < 4 * 3600)]
    if j.empty:
        return pd.DataFrame(columns=cols)
    j["ride_sec"] = j["arrive_ts"] - j["arrival_ts"]
    j["sched_ride_sec"] = [_sched_ride(static, t, leg.from_stop, leg.to_stop, sd) for t, sd in zip(j["trip_id"], j["service_date"])]
    j = j.dropna(subset=["sched_ride_sec"])
    j = j[j["sched_ride_sec"] > 0]
    if j.empty:
        return pd.DataFrame(columns=cols)
    j["excess_sec"] = j["ride_sec"] - j["sched_ride_sec"]
    local = pd.to_datetime(j["arrival_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ)
    j["hour"] = local.dt.hour
    j["dow"] = local.dt.dayofweek
    ctx = context_index(alerts_df, weather_daily, events_df)
    feats = [features_at(t, str(r), lat, alerts_df, weather_daily, events_df, ctx)
             for t, r, lat in zip(j["arrival_ts"], j["route_id"], j["lateness_sec"])]
    fdf = pd.DataFrame(feats, index=j.index)
    j = pd.concat([j, fdf], axis=1)
    j = j.rename(columns={"arrival_ts": "depart_ts"})
    j["route_id"] = j["route_id"].astype(str)
    return j[cols].reset_index(drop=True)


class ContextIndex:
    """Alerts, weather and events pre-indexed so per-ride feature lookups are cheap."""

    def __init__(self, alerts_df: pd.DataFrame | None, weather_daily: pd.DataFrame | None, events_df: pd.DataFrame | None):
        self.a_start = np.zeros(0); self.a_end = np.zeros(0); self.a_routes: list[set | None] = []
        if alerts_df is not None and not alerts_df.empty:
            a = alerts_df
            kinds = np.array([alerts_src.alert_kind(t, h) for t, h in zip(a["alert_type"], a["header"])])
            keep = kinds == "delay"
            start = pd.to_numeric(a["active_start"], errors="coerce").fillna(-np.inf).values
            upd = pd.to_numeric(a.get("updated_at", pd.Series(index=a.index, dtype=float)), errors="coerce")
            end = pd.to_numeric(a["active_end"], errors="coerce").fillna(upd.fillna(pd.Series(start, index=a.index)) + 3 * 3600).values
            self.a_start, self.a_end = start[keep].astype(float), end[keep].astype(float)
            self.a_routes = [None if not isinstance(rs, (list, tuple, set)) or not len(rs) else {str(x) for x in rs}
                             for rs in a["routes"].values[keep]]
        self.weather: dict[str, tuple[float, float]] = {}
        if weather_daily is not None and not weather_daily.empty:
            for r in weather_daily.itertuples(index=False):
                d = getattr(r, "date", None)
                if d is None:
                    continue
                precip = float(getattr(r, "precip_mm", 0) or 0)
                tmax = float(getattr(r, "temp_max_c", 0) or 0)
                self.weather[str(d)[:10]] = (min(precip, 30.0), float(tmax >= 32))
        self.events = events_df if events_df is not None and not events_df.empty else None
        if self.events is not None:
            e = self.events
            self.e_start = pd.to_numeric(e["ts_start"], errors="coerce").values.astype(float)
            self.e_end = pd.to_numeric(e["ts_end"], errors="coerce").fillna(pd.Series(self.e_start) + 3 * 3600).values.astype(float)
            self.e_kind = e["kind"].astype(str).values
            self.e_w = pd.to_numeric(e["weight"], errors="coerce").fillna(0.0).values.astype(float)
            self.e_routes = [None if not isinstance(rs, (list, tuple, set)) or not len(rs) else {str(x) for x in rs} for rs in e["routes"].values]

    def alert_active(self, ts: float, route: str) -> float:
        if not len(self.a_start):
            return 0.0
        on = np.flatnonzero((self.a_start <= ts) & (self.a_end >= ts))
        return float(any(self.a_routes[i] is None or route in self.a_routes[i] for i in on))

    def event_feats(self, ts: float, route: str) -> dict:
        f = {"holiday": 0.0, "venue_event_w": 0.0, "street_event_w": 0.0, "news_w": 0.0}
        if self.events is None:
            return f
        on = np.flatnonzero((self.e_start <= ts + 7200) & (self.e_end >= ts - 7200))
        for i in on:
            rs = self.e_routes[i]
            if rs is not None and route not in rs:
                continue
            k, w = self.e_kind[i], self.e_w[i]
            if k == "holiday":
                f["holiday"] = 1.0
            elif k == "venue_event":
                f["venue_event_w"] += w
            elif k == "news":
                f["news_w"] += w
            else:
                f["street_event_w"] += w
        return f


_CTX_CACHE: dict[tuple, ContextIndex] = {}


def context_index(alerts_df, weather_daily, events_df) -> ContextIndex:
    key = (id(alerts_df), id(weather_daily), id(events_df), len(alerts_df) if alerts_df is not None else 0,
           len(events_df) if events_df is not None else 0)
    ctx = _CTX_CACHE.get(key)
    if ctx is None:
        _CTX_CACHE.clear()
        ctx = _CTX_CACHE[key] = ContextIndex(alerts_df, weather_daily, events_df)
    return ctx


def features_at(ts: float, route: str, lateness_sec: float | None, alerts_df: pd.DataFrame | None,
                weather_daily: pd.DataFrame | None, events_df: pd.DataFrame | None, ctx: ContextIndex | None = None) -> dict:
    ctx = ctx or context_index(alerts_df, weather_daily, events_df)
    local = datetime.fromtimestamp(ts, NY_TZ)
    lat_ok = lateness_sec is not None and np.isfinite(lateness_sec)
    f = {"lateness_at_from_min": float(np.clip(lateness_sec / 60.0, -5, 30)) if lat_ok else 0.0,
         "alert_active": ctx.alert_active(ts, str(route)), "holiday": 0.0, "weekend": float(local.weekday() >= 5),
         "peak": float(local.hour in PEAK_HOURS and local.weekday() < 5),
         "venue_event_w": 0.0, "street_event_w": 0.0, "news_w": 0.0, "precip_mm": 0.0, "heat": 0.0}
    w = ctx.weather.get(local.date().isoformat())
    if w:
        f["precip_mm"], f["heat"] = w
    f.update(ctx.event_feats(ts, str(route)))
    return f


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
@dataclass
class LegModel:
    from_stop: str
    to_stop: str
    routes: list[str]
    n: int = 0
    coef: dict = field(default_factory=dict)          # feature -> seconds per unit (ridge)
    intercept: float = 0.0
    resid_q: dict = field(default_factory=dict)       # route -> period -> {p10, p50, p90, n}
    sched_ride: dict = field(default_factory=dict)    # route -> hour -> scheduled ride seconds
    wait: dict = field(default_factory=dict)          # route -> hour -> {expected, p90, n}

    def excess(self, feats: dict) -> float:
        n = float(self.n); w = n / (n + PRIOR_N)
        return w * (self.intercept + sum(self.coef.get(k, 0.0) * float(feats.get(k, 0.0)) for k in FEATURES))

    def spread(self, route: str, period: str) -> tuple[float, float]:
        q = self.resid_q.get(route, {}).get(period) or self.resid_q.get(route, {}).get("all")
        if not q or q.get("n", 0) < 5:
            return -60.0, 120.0
        n = float(q["n"]); w = n / (n + PRIOR_N)
        return w * q["p10"] + (1 - w) * -60.0, w * q["p90"] + (1 - w) * 120.0


@dataclass
class JourneyModel:
    journey_id: str
    legs: list[LegModel]
    fitted_at: str = ""
    n_samples: int = 0
    features: list[str] = field(default_factory=lambda: list(FEATURES))

    def to_dict(self) -> dict:
        return {"journey_id": self.journey_id, "fitted_at": self.fitted_at, "n_samples": self.n_samples,
                "features": self.features, "legs": [asdict(l) for l in self.legs]}

    @classmethod
    def from_dict(cls, d: dict) -> "JourneyModel":
        return cls(d["journey_id"], [LegModel(**l) for l in d.get("legs", [])], d.get("fitted_at", ""), d.get("n_samples", 0),
                   d.get("features", list(FEATURES)))


def _period(hour: int, dow: int) -> str:
    if dow >= 5:
        return "weekend"
    return "peak" if hour in PEAK_HOURS else "offpeak"


def fit_leg(train: pd.DataFrame, leg: LegSpec, static: StaticGTFS, store: Store, now: float) -> LegModel:
    m = LegModel(leg.from_stop, leg.to_stop, list(leg.routes))
    if not train.empty:
        y = train["excess_sec"].values.astype(float)
        y = np.clip(y, -600, 1800)
        X = np.nan_to_num(train[FEATURES].values.astype(float), nan=0.0)
        mu = X.mean(axis=0)
        sd = X.std(axis=0)
        active = sd >= 1e-9
        beta_orig = np.zeros(len(FEATURES), dtype=float)
        y_mean = float(y.mean())
        if active.any():
            Z = (X[:, active] - mu[active]) / sd[active]
            yc = y - y_mean
            lam = np.eye(Z.shape[1]) * RIDGE_LAMBDA
            beta_z = np.linalg.solve(Z.T @ Z + lam, Z.T @ yc)
            beta_orig[active] = beta_z / sd[active]
        m.intercept = float(y_mean - np.dot(beta_orig, mu))
        m.coef = {k: float(b) for k, b in zip(FEATURES, beta_orig)}
        m.n = int(len(y))
        resid = y - (m.intercept + X @ beta_orig)
        per = [ _period(int(h), int(d)) for h, d in zip(train["hour"], train["dow"])]
        df = pd.DataFrame({"route": train["route_id"].astype(str), "period": per, "r": resid})
        for route, g in df.groupby("route"):
            m.resid_q[route] = {"all": {"p10": float(np.quantile(g["r"], 0.1)), "p50": float(np.median(g["r"])),
                                        "p90": float(np.quantile(g["r"], 0.9)), "n": int(len(g))}}
            for p, gg in g.groupby("period"):
                if len(gg) >= 5:
                    m.resid_q[route][p] = {"p10": float(np.quantile(gg["r"], 0.1)), "p50": float(np.median(gg["r"])),
                                           "p90": float(np.quantile(gg["r"], 0.9)), "n": int(len(gg))}
    # Scheduled ride time by route and hour (from today's schedule) and typical waits from observed headways.
    sd = (datetime.fromtimestamp(now, NY_TZ) - timedelta(hours=3)).date()
    for r in leg.routes:
        ev = static.scheduled_stop_events(leg.from_stop, sd, [r]).sort_values("arrival_ts")
        if ev.empty:
            continue
        rides, hws = {}, {}
        ev["hour"] = (ev["arrival_sec"] // 3600) % 24
        ev["hw"] = ev["arrival_ts"].diff()
        for h, g in ev.groupby("hour"):
            vals = [_sched_ride(static, t, leg.from_stop, leg.to_stop, sd) for t in g["trip_id"].head(3)]
            vals = [v for v in vals if v]
            if vals:
                rides[str(int(h))] = float(np.median(vals))
            hw = g["hw"].dropna()
            if len(hw):
                hws[str(int(h))] = float(hw.median())
        m.sched_ride[r] = rides
        obs = store.arrivals(leg.from_stop, now - 30 * 86400, now, [r]).sort_values("arrival_ts")
        wait_by_hour = {}
        if len(obs) > 10:
            obs["hour"] = pd.to_datetime(obs["arrival_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.hour
            obs["hw"] = obs["arrival_ts"].diff()
            for h, g in obs.groupby("hour"):
                hw = g["hw"].dropna()
                hw = hw[(hw > 30) & (hw < 3600)]
                if len(hw) >= 5:
                    wait_by_hour[str(int(h))] = {"expected": float((hw ** 2).sum() / (2 * hw.sum())), "p90": float(np.quantile(hw, 0.9)), "n": int(len(hw))}
        for h, s in hws.items():
            wait_by_hour.setdefault(h, {"expected": s / 2.0, "p90": s, "n": 0})
        m.wait[r] = wait_by_hour
    return m


def fit_journey(store: Store, static: StaticGTFS, spec: JourneySpec, alerts_df, weather_daily, events_df,
                now: float | None = None, lookback_days: int = 30) -> tuple[JourneyModel, pd.DataFrame]:
    """Returns the fitted model and the concatenated training table (for export)."""
    now = float(now or datetime.now(NY_TZ).timestamp())
    legs, tables = [], []
    for i, leg in enumerate(spec.legs):
        tr = build_leg_training(store, static, leg, alerts_df, weather_daily, events_df, now, lookback_days)
        tr.insert(0, "leg", i)
        tr.insert(0, "journey_id", spec.id)
        tables.append(tr)
        legs.append(fit_leg(tr, leg, static, store, now))
    table = pd.concat(tables, ignore_index=True) if tables else pd.DataFrame()
    model = JourneyModel(spec.id, legs, datetime.fromtimestamp(now, NY_TZ).isoformat(), int(len(table)))
    return model, table


# --------------------------------------------------------------------------- #
# Live planning
# --------------------------------------------------------------------------- #
def _hhmm(ts: float) -> str:
    return datetime.fromtimestamp(ts, NY_TZ).strftime("%H:%M")


def _leg_candidates(leg: LegSpec, trains: list, now: float, earliest_board: float, horizon: float) -> list:
    out = []
    for t in trains:
        if t.route_id not in leg.routes:
            continue
        eta_from = t.eta_at(leg.from_stop)
        if eta_from is None or eta_from < earliest_board or eta_from > now + horizon:
            continue
        i = t.stops_until(leg.from_stop)
        eta_to = t.eta_at(leg.to_stop)
        j = t.stops_until(leg.to_stop)
        if eta_to is not None and j is not None and i is not None and j <= i:
            eta_to = None
        if eta_to is not None and eta_to <= eta_from + 30:   # feed ETAs out of order: don't trust the ride time
            eta_to = None
        out.append((t, eta_from, eta_to))
    out.sort(key=lambda x: x[1])
    return out


def _leg_typical_stats(lm: LegModel, leg: LegSpec, hour: int) -> tuple[float, float, float, str]:
    """Combined expected wait, p90 wait, scheduled ride, and representative route across ALL routes serving ``leg``."""
    h_key = str(int(hour))
    h_next = str((int(hour) + 1) % 24)
    waits = []
    scheds = []
    rep_route = leg.routes[0] if leg.routes else ""
    for r in leg.routes:
        w = lm.wait.get(r, {}).get(h_key) or lm.wait.get(r, {}).get(h_next)
        if w:
            waits.append((r, float(w.get("expected", 300.0)), float(w.get("p90", 600.0))))
        s = lm.sched_ride.get(r, {}).get(h_key) or lm.sched_ride.get(r, {}).get(h_next)
        if s:
            scheds.append((r, float(s)))
    if waits:
        # Independent combined arrivals across parallel routes: arrival rate sums across routes
        if len(waits) == 1:
            wait_exp, wait_p90 = waits[0][1], waits[0][2]
        else:
            wait_exp = 1.0 / sum(1.0 / max(w[1], 30.0) for w in waits)
            wait_p90 = 1.0 / sum(1.0 / max(w[2], 60.0) for w in waits)
        rep_route = waits[0][0]
    else:
        wait_exp, wait_p90 = 300.0, 600.0
    if scheds:
        sched = float(np.median([s[1] for s in scheds]))
        rep_route = scheds[0][0]
    else:
        sched = 600.0
    return wait_exp, wait_p90, sched, rep_route


def plan_journey(spec: JourneySpec, model: JourneyModel | None, trains: list, static: StaticGTFS, now: float,
                 alerts_df: pd.DataFrame | None = None, weather_daily: pd.DataFrame | None = None,
                 events_df: pd.DataFrame | None = None, horizon_sec: float = 3600.0, max_options: int = 6, learned=None) -> dict:
    """Enumerate catchable itineraries now and estimate each one's arrival window."""
    model = model or JourneyModel(spec.id, [LegModel(l.from_stop, l.to_stop, list(l.routes)) for l in spec.legs])
    local = datetime.fromtimestamp(now, NY_TZ)
    hour = local.hour
    options = []
    first = spec.legs[0]
    for t0, dep0, arr0 in _leg_candidates(first, trains, now, now - 30, horizon_sec)[:max_options + 2]:
        legs_out, ok = [], True
        t_cur, board_ts = t0, dep0
        lo_total, hi_total = 0.0, 0.0
        for li, leg in enumerate(spec.legs):
            lm = model.legs[li] if li < len(model.legs) else LegModel(leg.from_stop, leg.to_stop, list(leg.routes))
            margin = next_if_missed = None
            rep_route = leg.routes[0] if leg.routes else ""
            if li > 0:
                earliest = board_ts + leg.transfer_min * 60
                cands = _leg_candidates(leg, trains, now, earliest, horizon_sec + 1800)
                if cands:
                    t_cur, dep, arr = cands[0]
                    wait = dep - earliest
                    margin = dep - earliest
                    if len(cands) > 1:
                        next_if_missed = cands[1][1] - earliest
                    src = "feed"
                else:
                    ear_local = datetime.fromtimestamp(earliest, NY_TZ)
                    wait, _, _, rep_route = _leg_typical_stats(lm, leg, ear_local.hour)
                    dep, arr, src = earliest + wait, None, "typical"
                    t_cur = None
                transfer = leg.transfer_min * 60
            else:
                dep, arr, src, wait, transfer = dep0, arr0, "feed", dep0 - now, 0.0
            if src == "feed" and arr is None:
                src = "model"
            dep_local = datetime.fromtimestamp(dep, NY_TZ)
            leg_hour, leg_period = dep_local.hour, _period(dep_local.hour, dep_local.weekday())
            route = t_cur.route_id if t_cur else rep_route
            feats = features_at(dep, route, (t_cur.lateness_sec if t_cur and t_cur.started else 0.0), alerts_df, weather_daily, events_df)
            sched = (lm.sched_ride.get(route, {}).get(str(leg_hour))
                     or lm.sched_ride.get(route, {}).get(str((leg_hour + 1) % 24))
                     or _fallback_sched(static, leg, route, dep))
            excess = lm.excess(feats)
            ride_model = (sched + excess) if sched else None
            ride_feed = (arr - dep) if arr else None
            if ride_feed and ride_model:
                ride = 0.5 * (ride_feed + ride_model)
            else:
                ride = ride_feed or ride_model or 600.0
            p10, p90 = lm.spread(route, leg_period)
            learned_used = False
            if learned is not None and t_cur is not None and t_cur.started:
                try:
                    lp_to = learned.predict(t_cur, leg.to_stop, feed_spread=240.0)
                    lp_from = learned.predict(t_cur, leg.from_stop, feed_spread=180.0) if t_cur.stops_until(leg.from_stop) not in (None, 0) else None
                except Exception:
                    lp_to = lp_from = None
                if lp_to is not None:
                    if lp_from is not None and li == 0:
                        dep = max(now, lp_from["eta_ts"]); wait = dep - now
                    ride = max(60.0, lp_to["eta_ts"] - dep)
                    p10, p90 = lp_to["lo_ts"] - lp_to["eta_ts"], lp_to["hi_ts"] - lp_to["eta_ts"]
                    src, learned_used = "learned", True
            dest_in_feed = bool(t_cur is not None and t_cur.eta_at(leg.to_stop) is not None)
            warning = None
            if t_cur is not None and not dest_in_feed:
                i_from = t_cur.stops_until(leg.from_stop)
                if i_from is not None and i_from < len(t_cur.stops) - 1:
                    warning = (f"the feed does not list {leg.to_name or leg.to_stop} among this {route} train's remaining stops "
                               f"(reroute, skip-stop or short turn?); ride time uses the schedule")
                elif i_from is not None:
                    warning = f"{leg.from_name or leg.from_stop} is the last stop the feed lists for this {route} train (it may terminate there); ride time uses the schedule"
            legs_out.append({"leg": li, "route_id": route, "trip_id": t_cur.trip_id if t_cur else None, "from": leg.from_stop, "to": leg.to_stop,
                             "dest_in_feed": dest_in_feed, "warning": warning, "connection_margin_sec": margin, "next_if_missed_sec": next_if_missed,
                             "connection_risk": (None if margin is None else ("tight" if margin < 90 else "ok")),
                             "from_name": leg.from_name, "to_name": leg.to_name, "board_ts": dep, "arrive_ts": dep + ride,
                             "wait_sec": wait, "transfer_sec": transfer, "ride_sec": ride, "ride_feed_sec": ride_feed, "ride_model_sec": ride_model,
                             "sched_ride_sec": sched, "excess_pred_sec": excess, "ride_source": src, "ride_lo_sec": ride + p10, "ride_hi_sec": ride + p90,
                             "train_lateness_sec": (t_cur.lateness_sec if t_cur and t_cur.started else None),
                             "train_now_at": static.stop_name(t_cur.next_stop_id) if t_cur and t_cur.next_stop_id else None,
                             "features": feats, "learned": learned_used})
            lo_total += p10; hi_total += p90
            board_ts = dep + ride
        opt_dep = legs_out[0]["board_ts"] if legs_out else dep0
        total = board_ts - now
        risks = [l for l in legs_out if l["connection_risk"] == "tight"]
        warnings = [l["warning"] for l in legs_out if l["warning"]]
        options.append({"depart_ts": opt_dep, "arrive_ts": board_ts, "total_sec": total, "total_lo_sec": total + lo_total, "total_hi_sec": total + hi_total,
                        "wait_sec": opt_dep - now, "legs": legs_out, "routes": [l["route_id"] for l in legs_out],
                        "tight_connection": bool(risks), "warnings": warnings,
                        "summary": f"Leave in {max(0, (opt_dep - now)) / 60:.0f} min on the {legs_out[0]['route_id']}: arrive {_hhmm(board_ts)} "
                                   f"({total / 60:.0f} min, range {(total + lo_total) / 60:.0f}-{(total + hi_total) / 60:.0f})"})
    options.sort(key=lambda o: o["arrive_ts"])
    best = options[0] if options else None
    # Typical (schedule + history) figure for comparison across all routes serving each leg.
    typical = 0.0
    for li, leg in enumerate(spec.legs):
        lm = model.legs[li] if li < len(model.legs) else LegModel(leg.from_stop, leg.to_stop, list(leg.routes))
        w, _, s, _ = _leg_typical_stats(lm, leg, hour)
        typical += w + s + leg.transfer_min * 60
    return {"id": spec.id, "label": spec.label, "legs": [l.as_dict() for l in spec.legs], "options": options[:max_options],
            "best": best, "typical_total_sec": typical, "model": {"fitted_at": model.fitted_at, "n_samples": model.n_samples,
            "coef": {li: lm.coef for li, lm in enumerate(model.legs)}},
            "stringline": stringline_data(spec, trains, static, now, horizon_sec)}


def _fallback_sched(static: StaticGTFS, leg: LegSpec, route: str, ts: float) -> float | None:
    sd = (datetime.fromtimestamp(ts, NY_TZ) - timedelta(hours=3)).date()
    ev = static.scheduled_stop_events(leg.from_stop, sd, [route])
    for t in ev["trip_id"].head(5):
        v = _sched_ride(static, t, leg.from_stop, leg.to_stop, sd)
        if v:
            return v
    return None


def stringline_data(spec: JourneySpec, trains: list, static: StaticGTFS, now: float, horizon_sec: float) -> list[dict]:
    """Per leg: ordered stops and each live train's (stop index, ETA) points for a time-distance chart."""
    out = []
    for li, leg in enumerate(spec.legs):
        idx = {s: i for i, s in enumerate(leg.stops)}
        lines = []
        for t in trains:
            if t.route_id not in leg.routes:
                continue
            pts = [(idx[s], eta) for s, eta in t.stops if s in idx and eta <= now + horizon_sec + 900]
            if len(pts) >= 2:
                lines.append({"trip_id": t.trip_id, "route_id": t.route_id, "points": pts, "lateness_sec": t.lateness_sec if t.started else None})
        out.append({"leg": li, "stops": [{"stop_id": s, "name": static.stop_name(s)} for s in leg.stops], "trains": lines})
    return out


# --------------------------------------------------------------------------- #
# Route choice and leave-by planning
# --------------------------------------------------------------------------- #
def od_key(spec: JourneySpec) -> tuple[str, str]:
    """Origin and destination station names: alternatives for the same pair are compared together."""
    return (spec.legs[0].from_name or spec.legs[0].from_stop, spec.legs[-1].to_name or spec.legs[-1].to_stop)


def compare_alternatives(plans: list[dict], specs: list[JourneySpec]) -> list[dict]:
    """Group journey plans by origin/destination and rank the alternatives by predicted arrival now."""
    by_id = {sp.id: sp for sp in specs}
    groups: dict[tuple, list] = {}
    for p in plans:
        sp = by_id.get(p.get("id"))
        if sp is None or p.get("error"):
            continue
        groups.setdefault(od_key(sp), []).append(p)
    out = []
    for (o, d), ps in groups.items():
        if len(ps) < 2:
            continue
        ranked = sorted([p for p in ps if p.get("best")], key=lambda p: p["best"]["arrive_ts"])
        if not ranked:
            continue
        best = ranked[0]
        alts = []
        for p in ranked:
            b = p["best"]
            alts.append({"id": p["id"], "label": p["label"], "arrive_ts": b["arrive_ts"], "total_sec": b["total_sec"], "depart_ts": b["depart_ts"],
                         "range_sec": b["total_hi_sec"] - b["total_lo_sec"], "routes": b["routes"], "tight_connection": b.get("tight_connection", False),
                         "warnings": b.get("warnings", []), "typical_total_sec": p.get("typical_total_sec"),
                         "vs_best_sec": b["arrive_ts"] - best["best"]["arrive_ts"]})
        margin = alts[1]["vs_best_sec"] if len(alts) > 1 else None
        confident = margin is not None and margin > 0.5 * max(alts[0]["range_sec"], 60)
        typical_best = min((a for a in alts if a["typical_total_sec"]), key=lambda a: a["typical_total_sec"], default=None)
        out.append({"origin": o, "destination": d, "best_id": best["id"], "best_label": best["label"], "alternatives": alts,
                    "margin_sec": margin, "confident": bool(confident),
                    "typical_best_id": typical_best["id"] if typical_best else None,
                    "recommendation": (f"Take the {best['label']}: arrives {_hhmm(best['best']['arrive_ts'])}, "
                                       + (f"{margin / 60:.0f} min ahead of the next option" if margin else "only option with a catchable train")
                                       + ("" if confident or margin is None else " (close call: the ranges overlap)")
                                       + (f"; usually the {typical_best['label']} is faster at this hour" if typical_best and typical_best["id"] != best["id"] else ""))})
    return out


def leave_by(spec: JourneySpec, model: JourneyModel | None, arrive_by_ts: float, now: float, confidence: float = 0.9) -> dict:
    """Latest departure from the origin platform to arrive by ``arrive_by_ts`` with the given confidence,
    evaluating each leg's wait, schedule and excess at its estimated departure time across all routes serving the leg."""
    model = model or JourneyModel(spec.id, [LegModel(l.from_stop, l.to_stop, list(l.routes)) for l in spec.legs])

    def _eval_from(start_ts: float) -> tuple[float, float, list[dict]]:
        total_typ, total_cons, legs = 0.0, 0.0, []
        t_cur = start_ts
        for li, leg in enumerate(spec.legs):
            lm = model.legs[li] if li < len(model.legs) else LegModel(leg.from_stop, leg.to_stop, list(leg.routes))
            local = datetime.fromtimestamp(t_cur, NY_TZ)
            hour, period = local.hour, _period(local.hour, local.weekday())
            wait_exp, wait_p90, sched, rep_route = _leg_typical_stats(lm, leg, hour)
            excess = lm.excess({"peak": float(hour in PEAK_HOURS and local.weekday() < 5), "weekend": float(local.weekday() >= 5)})
            spreads = [lm.spread(r, period) for r in leg.routes] or [lm.spread(rep_route, period)]
            p90 = float(np.median([s[1] for s in spreads]))
            walk = leg.transfer_min * 60
            typ = wait_exp + walk + sched + excess
            cons = (wait_p90 if confidence >= 0.85 else wait_exp) + walk + sched + excess + (p90 if confidence >= 0.85 else 0.5 * p90)
            total_typ += typ; total_cons += cons
            legs.append({"route": "/".join(leg.routes) if len(leg.routes) > 1 else rep_route, "wait_sec": wait_exp, "wait_p90_sec": wait_p90,
                         "walk_sec": walk, "ride_sec": sched + excess, "ride_p90_extra_sec": p90, "depart_hour": hour})
            t_cur += cons
        return total_typ, total_cons, legs

    # Fixed-point pass: evaluate first at arrive_by_ts to estimate trip duration, then re-evaluate at actual departure time
    total_typ, total_cons, legs = _eval_from(arrive_by_ts)
    est_dep = arrive_by_ts - total_cons
    for _ in range(2):
        total_typ, total_cons, legs = _eval_from(est_dep)
        new_dep = arrive_by_ts - total_cons
        if abs(new_dep - est_dep) < 60.0:
            est_dep = new_dep
            break
        est_dep = new_dep
    leave_ts = arrive_by_ts - total_cons
    return {"arrive_by_ts": arrive_by_ts, "leave_by_ts": leave_ts, "typical_total_sec": total_typ, "conservative_total_sec": total_cons,
            "confidence": confidence, "minutes_until_leave": (leave_ts - now) / 60.0, "legs": legs,
            "text": f"To arrive by {_hhmm(arrive_by_ts)} with {confidence:.0%} confidence, be on the platform by {_hhmm(leave_ts)} "
                    f"({total_cons / 60:.0f} min budget; a typical trip takes {total_typ / 60:.0f} min)"}


# --------------------------------------------------------------------------- #
# Exact joint bimodal transfer-catch risk (mirrors Swift TransferRisk)
# --------------------------------------------------------------------------- #
class TransferRisk:
    """Exact analytical transfer-catch probabilities, bimodal arrival expectation/quantiles, and arrive-by probability.

    Models each leg's arrival distribution as a continuous two-piece normal anchored at ``p50`` with lower/upper
    half-scales ``(p50 - p10) / z_0.9`` and ``(p90 - p50) / z_0.9`` (preserving asymmetric right-skewed delay tails),
    matching ``TransferRisk`` in ``ios/WhichWay/WhichWay/Core/Planner.swift`` bit-for-bit.
    """

    Z90 = 1.2815515655446004
    SQRT_2PI = math.sqrt(2.0 * math.pi)
    DEFAULT_FALLBACK_HEADWAY_SEC = 480.0

    @staticmethod
    def normal_cdf(x: float) -> float:
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

    @classmethod
    def _window_cdf(cls, x: float, p10: float, p50: float, p90: float, extra_std: float = 0.0) -> float:
        p10, p90 = min(p10, p50), max(p90, p50)
        base = (p50 - p10) / cls.Z90 if x <= p50 else (p90 - p50) / cls.Z90
        sigma = math.hypot(max(0.0, base), max(0.0, extra_std))
        if sigma <= 1e-9:
            return 0.0 if x < p50 else 1.0
        return cls.normal_cdf((x - p50) / sigma)

    @classmethod
    def _window_mean(cls, p10: float, p50: float, p90: float) -> float:
        p10, p90 = min(p10, p50), max(p90, p50)
        sm = max(0.0, (p50 - p10) / cls.Z90)
        sp = max(0.0, (p90 - p50) / cls.Z90)
        return p50 + (sp - sm) / cls.SQRT_2PI

    @classmethod
    def arrive_by_prob(cls, components: list[dict], deadline_ts: float) -> float:
        """Exact ``P(A <= deadline_ts)`` for a list of ``{"prob", "p10", "p50", "p90"}`` mixture components."""
        total = 0.0
        for c in components:
            p = float(c["prob"])
            if p > 0.0:
                total += p * cls._window_cdf(deadline_ts, float(c["p10"]), float(c["p50"]), float(c["p90"]))
        return min(max(total, 0.0), 1.0)

    @classmethod
    def _mixture_quantile(cls, components: list[dict], q: float) -> float:
        lo = min(c["p10"] - 6.0 * max((c["p50"] - c["p10"]) / cls.Z90, 30.0) for c in components)
        hi = max(c["p90"] + 6.0 * max((c["p90"] - c["p50"]) / cls.Z90, 30.0) for c in components)
        for _ in range(64):
            mid = 0.5 * (lo + hi)
            if cls.arrive_by_prob(components, mid) < q:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    @classmethod
    def evaluate(
        cls,
        leg1_arrive: tuple[float, float, float],
        walk_sec: float,
        connections: list[dict],
        *,
        walk_std_sec: float = 0.0,
        standing_catch_sec: float = 0.0,
        fallback_headway_sec: float | None = None,
        arrive_by_ts: float | None = None,
    ) -> dict | None:
        """Evaluate joint transfer catch probabilities and final arrival mixture.

        ``leg1_arrive``: ``(p10, p50, p90)`` arrival timestamps of leg 1 at the transfer station.
        ``connections``: list of ``{"board_ts": float, "arrive_p10": float, "arrive_p50": float, "arrive_p90": float,
        "board_std_sec"?: float, "id"?: str, "route"?: str}``.
        """
        if not connections:
            return None
        ordered = sorted(connections, key=lambda c: float(c["board_ts"]))
        w_sec = max(0.0, float(walk_sec))
        w_std = max(0.0, float(walk_std_sec))
        grace = max(0.0, float(standing_catch_sec))
        r10 = float(leg1_arrive[0]) + w_sec
        r50 = float(leg1_arrive[1]) + w_sec
        r90 = float(leg1_arrive[2]) + w_sec
        r10, r90 = min(r10, r50), max(r90, r50)

        probs: list[float] = []
        prev_cum = 0.0
        for c in ordered:
            deadline = float(c["board_ts"]) + grace
            b_std = max(0.0, float(c.get("board_std_sec", 0.0) or 0.0))
            extra_std = math.hypot(w_std, b_std)
            cum = max(prev_cum, min(1.0, cls._window_cdf(deadline, r10, r50, r90, extra_std=extra_std)))
            probs.append(max(0.0, cum - prev_cum))
            prev_cum = cum
        miss_all = max(0.0, 1.0 - prev_cum)

        if fallback_headway_sec is not None and fallback_headway_sec > 0:
            inferred_hw = float(fallback_headway_sec)
        elif len(ordered) >= 2:
            gaps = sorted(
                float(ordered[i]["board_ts"]) - float(ordered[i - 1]["board_ts"])
                for i in range(1, len(ordered))
                if float(ordered[i]["board_ts"]) - float(ordered[i - 1]["board_ts"]) > 30.0
            )
            inferred_hw = gaps[len(gaps) // 2] if gaps else cls.DEFAULT_FALLBACK_HEADWAY_SEC
        else:
            inferred_hw = cls.DEFAULT_FALLBACK_HEADWAY_SEC

        components: list[dict] = []
        for p, c in zip(probs, ordered):
            if p > 0.0:
                a50 = float(c["arrive_p50"])
                a10 = min(float(c.get("arrive_p10", a50)), a50)
                a90 = max(float(c.get("arrive_p90", a50)), a50)
                components.append({"prob": p, "p10": a10, "p50": a50, "p90": a90})
        if miss_all > 1e-12:
            last = ordered[-1]
            a50 = float(last["arrive_p50"]) + inferred_hw
            a10 = min(float(last.get("arrive_p10", last["arrive_p50"])) + inferred_hw, a50)
            a90 = max(float(last.get("arrive_p90", last["arrive_p50"])) + inferred_hw, a50)
            components.append({"prob": miss_all, "p10": a10, "p50": a50, "p90": a90})

        total_p = sum(c["prob"] for c in components)
        if total_p > 0:
            for c in components:
                c["prob"] /= total_p

        expected = sum(c["prob"] * cls._window_mean(c["p10"], c["p50"], c["p90"]) for c in components)
        p10 = cls._mixture_quantile(components, 0.1)
        p50 = cls._mixture_quantile(components, 0.5)
        p90 = cls._mixture_quantile(components, 0.9)
        return {
            "catch_probs": probs,
            "catch_first_prob": probs[0],
            "miss_all_prob": miss_all,
            "expected_arrive_ts": expected,
            "p10_arrive_ts": min(p10, p50),
            "p50_arrive_ts": p50,
            "p90_arrive_ts": max(p90, p50),
            "components": components,
            "arrive_by_prob": cls.arrive_by_prob(components, float(arrive_by_ts)) if arrive_by_ts is not None else None,
        }
