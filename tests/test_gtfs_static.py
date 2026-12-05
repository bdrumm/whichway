from datetime import date, datetime
import io
import zipfile

from mta_delay_insights.sources.gtfs_static import (NY_TZ, StaticGTFS, direction_from_stop_id, direction_from_trip_id,
                                                    gtfs_time_to_seconds, origin_time_seconds, rt_trip_suffix, service_midnight)


def test_time_helpers():
    assert gtfs_time_to_seconds("00:06:00") == 360
    assert gtfs_time_to_seconds("25:10:30") == 25 * 3600 + 630
    assert direction_from_stop_id("631N") == "N" and direction_from_stop_id("631") is None
    assert direction_from_trip_id("089150_6..S01R") == "S"
    assert rt_trip_suffix("ASP26GEN-6091-Weekday-00_007800_6..N01R") == "007800_6..N01R"
    assert rt_trip_suffix("007800_6..N01R") == "007800_6..N01R"
    from mta_delay_insights.sources.gtfs_static import rt_trip_stem
    assert rt_trip_stem("AFA25GEN-L050-Weekday-00_020300_L..N01R") == "020300_L..N" == rt_trip_stem("020300_L..N")
    assert rt_trip_stem("019400_G..S") == "019400_G..S"
    assert origin_time_seconds("007800_6..N01R") == 78 * 60


def test_station_lookup_and_topology(static):
    st = static.find_stations("Grand Central")
    assert list(st["stop_id"]) == ["631"]
    assert static.platform_for("631", "N") == "631N"
    assert static.routes_serving("631N") == ["4", "6"]
    assert static.upstream_stops("6", "N", "631N", 3) == ["632N", "633N", "634N"]
    assert static.upstream_stops("4", "N", "631N", 3) == ["635N", "640N"]
    assert static.terminal_stop("6", "N") == "640N"
    merges = static.merge_routes_upstream("6", "N", "631N", 6)
    assert "4" in merges and "635N" in merges["4"]


def test_schedule_events_and_headways(static):
    d = date(2026, 9, 9)  # Wednesday
    assert static.active_services(d) == {"Weekday"}
    ev = static.scheduled_stop_events("631N", d, ["6"])
    assert len(ev) > 100
    assert (ev["direction"] == "N").all()
    hw = static.scheduled_headways("631N", d, ["6"])
    peak = hw[(hw["arrival_sec"] >= 8 * 3600) & (hw["arrival_sec"] < 9 * 3600)]
    assert peak["headway_sec"].median() == 240
    rt_id = ev.iloc[10]["trip_id"].split("_", 1)[1]
    assert static.match_trip(rt_id, d) == ev.iloc[10]["trip_id"]
    assert static.match_trip("999999_6..N01R", d) is None


def test_service_midnight_dst_noon_minus_12h():
    # Normal non-DST day: equals local 00:00
    m_sep = service_midnight(date(2026, 9, 9))
    assert m_sep == datetime(2026, 9, 9, 0, 0, tzinfo=NY_TZ)
    # DST Fall Back (2026-11-01): noon EST minus 12h so 08:00 and 12:00 have 0s error
    m_fall = service_midnight(date(2026, 11, 1))
    assert m_fall.timestamp() + 12 * 3600 == datetime(2026, 11, 1, 12, 0, tzinfo=NY_TZ).timestamp()
    assert m_fall.timestamp() + 8 * 3600 == datetime(2026, 11, 1, 8, 0, tzinfo=NY_TZ).timestamp()
    assert m_fall.timestamp() + 17 * 3600 == datetime(2026, 11, 1, 17, 0, tzinfo=NY_TZ).timestamp()
    # DST Spring Forward (2026-03-08): noon EDT minus 12h so 08:00 and 12:00 have 0s error
    m_spring = service_midnight(date(2026, 3, 8))
    assert m_spring.timestamp() + 12 * 3600 == datetime(2026, 3, 8, 12, 0, tzinfo=NY_TZ).timestamp()
    assert m_spring.timestamp() + 8 * 3600 == datetime(2026, 3, 8, 8, 0, tzinfo=NY_TZ).timestamp()
    assert m_spring.timestamp() + 17 * 3600 == datetime(2026, 3, 8, 17, 0, tzinfo=NY_TZ).timestamp()


def _mini_gtfs_bytes(extra_trips: list[tuple] = (), extra_st: list[tuple] = (), cal_dates: list[tuple] = ()) -> bytes:
    stops = "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station\n" \
            "640N,Brooklyn Bridge,40.71,-74.00,0,640\n635N,14 St,40.73,-73.99,0,635\n631N,Grand Central,40.75,-73.97,0,631\n" \
            "A65N,Lefferts Blvd,40.68,-73.82,0,A65\nA02N,Inwood-207 St,40.86,-73.92,0,A02\n" \
            "S01N,Franklin Av,40.68,-73.95,0,S01\nD26N,Prospect Park,40.66,-73.96,0,D26\n"
    routes = "route_id,route_short_name,route_long_name,route_type\n6,6,Lex,1\nA,A,8 Av,1\nFS,FS,Franklin Shuttle,1\n"
    trips = ["route_id,service_id,trip_id,direction_id",
             "6,Weekday,W_048000_6..N01R,0",
             "6,Weekday,W_049000_6..N01R,0",
             "6,Saturday,S_050000_6..N01R,0",
             "6,Sunday,U_051000_6..N01R,0"] + [",".join(r) for r in extra_trips]
    st = ["trip_id,arrival_time,departure_time,stop_id,stop_sequence",
          "W_048000_6..N01R,08:00:00,08:00:00,640N,1",
          "W_048000_6..N01R,08:05:00,08:05:00,635N,2",
          "W_048000_6..N01R,08:10:00,08:10:00,631N,3",
          "W_049000_6..N01R,08:10:00,08:10:00,640N,1",
          "W_049000_6..N01R,08:15:00,08:15:00,635N,2",
          "W_049000_6..N01R,08:20:00,08:20:00,631N,3"] + [",".join(r) for r in extra_st]
    cal = "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n" \
          "Weekday,1,1,1,1,1,0,0,20261101,20261231\n" \
          "Saturday,0,0,0,0,0,1,0,20261101,20261231\n" \
          "Sunday,0,0,0,0,0,0,1,20261101,20261231\n"
    cd = ["service_id,date,exception_type"] + [",".join(r) for r in cal_dates]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("stops.txt", stops)
        zf.writestr("routes.txt", routes)
        zf.writestr("trips.txt", "\n".join(trips) + "\n")
        zf.writestr("stop_times.txt", "\n".join(st) + "\n")
        zf.writestr("calendar.txt", cal)
        zf.writestr("calendar_dates.txt", "\n".join(cd) + "\n")
    return buf.getvalue()


def test_all_trip_terminals_includes_short_turns_branches_and_shuttles():
    raw = _mini_gtfs_bytes(
        extra_trips=[("6", "Weekday", "W_052000_6..N02R", "0"), ("A", "Weekday", "W_053000_A..N01R", "0"),
                     ("FS", "Weekday", "W_054000_FS..N01R", "0")],
        extra_st=[
            # Short-turn 6 trip ending at 635N (not canonical end 631N)
            ("W_052000_6..N02R", "08:40:00", "08:40:00", "640N", "1"),
            ("W_052000_6..N02R", "08:45:00", "08:45:00", "635N", "2"),
            # A branch from Lefferts A65N to Inwood A02N
            ("W_053000_A..N01R", "08:50:00", "08:50:00", "A65N", "1"),
            ("W_053000_A..N01R", "09:40:00", "09:40:00", "A02N", "2"),
            # Franklin shuttle FS
            ("W_054000_FS..N01R", "09:00:00", "09:00:00", "D26N", "1"),
            ("W_054000_FS..N01R", "09:08:00", "09:08:00", "S01N", "2"),
        ],
    )
    g = StaticGTFS.load(raw)
    terms = g.all_trip_terminals()
    assert ("6", "N", "640N") in terms and ("6", "N", "631N") in terms
    assert ("6", "N", "635N") in terms, "short-turn terminal must be included"
    assert ("A", "N", "A65N") in terms and ("A", "N", "A02N") in terms
    assert ("FS", "N", "D26N") in terms and ("FS", "N", "S01N") in terms
    assert g.all_terminal_stops(["6"]) == {"640N", "631N", "635N"}
    assert g.all_terminal_stops(["FS"]) == {"D26N", "S01N"}
    assert g.all_terminal_stops() == {"640N", "631N", "635N", "A65N", "A02N", "D26N", "S01N"}


def test_service_daytype_inspects_gtfs_calendar_and_holidays():
    raw = _mini_gtfs_bytes(cal_dates=[
        ("Sunday", "20261126", "1"), ("Weekday", "20261126", "2"),   # Thanksgiving -> Sunday schedule
        ("Saturday", "20261127", "1"), ("Weekday", "20261127", "2"), # Hypothetical Saturday holiday
    ])
    g = StaticGTFS.load(raw)
    assert g.service_daytype(date(2026, 11, 11)) == 0   # Veterans Day runs Weekday
    assert g.service_daytype(date(2026, 11, 14)) == 1   # Saturday
    assert g.service_daytype(date(2026, 11, 15)) == 2   # Sunday
    assert g.service_daytype(date(2026, 11, 26)) == 2   # Thanksgiving -> Sunday from calendar_dates
    assert g.service_daytype(date(2026, 11, 27)) == 1   # Saturday override from calendar_dates
    # Outside calendar span: graceful weekday fallback
    assert g.service_daytype(date(2026, 9, 9)) == 0     # Wednesday
    assert g.service_daytype(date(2026, 9, 12)) == 1    # Saturday
    assert g.service_daytype(date(2026, 9, 13)) == 2    # Sunday
