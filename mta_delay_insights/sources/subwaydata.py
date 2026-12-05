"""Backfill arrival history from Subway Data NYC (subwaydata.nyc).

A community archive built from the same GTFS-Realtime feeds since April 2021:
one ``.tar.xz`` per day (~1.4 MB) with ``trips.csv`` (trip_uid, trip_id, route_id,
direction_id, start_time, vehicle_id = NYCT train id, ...) and ``stop_times.csv``
(trip_uid, stop_id, track, arrival_time, departure_time, last_observed,
marked_past). Rows map directly onto this project's arrivals table, which
turns a few days of our own collection into months of training history.
"""
from __future__ import annotations

import io
import tarfile
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

import numpy as np
import pandas as pd
import requests

from .. import config, net
from ..storage.db import ARRIVAL_COLUMNS
from .gtfs_static import NY_TZ, direction_from_stop_id, origin_time_seconds

URL = "https://subwaydata.nyc/data/subwaydatanyc_{day}_csv.tar.xz"
SOURCE = "subwaydata"
PHANTOM_FUTURE_SEC = 180.0      # arrival_ts > last_seen_ts + 180 s is an unreached/cancelled future prediction


def fetch_day(day: date, timeout: float | tuple | None = None) -> bytes:
    url = URL.format(day=day.isoformat())
    net.prefer_ipv4_when_ipv6_is_dead(urlparse(url).hostname)
    resp = requests.get(url, timeout=timeout or net.TIMEOUT, headers={"User-Agent": "mta-delay-insights/0.1"})
    resp.raise_for_status()
    net.prefer_ipv4_when_ipv6_is_dead(urlparse(resp.url).hostname)  # the day files redirect to a CDN host: decide for the next day
    return resp.content


def parse_archive(data: bytes) -> tuple[pd.DataFrame, pd.DataFrame]:
    trips = stops = None
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            fh = tf.extractfile(m)
            if fh is None:
                continue
            raw = fh.read()
            if m.name.endswith("_trips.csv"):
                trips = pd.read_csv(io.BytesIO(raw), dtype={"trip_id": str, "route_id": str, "vehicle_id": str})
            elif m.name.endswith("_stop_times.csv"):
                stops = pd.read_csv(io.BytesIO(raw), dtype={"stop_id": str, "track": str})
    if trips is None or stops is None:
        raise ValueError("archive lacks trips.csv / stop_times.csv")
    return trips, stops


def _origin_sec(trip_id: str) -> float:
    sec = origin_time_seconds(str(trip_id))
    return float(sec) if sec is not None else float("nan")


def _derive_trip_start_date(trip_id: str, first_arr_ts: float | None, start_time: float | None,
                            fallback_date: date | None = None) -> str:
    """Derive a trip's true GTFS ``start_date`` (YYYYMMDD) from its observed arrival time and trip-id origin time.

    Subway Data NYC packages overnight 00:00-05:00 trips of calendar day ``D+1`` into day file ``D``. Blindly stamping
    file date ``D`` shifts ``000000..055959`` trips by 24 h (+86,400 s lateness) and collides keys across days.
    Conversely, MTA ``>= 24:00`` trips (``origin_time_seconds >= 86400``, e.g. ``144100_2..N14R``) belong to the
    *previous* GTFS service day even when arriving after midnight.
    """
    orig = origin_time_seconds(str(trip_id))
    if first_arr_ts is not None and np.isfinite(first_arr_ts):
        dt = datetime.fromtimestamp(float(first_arr_ts), NY_TZ)
        d, h = dt.date(), dt.hour
        if orig is not None:
            if orig >= 86400:
                sd = d - timedelta(days=1) if h < 8 else d
            elif orig < 21600:
                sd = d + timedelta(days=1) if h >= 22 else d
            elif orig >= 54000 and h < 6:
                sd = d - timedelta(days=1)
            else:
                sd = d
            return sd.strftime("%Y%m%d")
        return (dt - timedelta(hours=3)).date().strftime("%Y%m%d")
    if start_time is not None and np.isfinite(start_time):
        off = float(orig) if orig is not None else 0.0
        return pd.to_datetime(float(start_time) - off, unit="s", utc=True).strftime("%Y%m%d")
    if fallback_date is not None:
        return fallback_date.strftime("%Y%m%d")
    return ""


def to_arrivals(trips: pd.DataFrame, stops: pd.DataFrame, service_date: date | None = None,
                filter_phantoms: bool = True) -> pd.DataFrame:
    """Normalise to ARRIVAL_COLUMNS. ``trip_key = YYYYMMDD|trip_id`` using each trip's true GTFS ``start_date``.

    Never stamps the archive file date ``service_date`` blindly onto overnight ``00:00-05:00`` trips. Unreached or
    cancelled future predictions (``arrival_ts > last_seen_ts + 180 s``) are dropped by default (``filter_phantoms=True``)
    and stops without ``marked_past`` receive ``confidence = 0.4`` (below the 0.6 training threshold).
    """
    if trips.empty or stops.empty:
        return pd.DataFrame(columns=ARRIVAL_COLUMNS)
    t = trips[["trip_uid", "trip_id", "route_id", "start_time", "vehicle_id", "num_updates"]].copy()
    s = stops.merge(t, on="trip_uid", how="inner")
    if s.empty:
        return pd.DataFrame(columns=ARRIVAL_COLUMNS)
    arr = pd.to_numeric(s["arrival_time"], errors="coerce").where(
        s["arrival_time"].notna(), pd.to_numeric(s["departure_time"], errors="coerce"))
    dep = pd.to_numeric(s["departure_time"], errors="coerce").where(
        s["departure_time"].notna(), pd.to_numeric(s["arrival_time"], errors="coerce"))
    keep = arr.notna()
    s = s[keep].copy()
    arr = arr[keep]
    dep = dep[keep]
    if s.empty:
        return pd.DataFrame(columns=ARRIVAL_COLUMNS)

    last_obs = pd.to_numeric(s["last_observed"], errors="coerce")
    marked = s["marked_past"].notna() & (s["marked_past"].astype(str).str.strip() != "")
    future_phantom = last_obs.notna() & (arr > last_obs + PHANTOM_FUTURE_SEC)
    if filter_phantoms:
        valid = ~future_phantom
        s = s[valid].copy()
        arr = arr[valid]
        dep = dep[valid]
        last_obs = last_obs[valid]
        marked = marked[valid]
        future_phantom = future_phantom[valid]
        if s.empty:
            return pd.DataFrame(columns=ARRIVAL_COLUMNS)

    # Derive each trip's true GTFS service date from its earliest stop arrival and trip_id origin time.
    s["_arr"] = arr.astype(float)
    trip_first = s.groupby("trip_uid", sort=False)["_arr"].min()
    t_meta = t.drop_duplicates("trip_uid").set_index("trip_uid")
    sd_by_uid: dict = {}
    for uid, first_arr in trip_first.items():
        row = t_meta.loc[uid]
        st_val = pd.to_numeric(row["start_time"], errors="coerce")
        sd_by_uid[uid] = _derive_trip_start_date(
            str(row["trip_id"]), float(first_arr),
            None if pd.isna(st_val) else float(st_val),
            fallback_date=service_date,
        )
    start_date = s["trip_uid"].map(sd_by_uid)
    trip_key = start_date + "|" + s["trip_id"].astype(str)
    confidence = np.where(marked & ~future_phantom, 0.95, 0.4)

    out = pd.DataFrame({
        "trip_key": trip_key, "trip_id": s["trip_id"].astype(str), "route_id": s["route_id"].astype(str),
        "start_date": start_date, "direction": s["stop_id"].map(direction_from_stop_id), "stop_id": s["stop_id"],
        "arrival_ts": arr.astype(float), "departure_ts": dep.astype(float), "source": SOURCE,
        "first_seen_ts": np.nan, "last_seen_ts": last_obs.astype(float), "first_pred_ts": np.nan,
        "n_predictions": s.get("num_updates", pd.Series(np.nan, index=s.index)), "pred_drift_sec": np.nan,
        "confidence": confidence,
        "train_id": s["vehicle_id"], "sched_track": None, "actual_track": s["track"],
    })
    return out.reindex(columns=ARRIVAL_COLUMNS).reset_index(drop=True)


def backfill_days(days: list[date], fetch=fetch_day) -> dict[date, pd.DataFrame]:
    out = {}
    for d in days:
        try:
            trips, stops = parse_archive(fetch(d))
            out[d] = to_arrivals(trips, stops, service_date=d)
        except Exception as exc:
            out[d] = pd.DataFrame(columns=ARRIVAL_COLUMNS)
            out[d].attrs["error"] = str(exc)[:200]
    return out


def missing_days(existing: set[str], days_back: int, today: date | None = None) -> list[date]:
    """Days in the window whose network files are absent; yesterday is the newest day published."""
    today = today or datetime.now(NY_TZ).date()
    want = [today - timedelta(days=i) for i in range(1, days_back + 1)]
    return [d for d in want if d.isoformat() not in existing]
