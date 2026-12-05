"""Match observed arrivals to the static schedule to compute lateness.

Two strategies, in order:

1. trip-id match: the realtime trip id suffix equals a scheduled trip at the stop;
2. nearest scheduled arrival of the same route/direction within a tolerance.

Subway service is headway-based, so lateness against the nearest scheduled slot
is a *regularity* measure rather than a strict punctuality measure; the headway
metrics in :mod:`metrics` complement it.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from .. import config
from ..sources.gtfs_static import NY_TZ, StaticGTFS, origin_time_seconds, rt_trip_stem, rt_trip_suffix

MATCH_COLUMNS = ["sched_arrival_ts", "sched_trip_id", "sched_headway_sec", "lateness_sec", "match_method"]


def service_date_of(arrival_ts: float, start_date: str | None, trip_id: str | None = None) -> date:
    if isinstance(start_date, str) and len(start_date) == 8 and start_date.isdigit():
        sd = date(int(start_date[:4]), int(start_date[4:6]), int(start_date[6:]))
        # MTA >24:00 trips (e.g. 144100_2..N14R) carry the calendar start_date in GTFS-RT even though
        # static GTFS schedules them on the previous service day (24:01+); shift back when arriving 00:00-06:00.
        if trip_id is not None:
            orig = origin_time_seconds(str(trip_id))
            if orig is not None:
                local = datetime.fromtimestamp(float(arrival_ts), NY_TZ)
                if orig >= 86400 and local.date() == sd and local.hour < 6:
                    return sd - timedelta(days=1)
                # Legacy subwaydata archive partitions stamped file date D on 00:00-05:59 trips of D+1
                if orig < 21600 and local.date() == sd + timedelta(days=1) and local.hour < 7:
                    return sd + timedelta(days=1)
        return sd
    # Fall back: service day rolls over at 03:00 local, like MTA operations.
    local = datetime.fromtimestamp(float(arrival_ts), NY_TZ) - timedelta(hours=3)
    return local.date()


def match_arrivals(arrivals: pd.DataFrame, static: StaticGTFS, tolerance_sec: int | None = None) -> pd.DataFrame:
    """Return ``arrivals`` with schedule columns added (one stop_id or many).

    ``static`` may be a single :class:`StaticGTFS` or a multi-pick provider ``callable(service_date) -> StaticGTFS | None``
    (e.g. :class:`pipeline.gtfs.GTFSCache`).
    """
    tol = tolerance_sec or config.DEFAULTS.schedule_match_tolerance_sec
    if arrivals.empty:
        out = arrivals.copy()
        for c in MATCH_COLUMNS:
            out[c] = np.nan if c != "match_method" else None
        return out
    arr = arrivals.copy()
    starts = arr["start_date"] if "start_date" in arr.columns else [None] * len(arr)
    arr["service_date"] = [service_date_of(t, s, tid) for t, s, tid in zip(arr["arrival_ts"], starts, arr["trip_id"])]
    arr["_suffix"] = arr["trip_id"].map(rt_trip_suffix)
    arr["_stem"] = arr["trip_id"].map(rt_trip_stem)
    static_is_callable = callable(static)
    sd_cache: dict[date, StaticGTFS | None] = {}

    def _static_for(sd: date) -> StaticGTFS | None:
        if not static_is_callable:
            return static
        if sd not in sd_cache:
            sd_cache[sd] = static(sd)
        return sd_cache[sd]

    pieces = []
    for (sd, stop_id), grp in arr.groupby(["service_date", "stop_id"], sort=False):
        st = _static_for(sd)
        if st is None:
            pieces.append(_match_group(grp, pd.DataFrame(), tol))
            continue
        sched = st.scheduled_stop_events(stop_id, sd, route_ids=sorted(grp["route_id"].dropna().unique()))
        pieces.append(_match_group(grp, sched, tol))
    out = pd.concat(pieces)
    # Safety check for >24:00 trips arriving after 06:00 or non-standard ids: if a trip_id/stem match is ~-86400 s
    # (-24 h), re-check against service_date - 1 day and keep the match if it resolves the 24 h offset.
    bad_24h = out["match_method"].isin(["trip_id", "trip_stem"]) & ((out["lateness_sec"] + 86400.0).abs() < 7200.0)
    if bad_24h.any():
        retry = out.loc[bad_24h].copy()
        retry["service_date"] = retry["service_date"].map(lambda d: d - timedelta(days=1))
        for (sd_prev, stop_id), grp in retry.groupby(["service_date", "stop_id"], sort=False):
            st_prev = _static_for(sd_prev)
            if st_prev is None:
                continue
            sched_prev = st_prev.scheduled_stop_events(stop_id, sd_prev, route_ids=sorted(grp["route_id"].dropna().unique()))
            if sched_prev.empty:
                continue
            rem = _match_group(grp, sched_prev, tol)
            better = rem["lateness_sec"].notna() & (rem["lateness_sec"].abs() < out.loc[rem.index, "lateness_sec"].abs())
            if better.any():
                idx = rem.index[better]
                out.loc[idx, "service_date"] = sd_prev
                for c in MATCH_COLUMNS:
                    out.loc[idx, c] = rem.loc[idx, c]
    out = out.sort_values("arrival_ts")
    return out.drop(columns=["_suffix", "_stem"]).reset_index(drop=True)


def _match_group(grp: pd.DataFrame, sched: pd.DataFrame, tol: int) -> pd.DataFrame:
    g = grp.copy()
    g["sched_arrival_ts"] = np.nan
    g["sched_trip_id"] = None
    g["sched_headway_sec"] = np.nan
    g["match_method"] = None
    if sched.empty:
        g["lateness_sec"] = np.nan
        return g
    sched = sched.sort_values("arrival_ts").copy()
    # Scheduled headway of each trip within its own route: the reference for gap/bunching flags.
    sched["sched_headway_sec"] = sched.groupby("route_id")["arrival_ts"].diff()
    sched["_suffix"] = sched["trip_id"].map(rt_trip_suffix)
    # 1) trip id match
    by_suffix = sched.drop_duplicates("_suffix").set_index("_suffix")
    hit = g["_suffix"].isin(by_suffix.index)
    if hit.any():
        g.loc[hit, "sched_arrival_ts"] = g.loc[hit, "_suffix"].map(by_suffix["arrival_ts"]).astype(float)
        g.loc[hit, "sched_trip_id"] = g.loc[hit, "_suffix"].map(by_suffix["trip_id"])
        g.loc[hit, "sched_headway_sec"] = g.loc[hit, "_suffix"].map(by_suffix["sched_headway_sec"]).astype(float)
        g.loc[hit, "match_method"] = "trip_id"
    # 1b) realtime ids without a path code (the L, some G and 7 trips): match on origin time + route + direction
    sched["_stem"] = sched["trip_id"].map(rt_trip_stem)
    by_stem = sched.drop_duplicates("_stem").set_index("_stem")
    hit2 = ~hit & g["_stem"].isin(by_stem.index)
    if hit2.any():
        g.loc[hit2, "sched_arrival_ts"] = g.loc[hit2, "_stem"].map(by_stem["arrival_ts"]).astype(float)
        g.loc[hit2, "sched_trip_id"] = g.loc[hit2, "_stem"].map(by_stem["trip_id"])
        g.loc[hit2, "sched_headway_sec"] = g.loc[hit2, "_stem"].map(by_stem["sched_headway_sec"]).astype(float)
        g.loc[hit2, "match_method"] = "trip_stem"
        hit = hit | hit2
    # 2) nearest by route
    rest = g[~hit]
    if len(rest):
        left = rest[["route_id", "arrival_ts"]].reset_index().sort_values("arrival_ts")
        right = sched[["route_id", "arrival_ts", "trip_id", "sched_headway_sec"]].rename(
            columns={"arrival_ts": "sched_arrival_ts", "trip_id": "sched_trip_id"}).sort_values("sched_arrival_ts")
        left["route_id"] = left["route_id"].astype(str)
        right["route_id"] = right["route_id"].astype(str)
        m = pd.merge_asof(left, right, left_on="arrival_ts", right_on="sched_arrival_ts", by="route_id",
                          direction="nearest", tolerance=float(tol))
        m = m.set_index("index")
        g.loc[m.index, "sched_arrival_ts"] = m["sched_arrival_ts"].astype(float)
        g.loc[m.index, "sched_trip_id"] = m["sched_trip_id"]
        g.loc[m.index, "sched_headway_sec"] = m["sched_headway_sec"].astype(float)
        g.loc[m.index[m["sched_arrival_ts"].notna()], "match_method"] = "nearest"
    g["lateness_sec"] = g["arrival_ts"] - g["sched_arrival_ts"]
    return g


def scheduled_counts(static: StaticGTFS, stop_id: str, routes: list[str], dates: list[date]) -> pd.DataFrame:
    """Scheduled arrivals per (service_date, hour) for coverage / service-delivered metrics."""
    rows = []
    for d in dates:
        ev = static.scheduled_stop_events(stop_id, d, routes)
        if ev.empty:
            continue
        ev["hour"] = (ev["arrival_sec"] // 3600) % 24
        ev = ev.sort_values("arrival_ts")
        ev["headway_sec"] = ev.groupby("route_id")["arrival_ts"].diff()
        agg = ev.groupby("hour").agg(n_sched=("trip_id", "count"), sched_headway_sec=("headway_sec", "median")).reset_index()
        agg["service_date"] = d
        rows.append(agg)
    if not rows:
        return pd.DataFrame(columns=["service_date", "hour", "n_sched", "sched_headway_sec"])
    return pd.concat(rows, ignore_index=True)
