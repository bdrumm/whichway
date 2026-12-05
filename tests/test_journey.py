import json
from datetime import date, timedelta

import pandas as pd

from mta_delay_insights import synthetic
from mta_delay_insights.realtime import build_live, live_trains
from mta_delay_insights.realtime.journey import JourneyModel, fit_journey, plan_journey, resolve_journeys
from mta_delay_insights.sources import events as events_src
from mta_delay_insights.sources.gtfs_static import service_midnight
from mta_delay_insights.storage.db import Store
from tests.conftest import START

CFG = {"journeys": [
    {"id": "usq-59", "label": "Union Sq to 59 St via 6 then 4",
     "legs": [{"from": {"station": "14 St-Union Sq", "direction": "N", "routes": ["6"]}, "to": {"station": "Grand Central", "direction": "N", "routes": ["6"]}},
              {"transfer_min": 1, "from": {"station": "Grand Central", "direction": "N", "routes": ["4"]}, "to": {"station": "59 St", "direction": "N", "routes": ["4"]}}]},
    {"id": "direct", "label": "Bleecker to 59 St on the 6",
     "legs": [{"from": {"station": "Bleecker St", "direction": "N", "routes": ["6"]}, "to": {"station": "59 St", "direction": "N", "routes": ["6"]}}]},
]}


def _setup(static, scenario="signal", days=8):
    sc = synthetic.Scenario("t", START, START + timedelta(days=days), START + timedelta(days=2 * days),
                            issues=list(synthetic.SCENARIOS[scenario]), directions=("N",))
    sim = synthetic.simulate(static, sc)
    store = Store(":memory:"); store.insert_arrivals(sim.arrivals); store.upsert_alerts(sim.alerts, seen_ts=0)
    last = sc.end - timedelta(days=1)
    while last.weekday() >= 5:
        last -= timedelta(days=1)
    now = service_midnight(last).timestamp() + 8 * 3600 + 20 * 60
    return sim, store, now


def test_resolve_journeys(static):
    specs = resolve_journeys(static, CFG)
    assert [s.id for s in specs] == ["usq-59", "direct"]
    leg = specs[0].legs[0]
    assert leg.from_stop == "635N" and leg.to_stop == "631N" and leg.routes == ["6"]
    assert leg.stops[0] == "635N" and leg.stops[-1] == "631N" and len(leg.stops) == 5
    assert specs[0].legs[1].transfer_min == 1 and specs[0].legs[1].from_stop == "631N" and specs[0].legs[1].to_stop == "629N"
    assert specs[1].legs[0].stops[-1] == "629N"


def test_fit_journey_learns_from_history(static):
    sim, store, now = _setup(static)
    spec = resolve_journeys(static, CFG)[0]
    events = events_src.holiday_events(START - timedelta(days=30), START + timedelta(days=30))
    model, table = fit_journey(store, static, spec, sim.alerts, sim.weather_daily, events, now)
    assert model.n_samples > 500 and not table.empty
    assert set(["journey_id", "leg", "ride_sec", "sched_ride_sec", "excess_sec", "alert_active", "holiday"]).issubset(table.columns)
    leg0 = model.legs[0]
    assert leg0.n > 200 and "6" in leg0.sched_ride and leg0.sched_ride["6"].get("8")
    assert leg0.wait["6"]["8"]["expected"] > 60
    # the signal scenario makes rides longer while alerts are active: the coefficient is positive
    assert leg0.coef["alert_active"] > 30
    lo, hi = leg0.spread("6", "peak")
    assert lo < 0 < hi
    d = json.loads(json.dumps(model.to_dict()))
    assert JourneyModel.from_dict(d).legs[0].coef["alert_active"] == leg0.coef["alert_active"]


def test_plan_journey_enumerates_catchable_trains(static):
    sim, store, now = _setup(static)
    specs = resolve_journeys(static, CFG)
    model, _ = fit_journey(store, static, specs[0], sim.alerts, sim.weather_daily, None, now)
    feed_key, _, data = synthetic.to_rt_snapshots(sim.arrivals, now, now, poll_interval=30)[0]
    trains = live_trains({feed_key: data}, static, now)
    p = plan_journey(specs[0], model, trains, static, now, sim.alerts, sim.weather_daily, None)
    assert p["options"] and p["best"]
    best = p["best"]
    assert best["depart_ts"] >= now - 30 and best["arrive_ts"] > best["depart_ts"]
    assert len(best["legs"]) == 2 and best["legs"][1]["transfer_sec"] == 60
    assert best["legs"][0]["ride_sec"] > 60 and best["legs"][0]["sched_ride_sec"] > 0
    assert best["total_lo_sec"] <= best["total_sec"] <= best["total_hi_sec"]
    assert all(o["arrive_ts"] >= p["options"][0]["arrive_ts"] for o in p["options"])
    assert p["stringline"][0]["stops"][0]["stop_id"] == "635N" and p["stringline"][0]["trains"]
    # without a model the planner still works on priors
    p2 = plan_journey(specs[1], None, trains, static, now)
    assert p2["options"] and p2["best"]["legs"][0]["ride_source"] == "feed"
    live = build_live({feed_key: data}, sim.alerts, static, [], None, now, journeys=specs, journey_models={specs[0].id: model})
    assert [j["id"] for j in live["journeys"]] == ["usq-59", "direct"]
    json.dumps(live, default=str)


def test_event_features_and_holidays():
    rss = "<rss><channel><item><title>F train delays after signal problems</title><pubDate>Thu, 25 Sep 2026 08:00:00 -0400</pubDate></item></channel></rss>"
    news = pd.DataFrame(events_src.parse_rss(rss))
    assert news.iloc[0]["routes"] == ["F"] and news.iloc[0]["weight"] == 0.6
    ts = float(news.iloc[0]["ts_start"]) + 600
    f = events_src.event_features(news, ts, ["F"])
    assert f["news_w"] == 0.6 and f["events_any"] == 0.6
    assert events_src.event_features(news, ts, ["L"])["news_w"] == 0.0
    hol = events_src.us_federal_holidays(2026)
    assert date(2026, 11, 26) in hol and date(2026, 7, 3) in hol   # Thanksgiving; July 4 observed on Friday
    ev = events_src.normalize_nyc_events(pd.DataFrame([{"event_name": "Marathon", "start_date_time": "2026-11-01T08:00:00",
                                                        "end_date_time": "2026-11-01T16:00:00", "event_type": "Race", "event_borough": "Manhattan"}]))
    assert ev.iloc[0]["weight"] == 0.8 and ev.iloc[0]["kind"] == "race"


def test_standardized_ridge_multi_route_dep0_sync_and_leave_by_departure_hour(static):
    import numpy as np
    from mta_delay_insights.realtime.journey import FEATURES, LegModel, LegSpec, JourneyModel, JourneySpec, fit_leg, leave_by
    from mta_delay_insights.realtime.status import LiveTrain
    from mta_delay_insights.sources.gtfs_static import NY_TZ
    from datetime import datetime

    # 1) Standardized Ridge recovers a rare binary alert effect (2% prevalence) without 100x over-shrinkage
    rng = np.random.default_rng(11)
    n = 500
    lat = rng.normal(0, 6.0, size=n)
    alert = np.zeros(n); alert[:10] = 1.0
    excess = 5.0 * lat + 240.0 * alert + rng.normal(0, 15.0, size=n)
    tr = pd.DataFrame({
        "route_id": "6", "hour": 8, "dow": 1, "excess_sec": excess,
        "lateness_at_from_min": lat, "alert_active": alert,
        **{f: 0.0 for f in FEATURES if f not in ("lateness_at_from_min", "alert_active")},
    })
    leg = LegSpec("635N", "631N", ["4", "6"], "14 St", "GC")
    lm = fit_leg(tr, leg, static, Store(":memory:"), service_midnight(START).timestamp() + 8 * 3600)
    # Unstandardized ridge (lambda=25) would shrink 240s down to ~240 * 10/(10+25) = 68s; standardized recovers ~220s!
    assert lm.coef["alert_active"] > 180.0
    assert 3.5 < lm.coef["lateness_at_from_min"] < 6.5

    # 2) Multi-route leg combines waits across all routes & leave_by evaluates at departure hour (9 AM peak, not 10 AM off-peak)
    lm_multi = LegModel("635N", "631N", ["4", "6"], n=200, coef={"peak": 300.0}, intercept=0.0,
                        resid_q={"4": {"all": {"p10": -30.0, "p50": 0.0, "p90": 60.0, "n": 100}},
                                 "6": {"all": {"p10": -30.0, "p50": 0.0, "p90": 60.0, "n": 100}}},
                        sched_ride={"4": {"9": 1200.0, "10": 1200.0}, "6": {"9": 1200.0, "10": 1200.0}},
                        wait={"4": {"9": {"expected": 200.0, "p90": 400.0, "n": 50}, "10": {"expected": 300.0, "p90": 600.0, "n": 50}},
                              "6": {"9": {"expected": 200.0, "p90": 400.0, "n": 50}, "10": {"expected": 300.0, "p90": 600.0, "n": 50}}})
    spec_m = JourneySpec("m", "Multi", [leg])
    jm = JourneyModel("m", [lm_multi], n_samples=200)
    # Arrive by 10:05 AM on a Monday -> must depart ~9:30 AM (hour 9 = AM peak!), NOT hour 10
    arr_by = datetime(2026, 9, 14, 10, 5, tzinfo=NY_TZ).timestamp()
    lb = leave_by(spec_m, jm, arr_by, arr_by - 7200)
    assert lb["legs"][0]["depart_hour"] == 9
    # Combined expected wait of two 200s routes is 100s (< 200s single route)
    assert lb["legs"][0]["wait_sec"] == 100.0
    assert lb["legs"][0]["ride_sec"] > 1400.0   # includes the +300s peak excess evaluated at hour 9

    # 3) dep0 sync when learned updates leg 0 departure time
    now = service_midnight(START).timestamp() + 8 * 3600
    t = LiveTrain(trip_id="t1", route_id="6", direction="N", start_date=START.strftime("%Y%m%d"), feed="1234567S",
                  stops=[("636N", now + 30), ("635N", now + 180), ("631N", now + 780)], next_stop_id="636N", next_eta_ts=now + 30, started=True)
    class _FakeLearned:
        def predict(self, train, stop_id, feed_spread=240.0):
            if stop_id == "635N":
                return {"eta_ts": now + 260.0, "lo_ts": now + 220.0, "hi_ts": now + 320.0}
            return {"eta_ts": now + 900.0, "lo_ts": now + 820.0, "hi_ts": now + 1020.0}
    plan = plan_journey(spec_m, jm, [t], static, now, learned=_FakeLearned())
    best = plan["best"]
    assert best["depart_ts"] == best["legs"][0]["board_ts"] == now + 260.0
    assert best["wait_sec"] == best["legs"][0]["wait_sec"] == 260.0


def test_transfer_risk_exact_bimodal_mixture_and_arrive_by():
    import pytest
    from mta_delay_insights.realtime.journey import TransferRisk

    # Exact match to TransferRiskTests.swift scenario
    leg1 = (940.0, 1000.0, 1120.0)
    c1 = {"id": "t2a", "route": "A", "board_ts": 1120.0, "arrive_p10": 1960.0, "arrive_p50": 2000.0, "arrive_p90": 2060.0}
    c2 = {"id": "t2b", "route": "A", "board_ts": 1720.0, "arrive_p10": 2560.0, "arrive_p50": 2600.0, "arrive_p90": 2660.0}
    res = TransferRisk.evaluate(leg1, walk_sec=120.0, connections=[c2, c1], arrive_by_ts=2300.0)
    assert res is not None
    assert res["catch_first_prob"] == pytest.approx(0.5, abs=1e-6)
    assert res["catch_probs"][1] == pytest.approx(0.5, abs=1e-4)
    assert res["miss_all_prob"] < 1e-4
    assert 2290.0 < res["expected_arrive_ts"] < 2325.0
    assert res["p10_arrive_ts"] < 2000.0 < res["p50_arrive_ts"] < 2600.0 < res["p90_arrive_ts"]
    assert res["arrive_by_prob"] == pytest.approx(0.5, abs=1e-3)
    assert TransferRisk.arrive_by_prob(res["components"], 2800.0) > 0.999
    assert TransferRisk.arrive_by_prob(res["components"], 1800.0) < 0.001

    # Personal walk time & standing catch grace shift catch probabilities monotonically
    tight = [{"id": "t2a", "route": "C", "board_ts": 1060.0, "arrive_p10": 1850.0, "arrive_p50": 1900.0, "arrive_p90": 1960.0}]
    fast = TransferRisk.evaluate((970.0, 1000.0, 1040.0), walk_sec=30.0, connections=tight, fallback_headway_sec=600.0)
    slow = TransferRisk.evaluate((970.0, 1000.0, 1040.0), walk_sec=90.0, connections=tight, fallback_headway_sec=600.0)
    grace = TransferRisk.evaluate((970.0, 1000.0, 1040.0), walk_sec=90.0, standing_catch_sec=20.0, connections=tight, fallback_headway_sec=600.0)
    assert fast["catch_first_prob"] > slow["catch_first_prob"]
    assert grace["catch_first_prob"] > slow["catch_first_prob"]
    assert fast["expected_arrive_ts"] < slow["expected_arrive_ts"]
    assert TransferRisk.evaluate(leg1, walk_sec=60.0, connections=[]) is None
