"""Hourly weather for NYC from Open-Meteo (no API key).

Weather is a *context* feed: the attribution lens correlates daily delay
metrics with precipitation, snow, extreme temperature and wind.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd
import requests

from .. import config
from .gtfs_static import NY_TZ

HOURLY_VARS = ["temperature_2m", "precipitation", "rain", "snowfall", "wind_speed_10m", "weather_code"]
WEATHER_COLUMNS = ["ts", "ts_epoch", "temp_c", "precip_mm", "rain_mm", "snow_cm", "wind_kmh", "weather_code"]


def _parse_ny_times(raw_time) -> tuple[pd.Series, pd.Series]:
    """Return ``(naive_ny_ts, utc_epoch_sec)`` preserving both DST fall-back hours distinctly."""
    if raw_time is None or len(raw_time) == 0:
        return pd.Series(dtype="datetime64[ns]"), pd.Series(dtype="float64")
    s = pd.Series(raw_time)
    if pd.api.types.is_numeric_dtype(s.dtype):
        epoch = pd.to_numeric(s, errors="coerce").astype("float64")
        aware = pd.to_datetime(epoch, unit="s", utc=True).dt.tz_convert(NY_TZ)
        return aware.dt.tz_localize(None), epoch
    ts = pd.to_datetime(s)
    if ts.dt.tz is not None:
        epoch = ts.map(lambda x: float(x.timestamp()) if pd.notna(x) else np.nan).astype("float64")
        return ts.dt.tz_convert(NY_TZ).dt.tz_localize(None), epoch
    # Naive America/New_York wall-clock times (Open-Meteo default): disambiguate DST fall-back duplicates
    # chronologically (first 01:00 = EDT fold=0, second 01:00 = EST fold=1) and shift spring-forward gaps forward.
    try:
        aware = ts.dt.tz_localize(NY_TZ, ambiguous="infer", nonexistent="shift_forward")
        epoch = aware.map(lambda x: float(x.timestamp()) if pd.notna(x) else np.nan).astype("float64")
        return ts, epoch
    except Exception:
        seen_ambig: set[tuple[int, int, int, int, int, int]] = set()
        epochs: list[float] = []
        for t in ts:
            if pd.isna(t):
                epochs.append(np.nan)
                continue
            py = t.to_pydatetime()
            dt0 = datetime(py.year, py.month, py.day, py.hour, py.minute, py.second, py.microsecond, tzinfo=NY_TZ, fold=0)
            dt1 = datetime(py.year, py.month, py.day, py.hour, py.minute, py.second, py.microsecond, tzinfo=NY_TZ, fold=1)
            if dt0.utcoffset() != dt1.utcoffset():
                key = (py.year, py.month, py.day, py.hour, py.minute, py.second)
                if key in seen_ambig:
                    epochs.append(float(dt1.timestamp()))
                else:
                    seen_ambig.add(key)
                    epochs.append(float(dt0.timestamp()))
            else:
                # Check nonexistent spring-forward wall time (round-trip differs): shift forward by 1 h if so.
                ep0 = dt0.timestamp()
                rt = datetime.fromtimestamp(ep0, NY_TZ)
                if (rt.year, rt.month, rt.day, rt.hour, rt.minute) != (py.year, py.month, py.day, py.hour, py.minute):
                    epochs.append(float(dt1.timestamp()))
                else:
                    epochs.append(float(ep0))
        return ts, pd.Series(epochs, index=ts.index, dtype="float64")


def fetch_hourly(start_date: str, end_date: str, lat: float = config.NYC_LAT, lon: float = config.NYC_LON,
                 timeout: int | None = None, archive: bool = True) -> pd.DataFrame:
    url = config.OPEN_METEO_ARCHIVE if archive else config.OPEN_METEO_FORECAST
    params = {
        "latitude": lat, "longitude": lon, "start_date": start_date, "end_date": end_date,
        "hourly": ",".join(HOURLY_VARS), "timezone": "America/New_York",
    }
    resp = requests.get(url, params=params, timeout=timeout or config.DEFAULTS.request_timeout_sec)
    resp.raise_for_status()
    return weather_frame(resp.json())


def fetch_recent_hourly(past_days: int = 60, lat: float = config.NYC_LAT, lon: float = config.NYC_LON,
                        timeout: int | None = None) -> pd.DataFrame:
    """Recent hourly weather from the forecast endpoint (the archive lags ~5 days)."""
    params = {"latitude": lat, "longitude": lon, "past_days": min(int(past_days), 92), "forecast_days": 1,
              "hourly": ",".join(HOURLY_VARS), "timezone": "America/New_York"}
    resp = requests.get(config.OPEN_METEO_FORECAST, params=params, timeout=timeout or config.DEFAULTS.request_timeout_sec)
    resp.raise_for_status()
    df = weather_frame(resp.json())
    if df.empty:
        return df
    now_epoch = pd.Timestamp.now(NY_TZ).timestamp()
    return df[df["ts_epoch"] <= now_epoch].reset_index(drop=True)


def weather_frame(payload: dict) -> pd.DataFrame:
    h = payload.get("hourly", {})
    if not h:
        return pd.DataFrame(columns=WEATHER_COLUMNS)
    ts, ts_epoch = _parse_ny_times(h.get("time", []))
    df = pd.DataFrame({
        "ts": ts,
        "ts_epoch": ts_epoch,
        "temp_c": h.get("temperature_2m"),
        "precip_mm": h.get("precipitation"),
        "rain_mm": h.get("rain"),
        "snow_cm": h.get("snowfall"),
        "wind_kmh": h.get("wind_speed_10m"),
        "weather_code": h.get("weather_code"),
    })
    for c in WEATHER_COLUMNS[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return add_flags(df)


def add_flags(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["heavy_rain"] = df["precip_mm"].fillna(0) >= 5.0
    df["snow"] = df["snow_cm"].fillna(0) > 0.0
    df["extreme_heat"] = df["temp_c"].fillna(20) >= 32.0
    df["extreme_cold"] = df["temp_c"].fillna(20) <= -5.0
    df["high_wind"] = df["wind_kmh"].fillna(0) >= 50.0
    df["adverse"] = df[["heavy_rain", "snow", "extreme_heat", "extreme_cold", "high_wind"]].any(axis=1)
    return df


def daily_summary(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=["date", "precip_mm", "snow_cm", "temp_max_c", "temp_min_c", "wind_max_kmh", "adverse_hours"])
    d = df.copy()
    d["date"] = pd.to_datetime(d["ts"]).dt.date
    out = d.groupby("date").agg(
        precip_mm=("precip_mm", "sum"), snow_cm=("snow_cm", "sum"), temp_max_c=("temp_c", "max"),
        temp_min_c=("temp_c", "min"), wind_max_kmh=("wind_kmh", "max"), adverse_hours=("adverse", "sum"),
    ).reset_index()
    return out
