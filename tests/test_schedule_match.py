"""Schedule matching regressions: >24:00 trips, calendar start_date wrap, and DST days."""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime

import pandas as pd

from mta_delay_insights.analysis.schedule_match import match_arrivals, service_date_of
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS, service_midnight


def _gtfs_with_overnight_and_dst() -> StaticGTFS:
    stops = "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station\n" \
            "101N,Van Cortlandt,40.88,-73.90,0,101\n631N,Grand Central,40.75,-73.97,0,631\n"
    routes = "route_id,route_short_name,route_long_name,route_type\n1,1,Broadway,1\n6,6,Lex,1\n"
    trips = "\n".join([
        "route_id,service_id,trip_id,direction_id",
        "1,All,SVC_144900_1..N15R,0",   # >24:00 trip (24:09:00)
        "1,All,SVC_XOVERNIGHT_1..N,0",  # >24:00 trip without numeric origin prefix (triggers retry check)
        "6,All,SVC_048000_6..N01R,0",   # 08:00:00 trip for DST tests
    ]) + "\n"
    stop_times = "\n".join([
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence",
        "SVC_144900_1..N15R,24:09:00,24:09:00,101N,1",
        "SVC_XOVERNIGHT_1..N,24:30:00,24:30:00,101N,1",
        "SVC_048000_6..N01R,08:00:00,08:00:00,631N,1",
    ]) + "\n"
    cal = "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n" \
          "All,1,1,1,1,1,1,1,20260301,20261231\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("stops.txt", stops)
        zf.writestr("routes.txt", routes)
        zf.writestr("trips.txt", trips)
        zf.writestr("stop_times.txt", stop_times)
        zf.writestr("calendar.txt", cal)
    return StaticGTFS.load(buf.getvalue())


def test_service_date_of_shifts_gt24h_trips_with_calendar_start_date():
    ts_0010 = datetime(2026, 11, 24, 0, 10, tzinfo=NY_TZ).timestamp()
    # GTFS-RT sends calendar start_date=20261124 for a 24:09 trip -> must shift to 2026-11-23
    assert service_date_of(ts_0010, "20261124", "144900_1..N15R") == date(2026, 11, 23)
    # If start_date is already the previous service day (20261123), do NOT double-shift to Nov 22
    assert service_date_of(ts_0010, "20261123", "144900_1..N15R") == date(2026, 11, 23)
    # Regular <24:00 trip at 00:10 keeps calendar start_date
    assert service_date_of(ts_0010, "20261124", "000350_7..N") == date(2026, 11, 24)
    # 2-arg backwards-compatible signature
    assert service_date_of(ts_0010, "20261124") == date(2026, 11, 24)
    assert service_date_of(ts_0010, None) == date(2026, 11, 23)


def test_match_arrivals_resolves_gt24h_and_retry_without_minus_86400():
    g = _gtfs_with_overnight_and_dst()
    t1 = datetime(2026, 11, 24, 0, 10, 30, tzinfo=NY_TZ).timestamp()  # 90s late vs 24:09 on Nov 23
    t2 = datetime(2026, 11, 24, 0, 31, 0, tzinfo=NY_TZ).timestamp()   # 60s late vs 24:30 on Nov 23 (no numeric origin)
    arr = pd.DataFrame([
        {"trip_key": "20261124|144900_1..N15R", "trip_id": "144900_1..N15R", "route_id": "1",
         "start_date": "20261124", "stop_id": "101N", "arrival_ts": t1},
        {"trip_key": "20261124|XOVERNIGHT_1..N", "trip_id": "XOVERNIGHT_1..N", "route_id": "1",
         "start_date": "20261124", "stop_id": "101N", "arrival_ts": t2},
    ])
    m = match_arrivals(arr, g).set_index("trip_id")
    assert m.loc["144900_1..N15R", "service_date"] == date(2026, 11, 23)
    assert abs(m.loc["144900_1..N15R", "lateness_sec"] - 90.0) < 1e-6
    assert m.loc["XOVERNIGHT_1..N", "service_date"] == date(2026, 11, 23)
    assert abs(m.loc["XOVERNIGHT_1..N", "lateness_sec"] - 60.0) < 1e-6


def test_match_arrivals_zero_error_on_dst_transitions():
    g = _gtfs_with_overnight_and_dst()
    # Both DST Fall Back (2026-11-01) and Spring Forward (2026-03-08) at 08:00 local must yield 0s lateness
    t_fall = datetime(2026, 11, 1, 8, 0, tzinfo=NY_TZ).timestamp()
    t_spring = datetime(2026, 3, 8, 8, 0, tzinfo=NY_TZ).timestamp()
    arr = pd.DataFrame([
        {"trip_key": "20261101|048000_6..N01R", "trip_id": "048000_6..N01R", "route_id": "6",
         "start_date": "20261101", "stop_id": "631N", "arrival_ts": t_fall},
        {"trip_key": "20260308|048000_6..N01R", "trip_id": "048000_6..N01R", "route_id": "6",
         "start_date": "20260308", "stop_id": "631N", "arrival_ts": t_spring},
    ])
    m = match_arrivals(arr, g).set_index("start_date")
    assert abs(m.loc["20261101", "lateness_sec"]) < 1e-6
    assert abs(m.loc["20260308", "lateness_sec"]) < 1e-6
    assert service_midnight(date(2026, 11, 1)).timestamp() + 8 * 3600 == t_fall
    assert service_midnight(date(2026, 3, 8)).timestamp() + 8 * 3600 == t_spring
