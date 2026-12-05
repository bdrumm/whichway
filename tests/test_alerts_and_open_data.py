import json
from pathlib import Path

import pandas as pd

from mta_delay_insights.sources import alerts as al
from mta_delay_insights.sources import events as ev_src
from mta_delay_insights.sources import open_data as od
from mta_delay_insights.sources import weather as wx

FIX = Path(__file__).parent / "fixtures"


def test_classify_cause():
    assert al.classify_cause("Northbound 6 trains are running with delays because of signal problems at 33 St") == "signal"
    assert al.classify_cause("delays because of a person struck by a train") == "person_on_track"
    assert al.classify_cause("NYPD activity at 14 St") == "police"
    assert al.classify_cause("a train with mechanical problems at Canal St") == "rolling_stock"
    assert al.classify_cause("service change: planned work") == "planned_work"
    assert al.classify_cause("some text") == "unknown"
    assert al.is_planned("Planned - Part Suspended")
    assert not al.is_planned("Delays")
    assert al.alert_kind("Boarding Change") == "notice" and al.alert_kind("Reduced Service") == "delay"
    assert al.alert_kind("Delays") == "delay" and al.alert_kind("Special Schedule") == "planned"
    assert al.classify_cause("[6] runs every 8 minutes") == "reduced_service"
    assert al.classify_cause("all [2] trains at E 180 St board from the uptown platform") == "unknown"
    assert al.classify_cause("delays after we conducted urgent track maintenance at Grand Central") == "track"


def test_alerts_frame_from_fixture():
    df = al.alerts_frame(json.loads((FIX / "subway_alerts_sample.json").read_text()))
    assert len(df) == 3
    sig = df[df["alert_id"] == "lmm:alert:1001"].iloc[0]
    assert sig["alert_type"] == "Delays" and sig["cause_category"] == "signal" and not sig["planned"]
    assert sig["routes"] == ["6"] and sig["active_start"] == 1757336400
    planned = df[df["planned"]]
    assert len(planned) == 1 and planned.iloc[0]["routes"] == ["4", "5"]
    active = al.alerts_active_at(df, 1757337000, route_id="6")
    assert set(active["alert_id"]) == {"lmm:alert:1001"}
    assert al.alerts_active_at(df, 1757337000, route_id="L").empty


def test_open_data_normalizers():
    rows = json.loads((FIX / "trains_delayed_sample.json").read_text())
    td = od.normalize_trains_delayed(pd.DataFrame(rows))
    assert set(td.columns) >= {"month", "line", "reporting_category", "delays"}
    assert td["delays"].sum() == 2600
    assert td["month"].iloc[0] == pd.Timestamp("2026-08-01")
    cj = od.normalize_customer_journey(pd.DataFrame([{"month": "2026-08-01T00:00:00", "line": "6", "period": "peak",
                                                      "additional_platform_time": "1.23", "customer_journey_time_performance": "0.81"}]))
    assert cj["additional_platform_time"].iloc[0] == 1.23
    hourly = od.normalize_hourly_ridership(pd.DataFrame([
        {"transit_timestamp": "2026-09-09T08:00:00", "station_complex_id": "610", "station_complex": "GC", "ridership": "100", "transfers": "5"},
        {"transit_timestamp": "2026-09-09T08:00:00", "station_complex_id": "610", "station_complex": "GC", "ridership": "50", "transfers": "1"},
        {"transit_timestamp": "2026-09-13T08:00:00", "station_complex_id": "610", "station_complex": "GC", "ridership": "40", "transfers": "1"},
    ]))
    assert len(hourly) == 2 and hourly["ridership"].max() == 150
    prof = od.ridership_profile(hourly)
    assert prof[prof["day_type"] == "weekday"]["riders_per_hour"].iloc[0] == 150
    assert prof[prof["day_type"] == "weekend"]["riders_per_hour"].iloc[0] == 40


def test_weather_frame_and_daily():
    payload = {"hourly": {"time": ["2026-09-09T00:00", "2026-09-09T01:00"], "temperature_2m": [20, 33],
                          "precipitation": [6.0, 0.0], "rain": [6.0, 0.0], "snowfall": [0, 0],
                          "wind_speed_10m": [10, 55], "weather_code": [61, 0]}}
    df = wx.weather_frame(payload)
    assert df["heavy_rain"].tolist() == [True, False]
    assert df["extreme_heat"].tolist() == [False, True]
    assert df["adverse"].all()
    daily = wx.daily_summary(df)
    assert daily.iloc[0]["adverse_hours"] == 2 and daily.iloc[0]["precip_mm"] == 6.0
    assert "ts_epoch" in df.columns and df["ts_epoch"].iloc[1] - df["ts_epoch"].iloc[0] == 3600.0


def test_weather_dst_fallback_preserves_both_0100_hours_and_uses_ny_tz(monkeypatch):
    payload = {"hourly": {
        "time": ["2026-11-01T00:00", "2026-11-01T01:00", "2026-11-01T01:00", "2026-11-01T02:00"],
        "temperature_2m": [10.0, 11.0, 12.0, 13.0],
        "precipitation": [0.0, 1.5, 3.0, 0.0],
        "rain": [0.0, 1.5, 3.0, 0.0],
        "snowfall": [0.0, 0.0, 0.0, 0.0],
        "wind_speed_10m": [5.0, 5.0, 5.0, 5.0],
        "weather_code": [0, 61, 61, 0],
    }}
    df = wx.weather_frame(payload)
    assert len(df) == 4
    diffs = df["ts_epoch"].diff().dropna().tolist()
    assert diffs == [3600.0, 3600.0, 3600.0], "DST fall-back 01:00 EDT and 01:00 EST must be 3600s apart"

    # fetch_recent_hourly filters against NY_TZ now (during 01:30 EDT, 01:00 EST is still in the future!)
    class _Resp:
        def raise_for_status(self): pass
        def json(self): return payload

    monkeypatch.setattr(wx.requests, "get", lambda *a, **k: _Resp())
    orig_now = pd.Timestamp.now
    monkeypatch.setattr(pd.Timestamp, "now", classmethod(lambda cls, tz=None: pd.Timestamp("2026-11-01 01:30:00-04:00") if tz else orig_now()))
    recent = wx.fetch_recent_hourly(past_days=1)
    assert len(recent) == 2 and recent["temp_c"].tolist() == [10.0, 11.0]


def test_events_route_regex_case_sensitive_pagination_and_low_impact_filter(monkeypatch):
    # Case-sensitive ROUTE_PATTERN: "a train" must NOT match route "A"!
    rss = """<rss><channel>
      <item><title>Homeless New Yorkers struggle to catch a train on a line</title><pubDate>Thu, 25 Sep 2026 08:00:00 -0400</pubDate></item>
      <item><title>A train and 6 line delays after signal problem</title><pubDate>Thu, 25 Sep 2026 09:00:00 -0400</pubDate></item>
    </channel></rss>"""
    rows = ev_src.parse_rss(rss)
    assert len(rows) == 2
    assert rows[0]["routes"] == [], "'a train' and 'a line' must NOT match route A"
    assert rows[1]["routes"] == ["6", "A"]

    # Youth/adult sports route-less permits filtered by default, zero-weighted when kept
    raw = pd.DataFrame([
        {"event_name": "Little League", "event_type": "Sport - Youth", "start_date_time": "2026-10-10T09:00:00",
         "end_date_time": "2026-10-10T12:00:00", "event_borough": "Brooklyn"},
        {"event_name": "Softball", "event_type": "Sport - Adult", "start_date_time": "2026-10-10T13:00:00",
         "end_date_time": "2026-10-10T15:00:00", "event_borough": "Queens"},
        {"event_name": "NYC Parade", "event_type": "Parade", "start_date_time": "2026-10-10T10:00:00",
         "end_date_time": "2026-10-10T14:00:00", "event_borough": "Manhattan"},
    ])
    filtered = ev_src.normalize_nyc_events(raw)
    assert len(filtered) == 1 and filtered.iloc[0]["title"] == "NYC Parade" and filtered.iloc[0]["weight"] == 0.8
    unfiltered = ev_src.normalize_nyc_events(raw, filter_low_impact=False).set_index("title")
    assert len(unfiltered) == 3
    assert unfiltered.loc["Little League", "weight"] == 0.0 and unfiltered.loc["Softball", "weight"] == 0.0

    # Socrata pagination past page_size, capped safely at max_rows
    calls = []

    class _Resp:
        def __init__(self, data): self._data = data
        def raise_for_status(self): pass
        def json(self): return self._data

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(dict(params))
        off = params["$offset"]; lim = params["$limit"]
        total = 5
        chunk = [{"event_name": f"Parade {i}", "event_type": "Parade", "start_date_time": "2026-10-10T10:00:00",
                  "end_date_time": "2026-10-10T12:00:00", "event_borough": "Manhattan"}
                 for i in range(off, min(total, off + lim))]
        return _Resp(chunk)

    monkeypatch.setattr(ev_src.requests, "get", fake_get)
    paged = ev_src.fetch_nyc_permitted_events(page_size=2, max_rows=10)
    assert len(paged) == 5 and [c["$offset"] for c in calls] == [0, 2, 4]
    calls.clear()
    capped = ev_src.fetch_nyc_permitted_events(page_size=2, max_rows=3)
    assert len(capped) == 3 and [c["$limit"] for c in calls] == [2, 1]
