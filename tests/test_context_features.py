"""Vectorised context features (time bands, MTA holiday schedules, causal hourly weather, disjoint alert / event /
NWS timelines), day-pattern profiles and the time-band lateness-carry tables agree with their definitions."""
from __future__ import annotations

from datetime import date, datetime

import numpy as np
import pandas as pd

from mta_delay_insights.models import context as C
from mta_delay_insights.models.arrival import Profiles
from mta_delay_insights.realtime import client_model as cm
from mta_delay_insights.sources.gtfs_static import NY_TZ


def _ts(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=NY_TZ).timestamp()


def test_time_features_bands_and_day_types():
    ts = np.array([_ts(2026, 9, 21, 8, 30), _ts(2026, 9, 21, 23), _ts(2026, 9, 26, 12), _ts(2026, 9, 27, 3), _ts(2026, 9, 7, 9)])  # Mon, Mon, Sat, Sun, Labor Day
    f = C.time_features(ts)
    assert f["band"].tolist() == [1, 4, 5, 6, 5] and f["daytype"].tolist() == [0, 0, 1, 2, 2]
    assert f["peak"].tolist() == [1, 0, 0, 0, 0] and f["holiday"].tolist() == [0, 0, 0, 0, 1] and f["weekend"].tolist() == [0, 0, 1, 1, 0]
    assert abs(f["hour"].iloc[0] - 8.5) < 1e-9 and f["dow"].tolist() == [0, 0, 5, 6, 0]
    for t, b in zip(ts[:4], f["band"].tolist()[:4]):
        assert cm.band_at(t) == C.BANDS[int(b)]


def test_mta_federal_holiday_daytypes_and_gtfs_override():
    # 2026 federal holidays:
    # - MLK Day (Jan 19): Saturday (1)
    # - Presidents' Day (Feb 16): Saturday (1)
    # - Juneteenth (Jun 19): Weekday (0)
    # - Columbus Day (Oct 12): Weekday (0)
    # - Veterans Day (Nov 11): Weekday (0)
    # - Thanksgiving (Nov 26): Sunday (2)
    ts = np.array([
        _ts(2026, 1, 19, 8),   # MLK Day -> Saturday
        _ts(2026, 2, 16, 8),   # Presidents' Day -> Saturday
        _ts(2026, 6, 19, 8),   # Juneteenth -> Weekday
        _ts(2026, 10, 12, 8),  # Columbus Day -> Weekday
        _ts(2026, 11, 11, 8),  # Veterans Day -> Weekday
        _ts(2026, 11, 26, 8),  # Thanksgiving -> Sunday
    ])
    f = C.time_features(ts)
    assert f["holiday"].tolist() == [1.0] * 6
    assert f["daytype"].tolist() == [1.0, 1.0, 0.0, 0.0, 0.0, 2.0]
    assert f["peak"].tolist() == [0.0, 0.0, 1.0, 1.0, 1.0, 0.0]
    # Explicit GTFS calendar override takes precedence
    f_ov = C.time_features(ts[:2], calendar_daytype={date(2026, 1, 19): 0})
    assert f_ov["daytype"].tolist() == [0.0, 1.0]


def test_weather_hourly_lookup_and_causal_trailing_24h():
    # Morning is dry (07:00 = 0 mm, 20 C); evening pours rain (18:00 = 15 mm, 35 C)
    hours = pd.date_range("2026-09-26 00:00", periods=24, freq="h")
    precip = [0.0] * 24
    temp = [20.0] * 24
    precip[18] = 15.0
    temp[18] = 35.0
    df = pd.DataFrame({"ts": hours, "temp_c": temp, "precip_mm": precip, "rain_mm": precip, "snow_cm": 0,
                       "wind_kmh": 5, "weather_code": [0] * 18 + [61] * 6})
    # Also pass a future-leaking daily summary with 15mm & 35C for the whole day!
    daily = pd.DataFrame([{"date": "2026-09-26", "precip_mm": 15.0, "temp_max_c": 35.0}])
    fc = C.FeatureContext.build(weather_daily=daily, weather_hourly=df)
    res = fc.frame(np.array([_ts(2026, 9, 26, 7, 30), _ts(2026, 9, 26, 19, 30), _ts(2026, 9, 25, 22)]), np.array(["6", "6", "6"]))
    # At 07:30: strictly causal trailing 24h sees 0.0 rain and 0.0 heat (NOT leaked 18:00 storm!)
    assert res["precip_mm"].iloc[0] == 0.0 and res["heat"].iloc[0] == 0.0
    # At 19:30: trailing 24h sees the 18:00 rain & heat
    assert res["precip_mm"].iloc[1] == 15.0 and res["heat"].iloc[1] == 1.0
    # Outside hourly coverage: NaN (not silent 0.0)
    assert np.isnan(res["precip_mm"].iloc[2]) and np.isnan(res["temp_c"].iloc[2])


def test_alert_timeline_matches_naive_loop_and_marks_uncovered_time():
    t0 = _ts(2026, 9, 26, 6)
    alerts = pd.DataFrame([
        {"alert_id": "a", "alert_type": "Delays", "header": "signal problems", "routes": ["6"], "active_start": t0, "active_end": t0 + 1800, "updated_at": t0, "last_seen_ts": t0 + 1800, "cause_category": "signal"},
        {"alert_id": "b", "alert_type": "Delays", "header": "sick passenger", "routes": ["6", "4"], "active_start": t0 + 600, "active_end": t0 + 3600, "updated_at": t0 + 600, "last_seen_ts": t0 + 3600, "cause_category": "medical"},
        {"alert_id": "c", "alert_type": "Planned - Part Suspended", "header": "planned work", "routes": ["F"], "active_start": t0 - 86400, "active_end": t0 + 86400, "updated_at": t0, "last_seen_ts": t0 + 3600, "cause_category": "planned"},
        {"alert_id": "d", "alert_type": "Delays", "header": "no routes listed", "routes": [], "active_start": t0 + 7000, "active_end": None, "updated_at": t0 + 7000, "last_seen_ts": t0 + 7200, "cause_category": None},
    ])
    tl = C.AlertTimeline.from_live(alerts)
    assert tl.coverage[0] == t0 + 1800 - 600 and tl.coverage[1] == t0 + 7200     # first poll - grace .. last poll
    ts = t0 + np.arange(-1200, 9000, 60.0)
    rng = np.random.default_rng(1)
    routes = rng.choice(["6", "4", "F", "L"], len(ts))
    f = tl.features(ts, routes)
    for i, (t, r) in enumerate(zip(ts, routes)):
        on = [a for a in alerts.itertuples(index=False) if (a.active_start <= t <= (a.active_end if pd.notna(a.active_end) else a.last_seen_ts + 1200)) and (not a.routes or r in a.routes)]
        delay = [a for a in on if not a.alert_type.startswith("Planned")]
        if t < tl.coverage[0] or t > tl.coverage[1]:
            assert np.isnan(f["alert_active"].iloc[i])
            continue
        assert f["alert_active"].iloc[i] == float(bool(delay)) and f["alert_n"].iloc[i] == len(delay)
        assert f["planned_active"].iloc[i] == float(any(a.alert_type.startswith("Planned") for a in on))
        if delay:
            newest = max(delay, key=lambda a: a.active_start)
            assert abs(f["alert_age_min"].iloc[i] - (t - newest.active_start) / 60) < 1e-6
            assert f["cause_code"].iloc[i] == C.cause_code(newest.cause_category)
        else:
            assert np.isnan(f["alert_age_min"].iloc[i]) and f["cause_code"].iloc[i] == 0
    assert f["net_alert_n"].max() == 2.0


def test_live_alert_snapshot_without_last_seen_ts_covers_now_and_10800s_expiry():
    """Live alerts_frame() omits last_seen_ts and updated_at < now: must NOT wipe live alerts to NaN,
    and open-ended live alerts must remain active for +10800s (aligned with status.py)."""
    t0 = _ts(2026, 10, 15, 8)
    live_snap = pd.DataFrame([
        {"alert_id": "x1", "alert_type": "Delays", "header": "signal problem", "routes": ["6"],
         "active_start": t0, "active_end": None, "updated_at": t0, "cause_category": "signal"},
    ])
    # Query 1 hour after updated_at (well beyond old +1200s expiry and > max(updated_at)!)
    now = t0 + 3600.0
    tl = C.AlertTimeline.from_live(live_snap, now=now)
    f = tl.features(np.array([now, t0 + 10000.0, t0 + 11500.0]), np.array(["6", "6", "6"]))
    assert f["alert_active"].iloc[0] == 1.0 and f["cause_code"].iloc[0] == C.cause_code("signal")
    assert f["alert_active"].iloc[1] == 1.0   # still within +10800s
    # Even when now=None (no explicit now), absence of last_seen_ts must not cap coverage[1] at updated_at
    tl_no_now = C.AlertTimeline.from_live(live_snap)
    f2 = tl_no_now.features(np.array([now]), np.array(["6"]))
    assert f2["alert_active"].iloc[0] == 1.0


def test_alert_timeline_merge_preserves_disjoint_coverage_blackout():
    """Merging archive (ending Aug 12) and live (starting Sep 24) must keep disjoint coverage intervals
    so blackout days return NaN rather than silent 0.0."""
    t_arch = _ts(2026, 8, 10, 8)
    t_gap = _ts(2026, 9, 1, 8)
    t_live = _ts(2026, 9, 26, 8)
    a1 = pd.DataFrame([{"alert_id": "a1", "alert_type": "Delays", "header": "signal", "routes": ["6"],
                        "active_start": t_arch, "active_end": t_arch + 3600, "updated_at": t_arch, "last_seen_ts": t_arch + 3600, "cause_category": "signal"}])
    a2 = pd.DataFrame([{"alert_id": "a2", "alert_type": "Delays", "header": "track", "routes": ["6"],
                        "active_start": t_live, "active_end": t_live + 3600, "updated_at": t_live, "last_seen_ts": t_live + 3600, "cause_category": "track"}])
    merged = C.AlertTimeline.from_live(a1, coverage=(t_arch, t_arch + 3600)).merge(
        C.AlertTimeline.from_live(a2, coverage=(t_live, t_live + 3600))
    )
    assert len(merged.coverage_intervals) == 2
    f = merged.features(np.array([t_arch + 600, t_gap, t_live + 600]), np.array(["6", "6", "6"]))
    assert f["alert_active"].iloc[0] == 1.0
    assert np.isnan(f["alert_active"].iloc[1]), "blackout gap between archive and live must be NaN"
    assert f["alert_active"].iloc[2] == 1.0


def test_event_and_nws_timelines_enforce_coverage_bounds():
    t0 = _ts(2026, 9, 26, 19)
    ev = pd.DataFrame([
        {"ts_start": t0, "ts_end": t0 + 3 * 3600, "kind": "venue_event", "weight": 0.9, "routes": ["7"], "title": "x"},
        {"ts_start": t0, "ts_end": t0 + 3600, "kind": "street_event", "weight": 0.5, "routes": [], "title": "y"},
        {"ts_start": t0 - 86400, "ts_end": t0 + 86400, "kind": "holiday", "weight": 1.0, "routes": [], "title": "z"},
        {"ts_start": t0, "ts_end": t0 + 3600, "kind": "news", "weight": 0.6, "routes": "[]", "title": "w"},
    ])
    tl = C.EventTimeline.from_frame(ev)
    f = tl.features(np.array([t0 + 600, t0 + 600, t0 + 5 * 3600, t0 - 10 * 86400]), np.array(["7", "A", "7", "7"]))
    assert f["venue_event_w"].tolist()[:3] == [0.9, 0.0, 0.9] and f["street_event_w"].tolist()[:3] == [0.5, 0.5, 0.0]
    assert f["news_w"].tolist()[:3] == [0.6, 0.6, 0.0] and f["holiday_event"].tolist()[:3] == [1.0, 1.0, 1.0]
    # 10 days before event data starts -> NaN, not silent 0.0
    assert np.isnan(f["street_event_w"].iloc[3]) and np.isnan(f["venue_event_w"].iloc[3])
    # Unprovided events_df=None -> NaN
    assert C.EventTimeline.from_frame(None).features(np.array([t0]), np.array(["7"]))["street_event_w"].isna().all()

    # NWSTimeline coverage bounds
    nws = pd.DataFrame([{"onset_ts": t0, "ends_ts": t0 + 7200, "severity": "Severe"}])
    ntl = C.NWSTimeline.from_frame(nws)
    nf = ntl.features(np.array([t0 + 600, t0 - 10 * 86400]))
    assert nf["nws_any"].iloc[0] == 1.0 and nf["nws_severe"].iloc[0] == 1.0
    assert np.isnan(nf["nws_any"].iloc[1]) and np.isnan(nf["nws_severe"].iloc[1])
    assert C.NWSTimeline.from_frame(None).features(np.array([t0]))["nws_any"].isna().all()


def test_profiles_shrink_toward_route_level_and_apply():
    rng = np.random.default_rng(0)
    n = 4000
    rows = pd.DataFrame({"trip_key": [f"t{i // 4}" for i in range(n)], "u": rng.choice(["a", "b"], n), "d": rng.choice(["c", "d"], n),
                         "route_id": "6", "direction": "N", "k": 2, "daytype": rng.choice([0, 1], n), "hour": rng.choice([8.0, 13.0], n),
                         "lateness_u": rng.normal(40, 10, n)})
    rows["delta_sec"] = np.where((rows["daytype"] == 0) & (rows["hour"] == 8.0), 90.0, 10.0) + rng.normal(0, 5, n)
    p = Profiles().fit(rows)
    assert p.ready and p.n_rows == n
    probe = pd.DataFrame({"u": ["a", "a", "zz"], "d": ["c", "c", "zz"], "route_id": "6", "direction": "N", "k": 2, "daytype": [0, 1, 0], "hour": [8.2, 8.0, 8.0], "lateness_u": 0.0})
    f = p.apply(probe)
    assert abs(f["prof_seg_excess"].iloc[0] - 90) < 8 and abs(f["prof_seg_excess"].iloc[1] - 10) < 8
    assert abs(f["prof_seg_excess"].iloc[2] - 90) < 8              # unseen segment: route / k / day type / hour fallback
    assert abs(f["prof_route_lateness"].iloc[0] - 40) < 5


def test_carry_lookup_falls_back_route_band_route_band_all():
    table = lambda v: {"slope": [v], "intercept": [0.0], "resid_std": [30.0], "n": [10]}
    model = {"lateness_carry": {"all": table(1.0), "by_route": {"6": table(0.8)}, "by_band": {"am_peak": table(0.9)},
                                "by_route_band": {"6": {"am_peak": table(0.7)}}}}
    assert cm.carry_at(model, "6", 1, "am_peak")["slope"] == 0.7
    assert cm.carry_at(model, "6", 1, "midday")["slope"] == 0.8
    assert cm.carry_at(model, "L", 1, "am_peak")["slope"] == 0.9
    assert cm.carry_at(model, "L", 1, "midday")["slope"] == 1.0
    assert cm.carry_at(model, "6", 1)["slope"] == 0.8 and cm.carry_at(model, "6", 2, "am_peak") is None
    assert cm.band_of_hour(8, 0) == 1 and cm.band_of_hour(12, 5) == 5 and cm.band_of_hour(2, 6) == 6 and cm.band_of_hour(22, 2) == 4
