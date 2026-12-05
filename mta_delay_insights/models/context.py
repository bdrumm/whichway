"""Vectorised context lookups for the arrival model: time patterns, hourly weather, alerts, events.

Every helper takes an array of epoch timestamps (and, where it matters, the route of each row) and
returns one value per row, so the feature builder can label millions of rows without a Python loop
per row. The same objects serve single rows at prediction time.

* :func:`time_features` — hour (cyclic and plain), weekday, service day type (weekday / Saturday /
  Sunday-or-holiday, matching actual MTA holiday schedules or a GTFS calendar override), time band.
* :class:`WeatherHourly` — Open-Meteo hourly rows (temperature, precipitation this hour, over the
  last three hours, and causal trailing 24h precipitation & heat, snow, wind, weather-code group);
  NaN where no hour is within reach.
* :class:`AlertTimeline` — unplanned and planned service alerts as [start, end] intervals per route:
  how many are active, the cause and age of the newest one, how many are active network-wide. Built
  from the live alert schema or from the data.ny.gov archive, tracking **disjoint** coverage intervals
  so blackout gaps return NaN rather than silent "no alert", and open-ended live snapshots always
  cover ``now`` and align expiry (+10800 s) with :mod:`realtime.status`.
* :class:`EventTimeline` — holiday flag and weighted counts of venue, street and news events around
  the moment (±2 h), with explicit coverage bounds (NaN outside coverage instead of silent 0.0).
* :class:`NWSTimeline` — any / severe National Weather Service alert active, with explicit coverage
  bounds (NaN outside coverage instead of silent 0.0).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

import numpy as np
import pandas as pd

from ..sources import alerts as alerts_src
from ..sources import events as events_src
from ..sources.gtfs_static import NY_TZ

PEAK_HOURS = {7, 8, 9, 16, 17, 18, 19}
BANDS = ["night", "am_peak", "midday", "pm_peak", "evening", "weekend_day", "weekend_night"]
CAUSES = ["none", "signal", "track", "police", "medical", "mechanical", "crowding", "weather", "other"]
CAUSE_CODE = {c: i for i, c in enumerate(CAUSES)}
# live classifier categories -> coarse cause code
_CAUSE_ALIAS = {"rolling_stock": "mechanical", "switch": "track", "person_on_track": "police", "fire_smoke": "other",
                "obstruction": "track", "signal": "signal", "track": "track", "police": "police", "medical": "medical",
                "mechanical": "mechanical", "crowding": "crowding", "weather": "weather"}
WCODE_GROUPS = [(0, 0, 0), (1, 3, 1), (45, 48, 2), (51, 57, 3), (61, 67, 4), (71, 77, 5), (80, 82, 4), (85, 86, 5), (95, 99, 6)]

# Actual MTA New York City Transit subway service schedules on US federal holidays:
# - Weekday (0): Veterans Day, Columbus Day, Juneteenth
# - Saturday (1): MLK Day, Presidents' Day
# - Sunday (2): New Year's Day, Memorial Day, Independence Day, Labor Day, Thanksgiving, Christmas Day
MTA_WEEKDAY_HOLIDAYS = frozenset({"Veterans Day", "Columbus Day", "Juneteenth"})
MTA_SATURDAY_HOLIDAYS = frozenset({"MLK Day", "Presidents' Day"})
MTA_SUNDAY_HOLIDAYS = frozenset({"New Year's Day", "Memorial Day", "Independence Day", "Labor Day", "Thanksgiving", "Christmas Day"})

LIVE_ALERT_OPEN_END_SEC = 10800.0      # 3 h, aligned with realtime/status.py:active_alerts
COLLECTED_ALERT_GRACE_SEC = 1200.0     # 20 min after last poll that observed a collected alert


def cause_code(c) -> int:
    if not isinstance(c, str):
        return 0
    c = c.lower()
    for name, alias in _CAUSE_ALIAS.items():
        if name in c:
            return CAUSE_CODE[alias]
    return CAUSE_CODE["other"] if c and c != "none" and c != "unknown" else 0


def _local(ts: np.ndarray) -> pd.DatetimeIndex:
    return pd.to_datetime(np.asarray(ts, dtype=float), unit="s", utc=True).tz_convert(NY_TZ)


def holiday_dates(years) -> set[date]:
    out: set[date] = set()
    for y in set(int(y) for y in years):
        out |= set(events_src.us_federal_holidays(y).keys())
    return out


def holiday_daytype_map(years) -> dict[date, int]:
    """Map US federal holiday dates in ``years`` to MTA subway service daytype (0=weekday, 1=Saturday, 2=Sunday)."""
    out: dict[date, int] = {}
    for y in set(int(y) for y in years):
        for d, name in events_src.us_federal_holidays(y).items():
            if name in MTA_WEEKDAY_HOLIDAYS:
                out[d] = 0
            elif name in MTA_SATURDAY_HOLIDAYS:
                out[d] = 1
            else:
                out[d] = 2
    return out


class GTFSDaytypeLookup:
    """Picklable, cached ``date -> daytype (0/1/2 or None)`` override from a StaticGTFS, GTFSCache, or callable."""

    def __init__(self, static_or_fn):
        self.static_or_fn = static_or_fn
        self._cache: dict[date, int | None] = {}

    def __getstate__(self) -> dict:
        return {"static_or_fn": self.static_or_fn, "_cache": dict(self._cache)}

    def __setstate__(self, state: dict) -> None:
        self.static_or_fn = state.get("static_or_fn")
        self._cache = dict(state.get("_cache") or {})

    def _resolve(self, d: date):
        sf = self.static_or_fn
        if sf is None:
            return None
        if callable(sf):
            return sf(d)
        if hasattr(sf, "static_for"):
            return sf.static_for(d)
        return sf

    @staticmethod
    def _infer_from_static(st, d: date) -> int | None:
        if st is None:
            return None
        if hasattr(st, "service_daytype"):
            try:
                v = st.service_daytype(d)
                if v in (0, 1, 2):
                    return int(v)
            except Exception:
                pass
        try:
            active = st.active_services(d)
        except Exception:
            return None
        if not active:
            return None
        cal = getattr(st, "calendar", None)
        if cal is not None and len(cal):
            sub = cal[cal["service_id"].isin(active)]
            if len(sub):
                is_sun = (sub["sunday"].astype(str) == "1").any() and not (sub["monday"].astype(str) == "1").any()
                is_sat = (sub["saturday"].astype(str) == "1").any() and not (sub["monday"].astype(str) == "1").any()
                is_wk = any((sub[c].astype(str) == "1").any() for c in ("monday", "tuesday", "wednesday", "thursday", "friday"))
                if is_wk:
                    return 0
                if is_sun and not is_sat:
                    return 2
                if is_sat and not is_sun:
                    return 1
        joined = " ".join(str(s).lower() for s in active)
        if "sunday" in joined or "_sun" in joined:
            return 2
        if "saturday" in joined or "_sat" in joined:
            return 1
        if "weekday" in joined or "_wkd" in joined:
            return 0
        return None

    def __call__(self, d: date) -> int | None:
        if d not in self._cache:
            self._cache[d] = self._infer_from_static(self._resolve(d), d)
        return self._cache[d]


def gtfs_daytype_lookup(static_or_fn) -> Callable[[date], int | None]:
    """Build a picklable cached ``date -> daytype (0/1/2 or None)`` override from a StaticGTFS, GTFSCache, or callable."""
    return GTFSDaytypeLookup(static_or_fn)


def band_of(hour: int, weekday: int) -> int:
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


def time_features(ts: np.ndarray, *, calendar_daytype: Callable[[date], int | None] | dict[date, int] | None = None) -> pd.DataFrame:
    """Calendar features per timestamp (NY local time), using MTA holiday service daytypes or GTFS override."""
    loc = _local(ts)
    n = len(loc)
    if n == 0:
        return pd.DataFrame({c: np.zeros(0, dtype=float) for c in
                             ("hour_sin", "hour_cos", "hour", "dow", "daytype", "band", "weekend", "holiday", "peak")})
    hour = loc.hour.values
    minute = loc.minute.values
    wd = loc.weekday.values
    years = set(loc.year.unique().tolist())
    hol_map = holiday_daytype_map(years)
    dates = loc.date

    # Resolve per-unique-date daytype & holiday once (O(n_days) instead of O(n_rows))
    uniq_dates = list(dict.fromkeys(dates))
    dt_by_date: dict[date, int] = {}
    hol_by_date: dict[date, bool] = {}
    cal_get = calendar_daytype.get if isinstance(calendar_daytype, dict) else calendar_daytype
    for d in uniq_dates:
        is_h = d in hol_map
        hol_by_date[d] = is_h
        ov = cal_get(d) if cal_get is not None else None
        if ov in (0, 1, 2):
            dt_by_date[d] = int(ov)
        else:
            w = d.weekday()
            if w == 6:
                dt_by_date[d] = 2
            elif w == 5:
                dt_by_date[d] = 1
            elif is_h:
                dt_by_date[d] = hol_map[d]
            else:
                dt_by_date[d] = 0

    is_hol = np.fromiter((hol_by_date[d] for d in dates), dtype=bool, count=n)
    daytype = np.fromiter((dt_by_date[d] for d in dates), dtype=int, count=n)
    h = hour + minute / 60.0
    # Weekend bands apply whenever MTA runs Saturday (1) or Sunday (2) schedule; weekday bands on weekday schedule (0)
    band = np.where(daytype >= 1, np.where((hour >= 7) & (hour <= 21), 5, 6),
                    np.where(hour < 6, 0, np.where(hour <= 9, 1, np.where(hour <= 15, 2, np.where(hour <= 19, 3, 4)))))
    peak = np.isin(hour, list(PEAK_HOURS)) & (daytype == 0)
    return pd.DataFrame({"hour_sin": np.sin(2 * np.pi * h / 24), "hour_cos": np.cos(2 * np.pi * h / 24), "hour": h,
                         "dow": wd.astype(float), "daytype": daytype.astype(float), "band": band.astype(float),
                         "weekend": (wd >= 5).astype(float), "holiday": is_hol.astype(float),
                         "peak": peak.astype(float)})


def _active_count(starts: np.ndarray, ends: np.ndarray, ts: np.ndarray, weights: np.ndarray | None = None) -> np.ndarray:
    """Number (or weight) of intervals [s, e] that contain each t: #{s <= t} - #{e < t} (valid since e >= s)."""
    if len(starts) == 0:
        return np.zeros(len(ts))
    if weights is None:
        return (np.searchsorted(np.sort(starts), ts, side="right") - np.searchsorted(np.sort(ends), ts, side="left")).astype(float)
    os_ = np.argsort(starts)
    oe = np.argsort(ends)
    cs = np.concatenate([[0.0], np.cumsum(weights[os_])])
    ce = np.concatenate([[0.0], np.cumsum(weights[oe])])
    return cs[np.searchsorted(starts[os_], ts, side="right")] - ce[np.searchsorted(ends[oe], ts, side="left")]


def _coalesce_intervals(intervals: list[tuple[float, float]], gap: float = 3600.0) -> list[tuple[float, float]]:
    """Sort and merge intervals that overlap or sit within ``gap`` seconds; preserve genuine blackout gaps."""
    clean = sorted((float(lo), float(hi)) for lo, hi in intervals if np.isfinite(lo) and np.isfinite(hi) and hi >= lo)
    if not clean:
        return []
    merged: list[tuple[float, float]] = [clean[0]]
    for lo, hi in clean[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + gap:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _in_any_interval(ts: np.ndarray, intervals: list[tuple[float, float]]) -> np.ndarray:
    """Boolean mask: True where ``ts`` lies inside at least one ``[lo, hi]`` interval."""
    if not intervals:
        return np.zeros(len(ts), dtype=bool)
    ok = np.zeros(len(ts), dtype=bool)
    for lo, hi in intervals:
        ok |= (ts >= lo) & (ts <= hi)
    return ok


# ----------------------------------------------------------------------------- weather

@dataclass
class WeatherHourly:
    hour_ts: np.ndarray = field(default_factory=lambda: np.zeros(0))
    cols: dict = field(default_factory=dict)
    COLUMNS = ("temp_c", "precip_hr_mm", "precip_3h_mm", "snow_cm", "wind_kmh", "wcode_group")
    CAUSAL_DAILY_COLUMNS = ("precip_24h_mm", "heat_24h")

    @classmethod
    def from_frame(cls, df: pd.DataFrame | None) -> "WeatherHourly":
        w = cls()
        if df is None or df.empty or ("ts" not in df and "ts_epoch" not in df):
            return w
        d = df.copy()
        if "ts_epoch" in d.columns and pd.to_numeric(d["ts_epoch"], errors="coerce").notna().any():
            d["_ts"] = pd.to_numeric(d["ts_epoch"], errors="coerce")
        else:
            ts = pd.to_datetime(d["ts"])
            if ts.dt.tz is None:
                ts = ts.dt.tz_localize(NY_TZ, ambiguous="NaT", nonexistent="shift_forward")
            d["_ts"] = ts.map(lambda x: x.timestamp() if pd.notna(x) else np.nan)
        d = d.dropna(subset=["_ts"]).drop_duplicates("_ts", keep="last").sort_values("_ts")
        if d.empty:
            return w
        hts = d["_ts"].values.astype(float)
        w.hour_ts = hts
        precip = pd.to_numeric(d.get("precip_mm"), errors="coerce").fillna(0.0).values.astype(float)
        temp = pd.to_numeric(d.get("temp_c"), errors="coerce").values.astype(float)
        code = pd.to_numeric(d.get("weather_code"), errors="coerce").fillna(0).values.astype(float)
        grp = np.zeros(len(code))
        for lo, hi, g in WCODE_GROUPS:
            grp[(code >= lo) & (code <= hi)] = g

        # Strictly causal time-windowed trailing 3h & 24h rolling statistics (no future lookahead!)
        cs_p = np.concatenate([[0.0], np.cumsum(precip)])
        lo3 = np.searchsorted(hts, hts - 2 * 3600.0 - 1.0, side="left")
        idx = np.arange(len(hts)) + 1
        precip_3h = cs_p[idx] - cs_p[lo3]

        lo24 = np.searchsorted(hts, hts - 23 * 3600.0 - 1.0, side="left")
        precip_24h = np.minimum(cs_p[idx] - cs_p[lo24], 30.0)
        # Causal trailing 24h max temperature (O(N) monotonic deque over trailing 24h window)
        tmax_24h = np.full(len(hts), np.nan)
        from collections import deque
        dq: deque[int] = deque()
        for i in range(len(hts)):
            win_lo = lo24[i]
            while dq and dq[0] < win_lo:
                dq.popleft()
            v = temp[i]
            if np.isfinite(v):
                while dq and temp[dq[-1]] <= v:
                    dq.pop()
                dq.append(i)
            if dq:
                tmax_24h[i] = temp[dq[0]]
        heat_24h = np.where(np.isfinite(tmax_24h), (tmax_24h >= 32.0).astype(float), np.nan)

        w.cols = {"temp_c": temp, "precip_hr_mm": precip, "precip_3h_mm": precip_3h,
                  "snow_cm": pd.to_numeric(d.get("snow_cm"), errors="coerce").fillna(0.0).values.astype(float),
                  "wind_kmh": pd.to_numeric(d.get("wind_kmh"), errors="coerce").values.astype(float),
                  "wcode_group": grp, "precip_24h_mm": precip_24h, "heat_24h": heat_24h}
        return w

    @property
    def ready(self) -> bool:
        return len(self.hour_ts) > 0

    def at(self, ts: np.ndarray, *, include_causal_24h: bool = False) -> pd.DataFrame:
        ts = np.asarray(ts, dtype=float)
        cols = self.COLUMNS + (self.CAUSAL_DAILY_COLUMNS if include_causal_24h else ())
        if not self.ready:
            return pd.DataFrame({c: np.full(len(ts), np.nan) for c in cols})
        i = np.searchsorted(self.hour_ts, ts, side="right") - 1
        ok = (i >= 0) & (ts - self.hour_ts[np.clip(i, 0, len(self.hour_ts) - 1)] < 2 * 3600)
        i = np.clip(i, 0, len(self.hour_ts) - 1)
        return pd.DataFrame({c: np.where(ok, self.cols[c][i], np.nan) for c in cols})


# ----------------------------------------------------------------------------- alerts

@dataclass
class AlertTimeline:
    start: np.ndarray = field(default_factory=lambda: np.zeros(0))
    end: np.ndarray = field(default_factory=lambda: np.zeros(0))
    routes: list = field(default_factory=list)          # set of routes or None (all)
    cause: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=int))
    planned: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    coverage_intervals: list[tuple[float, float]] | None = None
    COLUMNS = ("alert_active", "alert_n", "planned_active", "cause_code", "alert_age_min", "net_alert_n")

    @property
    def coverage(self) -> tuple[float, float] | None:
        if not self.coverage_intervals:
            return None
        return (min(lo for lo, _ in self.coverage_intervals), max(hi for _, hi in self.coverage_intervals))

    @coverage.setter
    def coverage(self, value: tuple[float, float] | list[tuple[float, float]] | None) -> None:
        if value is None:
            self.coverage_intervals = None
        elif isinstance(value, list):
            self.coverage_intervals = _coalesce_intervals(value) or None
        else:
            self.coverage_intervals = [(float(value[0]), float(value[1]))]

    @classmethod
    def from_live(cls, alerts_df: pd.DataFrame | None, coverage: tuple[float, float] | None = None, *,
                  now: float | None = None, disjoint_coverage: list[tuple[float, float]] | None = None) -> "AlertTimeline":
        t = cls()
        if disjoint_coverage is not None:
            t.coverage_intervals = _coalesce_intervals(disjoint_coverage) or None
        elif coverage is not None:
            t.coverage_intervals = [(float(coverage[0]), float(coverage[1]))]
        if alerts_df is None:
            return t
        if alerts_df.empty:
            if t.coverage_intervals is None and now is not None:
                # Explicit live snapshot with 0 active alerts: known "no alerts" around now
                t.coverage_intervals = [(float(now) - 3600.0, float(now) + 60.0)]
            return t
        a = alerts_df
        kinds = np.array([alerts_src.alert_kind(x, h) for x, h in zip(a["alert_type"], a["header"])])
        start = pd.to_numeric(a["active_start"], errors="coerce")
        upd = pd.to_numeric(a.get("updated_at", pd.Series(index=a.index, dtype=float)), errors="coerce")
        seen = pd.to_numeric(a.get("last_seen_ts", pd.Series(index=a.index, dtype=float)), errors="coerce")
        start = start.fillna(pd.to_numeric(a.get("created_at"), errors="coerce")).fillna(upd)
        # Open-ended alerts:
        # - Collected rows with last_seen_ts: ended 20 min after the last poll that saw them
        # - Live feed snapshot rows (no last_seen_ts): active for +3 h (+10800 s), aligned with status.py
        fallback_end = np.where(seen.notna(), seen + COLLECTED_ALERT_GRACE_SEC, upd.fillna(start) + LIVE_ALERT_OPEN_END_SEC)
        end = pd.to_numeric(a["active_end"], errors="coerce").fillna(pd.Series(fallback_end, index=a.index))
        keep = (kinds != "notice") & start.notna().values & end.notna().values
        t.start = start.values[keep].astype(float)
        t.end = np.maximum(end.values[keep].astype(float), t.start)
        t.routes = [set(map(str, rs)) if isinstance(rs, (list, tuple, set)) and len(rs) else None for rs in a["routes"].values[keep]]
        causes = a.get("cause_category", pd.Series([None] * len(a))).values[keep]
        t.cause = np.array([cause_code(c) for c in causes], dtype=int)
        t.planned = (kinds[keep] == "planned")
        if t.coverage_intervals is None:
            seen_v = seen.values[keep].astype(float)
            upd_v = upd.values[keep].astype(float)
            has_seen = np.isfinite(seen_v).any()
            if has_seen:
                # Historical collected alerts: observed from first poll to last poll (extended to now if live)
                obs = np.concatenate([seen_v, upd_v])
                seen_max = float(np.nanmax(obs)) if np.isfinite(obs).any() else float(np.nanmax(t.end))
                if now is not None:
                    seen_max = max(seen_max, float(now))
                first = float(np.nanmin(seen_v)) - 600.0
                t.coverage_intervals = [(first, seen_max)]
            elif now is not None:
                # Live feed snapshot (no last_seen_ts) with explicit now: cover now (never wipe live alerts to NaN!)
                lo = min(float(np.nanmin(t.start)) if len(t.start) else float(now), float(now)) - 600.0
                hi = max(float(np.nanmax(t.end)) if len(t.end) else float(now), float(now) + 60.0)
                t.coverage_intervals = [(lo, hi)]
            else:
                # Live feed snapshot without last_seen_ts and without explicit now: do NOT cap coverage[1] at
                # max(updated_at) < now (leaving coverage_intervals=None avoids wiping live alerts to NaN).
                t.coverage_intervals = None
        return t

    @classmethod
    def from_archive(cls, archive: pd.DataFrame | None, coverage: tuple[float, float] | None = None, *,
                     disjoint_coverage: list[tuple[float, float]] | None = None) -> "AlertTimeline":
        """data.ny.gov alert archive rows (one per update) -> one interval per event (first to last update + 20 min)."""
        t = cls()
        if archive is None or archive.empty:
            return t
        from ..sources.alerts_archive import events as archive_events
        a = archive.copy()
        if a["routes"].map(lambda v: isinstance(v, str)).any():
            a["routes"] = a["routes"].map(lambda v: json.loads(v) if isinstance(v, str) else v)
        ev = archive_events(a)
        ev = ev[~ev["planned"].astype(bool)] if "planned" in ev else ev
        if ev.empty:
            return t
        t.start = ev["start_ts"].values.astype(float)
        t.end = ev["end_ts"].values.astype(float) + COLLECTED_ALERT_GRACE_SEC
        t.routes = [set(map(str, rs)) if isinstance(rs, (list, tuple, set)) and len(rs) else None for rs in ev["routes"].values]
        t.cause = np.array([cause_code(c) for c in ev["cause_category"].values], dtype=int)
        t.planned = np.zeros(len(ev), dtype=bool)
        if disjoint_coverage is not None:
            t.coverage_intervals = _coalesce_intervals(disjoint_coverage) or None
        elif coverage is not None:
            t.coverage_intervals = [(float(coverage[0]), float(coverage[1]))]
        else:
            t.coverage_intervals = [(float(t.start.min()), float(archive["ts"].max()))]
        return t

    def merge(self, other: "AlertTimeline") -> "AlertTimeline":
        """Combine two timelines, preserving **disjoint** coverage intervals (never convex-hulling across gaps)."""
        if not len(other.start) and not other.coverage_intervals:
            return self
        if not len(self.start) and not self.coverage_intervals:
            return other
        t = AlertTimeline(np.concatenate([self.start, other.start]), np.concatenate([self.end, other.end]), self.routes + other.routes,
                          np.concatenate([self.cause, other.cause]), np.concatenate([self.planned, other.planned]))
        if self.coverage_intervals is None and other.coverage_intervals is None:
            t.coverage_intervals = None
        else:
            all_iv: list[tuple[float, float]] = []
            if self.coverage_intervals:
                all_iv.extend(self.coverage_intervals)
            elif len(self.start):
                all_iv.append((float(self.start.min()), float(self.end.max())))
            if other.coverage_intervals:
                all_iv.extend(other.coverage_intervals)
            elif len(other.start):
                all_iv.append((float(other.start.min()), float(other.end.max())))
            t.coverage_intervals = _coalesce_intervals(all_iv, gap=3600.0) or None
        return t

    def features(self, ts: np.ndarray, route: np.ndarray) -> pd.DataFrame:
        ts = np.asarray(ts, dtype=float)
        route = np.asarray(route).astype(str)
        n = len(ts)
        out = {c: np.full(n, np.nan) for c in self.COLUMNS}
        if not len(self.start):
            if self.coverage_intervals:
                covered = _in_any_interval(ts, self.coverage_intervals)
                for c in ("alert_active", "alert_n", "planned_active", "cause_code", "net_alert_n"):
                    out[c][covered] = 0.0
            return pd.DataFrame(out)
        delay = ~self.planned
        net = _active_count(self.start[delay], self.end[delay], ts)
        active = np.zeros(n)
        planned_on = np.zeros(n)
        cause = np.zeros(n)
        age = np.full(n, np.nan)
        order = np.argsort(ts, kind="stable")
        ts_sorted = ts[order]
        route_sorted = route[order]
        for r in np.unique(route_sorted):
            rows = np.flatnonzero(route_sorted == r)
            rts = ts_sorted[rows]
            sel = np.array([rs is None or r in rs for rs in self.routes], dtype=bool)
            if not sel.any():
                continue
            d_sel = sel & delay
            p_sel = sel & self.planned
            active[order[rows]] = _active_count(self.start[d_sel], self.end[d_sel], rts)
            planned_on[order[rows]] = _active_count(self.start[p_sel], self.end[p_sel], rts)
            # the newest active unplanned alert gives the cause and the age (intervals in start order overwrite)
            idx = np.flatnonzero(d_sel)
            idx = idx[np.argsort(self.start[idx])]
            c_loc = np.zeros(len(rows))
            a_loc = np.full(len(rows), np.nan)
            for i in idx:
                lo = np.searchsorted(rts, self.start[i], side="left")
                hi = np.searchsorted(rts, self.end[i], side="right")
                if hi > lo:
                    c_loc[lo:hi] = self.cause[i]
                    a_loc[lo:hi] = (rts[lo:hi] - self.start[i]) / 60.0
            cause[order[rows]] = c_loc
            age[order[rows]] = a_loc
        out["alert_active"] = (active > 0).astype(float)
        out["alert_n"] = active
        out["planned_active"] = (planned_on > 0).astype(float)
        out["cause_code"] = cause
        out["alert_age_min"] = age
        out["net_alert_n"] = net
        df = pd.DataFrame(out)
        if self.coverage_intervals is not None:
            outside = ~_in_any_interval(ts, self.coverage_intervals)
            if outside.any():
                df.loc[outside, list(self.COLUMNS)] = np.nan
        return df


# ----------------------------------------------------------------------------- events / NWS

@dataclass
class EventTimeline:
    start: np.ndarray = field(default_factory=lambda: np.zeros(0))
    end: np.ndarray = field(default_factory=lambda: np.zeros(0))
    kind: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=object))
    weight: np.ndarray = field(default_factory=lambda: np.zeros(0))
    routes: list = field(default_factory=list)
    coverage: tuple[float, float] | None = None
    COLUMNS = ("holiday_event", "venue_event_w", "street_event_w", "news_w")
    _WEIGHT_COLS = ("venue_event_w", "street_event_w", "news_w")
    WINDOW = 7200.0

    @classmethod
    def from_frame(cls, events_df: pd.DataFrame | None, *, coverage: tuple[float, float] | None = None,
                   now: float | None = None) -> "EventTimeline":
        t = cls()
        if coverage is not None:
            t.coverage = (float(coverage[0]), float(coverage[1]))
        if events_df is None:
            return t
        if events_df.empty:
            if t.coverage is None and now is not None:
                t.coverage = (float(now) - 86400.0, float(now) + 86400.0)
            return t
        e = events_df
        start = pd.to_numeric(e["ts_start"], errors="coerce")
        end = pd.to_numeric(e["ts_end"], errors="coerce").fillna(start + 3 * 3600)
        keep = start.notna().values
        t.start = start.values[keep].astype(float)
        t.end = np.maximum(end.values[keep].astype(float), t.start)
        t.kind = e["kind"].astype(str).values[keep]
        t.weight = pd.to_numeric(e["weight"], errors="coerce").fillna(0.0).values[keep].astype(float)
        rs = e["routes"].values[keep]
        parsed = []
        for v in rs:
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except Exception:
                    v = []
            parsed.append(set(map(str, v)) if isinstance(v, (list, tuple, set)) and len(v) else None)
        t.routes = parsed
        if t.coverage is None and len(t.start):
            # Coverage bounds come from non-holiday events when present (holidays span whole years even when
            # street/venue feeds only started later).
            non_hol = t.kind != "holiday"
            ref_s = t.start[non_hol] if non_hol.any() else t.start
            ref_e = t.end[non_hol] if non_hol.any() else t.end
            lo = float(ref_s.min()) - t.WINDOW
            hi = float(ref_e.max()) + t.WINDOW
            if now is not None:
                hi = max(hi, float(now) + 60.0)
            t.coverage = (lo, hi)
        return t

    def features(self, ts: np.ndarray, route: np.ndarray) -> pd.DataFrame:
        ts = np.asarray(ts, dtype=float)
        route = np.asarray(route).astype(str)
        n = len(ts)
        if not len(self.start):
            if self.coverage is not None:
                inside = (ts >= self.coverage[0]) & (ts <= self.coverage[1])
                out = {"holiday_event": np.zeros(n)}
                for c in self._WEIGHT_COLS:
                    out[c] = np.where(inside, 0.0, np.nan)
                return pd.DataFrame(out)
            # No event data provided -> NaN (unknown), not silent 0.0
            out = {"holiday_event": np.zeros(n)}
            for c in self._WEIGHT_COLS:
                out[c] = np.full(n, np.nan)
            return pd.DataFrame(out)
        out = {c: np.zeros(n) for c in self.COLUMNS}
        s = self.start - self.WINDOW
        e = self.end + self.WINDOW
        groups = {"holiday_event": self.kind == "holiday", "venue_event_w": self.kind == "venue_event", "news_w": self.kind == "news"}
        groups["street_event_w"] = ~(groups["holiday_event"] | groups["venue_event_w"] | groups["news_w"])
        glob = np.array([r is None for r in self.routes], dtype=bool)
        for col, g in groups.items():
            gg = g & glob
            if gg.any():
                out[col] += _active_count(s[gg], e[gg], ts, self.weight[gg])
            spec = g & ~glob
            if spec.any():
                for r in np.unique(route):
                    sel = spec & np.array([rs is not None and r in rs for rs in self.routes], dtype=bool)
                    if sel.any():
                        rows = route == r
                        out[col][rows] += _active_count(s[sel], e[sel], ts[rows], self.weight[sel])
        out["holiday_event"] = (out["holiday_event"] > 0).astype(float)
        df = pd.DataFrame(out)
        if self.coverage is not None:
            outside = (ts < self.coverage[0]) | (ts > self.coverage[1])
            if outside.any():
                df.loc[outside, list(self._WEIGHT_COLS)] = np.nan
        return df


@dataclass
class NWSTimeline:
    on: np.ndarray = field(default_factory=lambda: np.zeros(0))
    off: np.ndarray = field(default_factory=lambda: np.zeros(0))
    severe: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    coverage: tuple[float, float] | None = None

    @classmethod
    def from_frame(cls, nws: pd.DataFrame | None, *, coverage: tuple[float, float] | None = None,
                   now: float | None = None) -> "NWSTimeline":
        t = cls()
        if coverage is not None:
            t.coverage = (float(coverage[0]), float(coverage[1]))
        if nws is None:
            return t
        if nws.empty:
            if t.coverage is None and now is not None:
                t.coverage = (float(now) - 86400.0, float(now) + 60.0)
            return t
        raw_on = pd.to_numeric(nws["onset_ts"], errors="coerce")
        raw_off = pd.to_numeric(nws["ends_ts"], errors="coerce")
        t.on = raw_on.fillna(-1e12).values.astype(float)
        t.off = raw_off.fillna(1e12).values.astype(float)
        t.severe = nws["severity"].isin(["Severe", "Extreme"]).values
        if t.coverage is None:
            fin_on = raw_on.dropna().values.astype(float)
            fin_off = raw_off.dropna().values.astype(float)
            if len(fin_on) or len(fin_off):
                lo = float(fin_on.min()) if len(fin_on) else float(fin_off.min()) - 86400.0
                hi = float(fin_off.max()) if len(fin_off) else float(fin_on.max()) + 86400.0
                if now is not None:
                    hi = max(hi, float(now) + 60.0)
                t.coverage = (lo, hi)
            elif now is not None:
                t.coverage = (float(now) - 86400.0, float(now) + 60.0)
        return t

    def features(self, ts: np.ndarray) -> pd.DataFrame:
        ts = np.asarray(ts, dtype=float)
        if not len(self.on):
            if self.coverage is not None:
                inside = (ts >= self.coverage[0]) & (ts <= self.coverage[1])
                v = np.where(inside, 0.0, np.nan)
                return pd.DataFrame({"nws_any": v, "nws_severe": v.copy()})
            return pd.DataFrame({"nws_any": np.full(len(ts), np.nan), "nws_severe": np.full(len(ts), np.nan)})
        df = pd.DataFrame({"nws_any": (_active_count(self.on, self.off, ts) > 0).astype(float),
                           "nws_severe": (_active_count(self.on[self.severe], self.off[self.severe], ts) > 0).astype(float)})
        if self.coverage is not None:
            outside = (ts < self.coverage[0]) | (ts > self.coverage[1])
            if outside.any():
                df.loc[outside, ["nws_any", "nws_severe"]] = np.nan
        return df


def climatology_rate(clim: dict | None, route: np.ndarray, ts: np.ndarray) -> np.ndarray:
    """Expected unplanned disruptions per week for (route, weekday, hour) from the alert-archive climatology."""
    ts = np.asarray(ts, dtype=float)
    route = np.asarray(route).astype(str)
    out = np.full(len(ts), np.nan)
    if not clim or not clim.get("grid_by_route") or not len(ts):
        return out
    loc = _local(ts)
    wd = loc.weekday.values
    hr = loc.hour.values
    for r in np.unique(route):
        grid = clim["grid_by_route"].get(str(r))
        if not grid:
            continue
        g = np.asarray(grid, dtype=float)
        rows = route == r
        out[rows] = g[wd[rows], hr[rows]]
    return out


@dataclass
class FeatureContext:
    """Everything the feature builder needs besides the arrivals themselves, built once and reused."""
    alerts: AlertTimeline = field(default_factory=AlertTimeline)
    weather: WeatherHourly = field(default_factory=WeatherHourly)
    weather_daily: dict = field(default_factory=dict)         # 'YYYY-MM-DD' -> (precip_mm, heat) fallback only when hourly absent
    events: EventTimeline = field(default_factory=EventTimeline)
    nws: NWSTimeline = field(default_factory=NWSTimeline)
    climatology: dict | None = None
    calendar_daytype: Callable[[date], int | None] | dict[date, int] | None = None

    @classmethod
    def build(cls, alerts_df=None, weather_daily=None, events_df=None, nws_df=None, climatology=None, weather_hourly=None,
              alerts_archive=None, *, now: float | None = None,
              alerts_coverage: tuple[float, float] | list[tuple[float, float]] | None = None,
              live_alerts_coverage: tuple[float, float] | None = None,
              calendar_daytype: Callable[[date], int | None] | dict[date, int] | None = None) -> "FeatureContext":
        c = cls()
        live = AlertTimeline.from_live(alerts_df, coverage=live_alerts_coverage, now=now)
        arch = AlertTimeline.from_archive(alerts_archive)
        c.alerts = live.merge(arch) if (len(arch.start) or arch.coverage_intervals) else live
        if alerts_coverage is not None:
            c.alerts.coverage = alerts_coverage
        c.weather = WeatherHourly.from_frame(weather_hourly)
        if weather_daily is not None and not weather_daily.empty and "date" in weather_daily:
            for r in weather_daily.itertuples(index=False):
                precip = float(getattr(r, "precip_mm", 0) or 0)
                tmax = float(getattr(r, "temp_max_c", 0) or 0)
                c.weather_daily[str(r.date)[:10]] = (min(precip, 30.0), float(tmax >= 32))
        c.events = EventTimeline.from_frame(events_df, now=now)
        c.nws = NWSTimeline.from_frame(nws_df, now=now)
        c.climatology = climatology
        c.calendar_daytype = calendar_daytype
        return c

    def frame(self, ts: np.ndarray, route: np.ndarray) -> pd.DataFrame:
        """All context columns for the given rows (same order)."""
        ts = np.asarray(ts, dtype=float)
        route = np.asarray(route).astype(str)
        wdf = self.weather.at(ts, include_causal_24h=True)
        parts = [time_features(ts, calendar_daytype=self.calendar_daytype).reset_index(drop=True),
                 self.alerts.features(ts, route), self.events.features(ts, route),
                 self.nws.features(ts), wdf[list(WeatherHourly.COLUMNS)]]
        df = pd.concat(parts, axis=1)
        # Prefer strictly causal trailing 24h precipitation & max-temp from hourly weather (eliminates future-leaking
        # weather_daily where 18:00 rain leaked into 07:00). Fall back to weather_daily only when hourly weather is
        # absent, enforcing coverage bounds (NaN for uncovered dates rather than silent 0.0).
        if self.weather.ready:
            df["precip_mm"] = wdf["precip_24h_mm"].values
            df["heat"] = wdf["heat_24h"].values
        elif self.weather_daily:
            days = _local(ts).strftime("%Y-%m-%d") if len(ts) else []
            w = [self.weather_daily.get(d) for d in days]
            df["precip_mm"] = [x[0] if x is not None else np.nan for x in w]
            df["heat"] = [x[1] if x is not None else np.nan for x in w]
        else:
            df["precip_mm"] = np.full(len(ts), np.nan)
            df["heat"] = np.full(len(ts), np.nan)
        df["clim_rate"] = climatology_rate(self.climatology, route, ts)
        # a federal holiday counts whether it came from the calendar or the events feed
        hol_ev = np.nan_to_num(df.pop("holiday_event").values, nan=0.0)
        df["holiday"] = np.maximum(df["holiday"].values, hol_ev)
        return df


_CACHE: dict[tuple, FeatureContext] = {}


def cached_context(alerts_df=None, weather_daily=None, events_df=None, nws_df=None, climatology=None, weather_hourly=None,
                   alerts_archive=None, *, now: float | None = None,
                   calendar_daytype: Callable[[date], int | None] | dict[date, int] | None = None) -> FeatureContext:
    """Serving-side cache keyed on the identity and size of the input frames (one context per snapshot)."""
    def sig(df):
        return (id(df), 0 if df is None else len(df))
    # Bucket now at 60 s so live coverage bounds stay fresh across ticks without thrashing inside a snapshot
    now_bucket = None if now is None else int(float(now) // 60)
    key = (sig(alerts_df), sig(weather_daily), sig(events_df), sig(nws_df), id(climatology), sig(weather_hourly),
           sig(alerts_archive), now_bucket, id(calendar_daytype))
    ctx = _CACHE.get(key)
    if ctx is None:
        _CACHE.clear()
        ctx = _CACHE[key] = FeatureContext.build(alerts_df, weather_daily, events_df, nws_df, climatology,
                                                 weather_hourly, alerts_archive, now=now, calendar_daytype=calendar_daytype)
    return ctx
