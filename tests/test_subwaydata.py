import io
import tarfile
from datetime import date

import pandas as pd

from mta_delay_insights.sources import subwaydata

TRIPS = """trip_uid,trip_id,route_id,direction_id,start_time,vehicle_id,last_observed,marked_past,num_updates,num_schedule_changes,num_schedule_rewrites
1790136000_7..S,024000_7..S,7,1,1790136000,07 0400 MST/34H,1790153339,1790153342,1933,0,0
1790136420_4..N13R,024700_4..N13R,4,0,1790136420,04 0407  NLT/WDL,1790156261,,2848,0,0
"""
STOPS = """trip_uid,stop_id,track,arrival_time,departure_time,last_observed,marked_past
1790136000_7..S,701S,2,,1790150400,1790150420,1790150423
1790136000_7..S,702S,1,1790150632,1790150652,1790150654,1790150657
1790136420_4..N13R,401N,1,1790140000,1790140020,1790140030,
1790136420_4..N13R,402N,1,,,1790140100,
"""


def _archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tf:
        for name, text in (("subwaydatanyc_2026-09-23_trips.csv", TRIPS), ("subwaydatanyc_2026-09-23_stop_times.csv", STOPS)):
            data = text.encode(); info = tarfile.TarInfo(name); info.size = len(data); tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_parse_and_normalise():
    trips, stops = subwaydata.parse_archive(_archive())
    arr = subwaydata.to_arrivals(trips, stops)
    assert len(arr) == 3
    # start_time is the service day at 00:00 UTC plus the origin time in the trip id (04:00 -> 240.00)
    assert subwaydata._origin_sec("024000_7..S") == 14400 and (arr["start_date"] == "20260923").all()
    assert (subwaydata.to_arrivals(trips, stops, service_date=date(2026, 9, 23))["start_date"] == "20260923").all()                      # the row with neither arrival nor departure is dropped
    r = arr[arr["stop_id"] == "701S"].iloc[0]
    assert r["arrival_ts"] == 1790150400 and r["direction"] == "S" and r["train_id"] == "07 0400 MST/34H" and r["actual_track"] == "2"
    assert r["trip_key"] == "20260923|024000_7..S" and r["confidence"] == 0.95 and r["source"] == "subwaydata"
    r4 = arr[arr["stop_id"] == "401N"].iloc[0]
    assert r4["confidence"] == 0.4 and r4["route_id"] == "4", "null marked_past gets conf=0.4 (< 0.6 training threshold)"
    assert list(arr.columns) == list(subwaydata.ARRIVAL_COLUMNS)


def test_overnight_start_date_derivation_and_phantom_filtering():
    from datetime import datetime
    from mta_delay_insights.sources.gtfs_static import NY_TZ

    def ts(y, mo, d, h, mi=0):
        return int(datetime(y, mo, d, h, mi, tzinfo=NY_TZ).timestamp())

    # Packaged in 2026-11-23 archive file (service_date=date(2026, 11, 23)), containing:
    # 1) 00:03:30 trip on 2026-11-24 (origin < 21600, arriving 2026-11-24 00:05) -> start_date must be 20261124
    # 2) >24:00 trip 144900_1..N15R (origin=86940 >= 86400, arriving 2026-11-24 00:09) -> start_date must be 20261123
    # 3) late-evening trip 134600_2..N14R (origin=80760, arriving 2026-11-24 00:05) -> start_date must be 20261123
    # 4) 06:05 morning trip arriving slightly early at 05:57 on 2026-11-24 -> start_date must be 20261124
    trips = pd.DataFrame([
        {"trip_uid": "u1", "trip_id": "000350_7..N", "route_id": "7", "start_time": ts(2026, 11, 24, 0, 3), "vehicle_id": "v1", "num_updates": 20},
        {"trip_uid": "u2", "trip_id": "144900_1..N15R", "route_id": "1", "start_time": ts(2026, 11, 24, 0, 9), "vehicle_id": "v2", "num_updates": 20},
        {"trip_uid": "u3", "trip_id": "134600_2..N14R", "route_id": "2", "start_time": ts(2026, 11, 23, 22, 26), "vehicle_id": "v3", "num_updates": 20},
        {"trip_uid": "u4", "trip_id": "036500_6..N01R", "route_id": "6", "start_time": ts(2026, 11, 24, 6, 5), "vehicle_id": "v4", "num_updates": 20},
    ])
    t_ov = ts(2026, 11, 24, 0, 5)
    t_24 = ts(2026, 11, 24, 0, 9)
    t_am = ts(2026, 11, 24, 5, 57)
    stops = pd.DataFrame([
        # Valid stop
        {"trip_uid": "u1", "stop_id": "701N", "track": "1", "arrival_time": t_ov, "departure_time": t_ov + 20, "last_observed": t_ov + 10, "marked_past": t_ov + 15},
        # Phantom future prediction (arrival 20m after last_observed, even with marked_past set!)
        {"trip_uid": "u1", "stop_id": "702N", "track": "1", "arrival_time": t_ov + 1200, "departure_time": t_ov + 1220, "last_observed": t_ov + 10, "marked_past": t_ov + 15},
        # Valid >24:00 trip stop
        {"trip_uid": "u2", "stop_id": "101N", "track": "1", "arrival_time": t_24, "departure_time": t_24 + 20, "last_observed": t_24 + 5, "marked_past": t_24 + 10},
        # Valid late-evening spillover stop
        {"trip_uid": "u3", "stop_id": "201N", "track": "2", "arrival_time": t_ov, "departure_time": t_ov + 20, "last_observed": t_ov + 5, "marked_past": t_ov + 10},
        # Valid early-departing 06:05 trip at 05:57
        {"trip_uid": "u4", "stop_id": "631N", "track": "4", "arrival_time": t_am, "departure_time": t_am + 20, "last_observed": t_am + 5, "marked_past": t_am + 10},
        # Null marked_past but non-future timestamp -> kept with conf=0.4
        {"trip_uid": "u4", "stop_id": "630N", "track": "4", "arrival_time": t_am + 90, "departure_time": t_am + 110, "last_observed": t_am + 100, "marked_past": None},
    ])

    arr = subwaydata.to_arrivals(trips, stops, service_date=date(2026, 11, 23))
    by_stop = arr.set_index("stop_id")
    assert "702N" not in by_stop.index, "future phantom (> last_seen + 180s) must be dropped when filter_phantoms=True"
    assert by_stop.loc["701N", "start_date"] == "20261124" and by_stop.loc["701N", "trip_key"] == "20261124|000350_7..N"
    assert by_stop.loc["101N", "start_date"] == "20261123" and by_stop.loc["101N", "trip_key"] == "20261123|144900_1..N15R"
    assert by_stop.loc["201N", "start_date"] == "20261123"
    assert by_stop.loc["631N", "start_date"] == "20261124" and by_stop.loc["631N", "confidence"] == 0.95
    assert by_stop.loc["630N", "confidence"] == 0.4

    # With filter_phantoms=False, phantom row is retained but flagged with conf=0.4
    raw_arr = subwaydata.to_arrivals(trips, stops, service_date=date(2026, 11, 23), filter_phantoms=False).set_index("stop_id")
    assert "702N" in raw_arr.index and raw_arr.loc["702N", "confidence"] == 0.4


def test_backfill_days_tolerates_failures():
    def fetch(d):
        if d == date(2026, 9, 22):
            raise RuntimeError("404")
        return _archive()
    out = subwaydata.backfill_days([date(2026, 9, 23), date(2026, 9, 22)], fetch=fetch)
    assert len(out[date(2026, 9, 23)]) == 3 and out[date(2026, 9, 22)].empty and "404" in out[date(2026, 9, 22)].attrs["error"]
    assert subwaydata.missing_days({"2026-09-24"}, 3, today=date(2026, 9, 25)) == [date(2026, 9, 23), date(2026, 9, 22)]
