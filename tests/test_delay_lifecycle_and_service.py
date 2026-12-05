"""Tests for delay_lifecycle, phases, delay_service, and pipeline/delay_model fixes."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from mta_delay_insights.analysis import delay_lifecycle as dl
from mta_delay_insights.analysis import phases as ph
from mta_delay_insights.lake import Lake
from mta_delay_insights.realtime import delay_service as ds
from mta_delay_insights.sources.gtfs_static import NY_TZ, service_midnight
from pipeline import delay_model as dm
from tests.conftest import START


def test_km_survival_boundary_and_left_truncation():
    # Entry time == event time (e <= t, NOT e < t): must keep events <= at_risk and valid probabilities
    d = np.array([0.0, 10.0, 20.0, 30.0])
    c = np.array([False, False, False, False])
    e = np.array([0.0, 0.0, 0.0, 0.0])
    s = dl.km_survival(d, c, grid=np.array([0.0, 10.0, 20.0, 30.0]), entry_min=e)
    assert s[0] == pytest.approx(0.75)
    assert s[1] == pytest.approx(0.50)
    assert s[2] == pytest.approx(0.25)
    assert s[3] == pytest.approx(0.0)

    # Single early left-truncated outlier must NOT collapse survival to 0 before the rest of the cohort enters
    d_rel = np.concatenate([[-110.0], np.full(50, 10.0)])
    c_rel = np.zeros(51, dtype=bool)
    e_rel = np.concatenate([[-120.0], np.full(50, -30.0)])
    s_rel = dl.km_survival(d_rel, c_rel, grid=np.array([-100.0, -20.0, 0.0, 20.0]), entry_min=e_rel)
    assert s_rel[1] > 0.5 and s_rel[2] > 0.5 and s_rel[3] == pytest.approx(0.0)


def test_extract_direction_does_not_force_manhattan_bound_to_north():
    # Queens / Bronx-only routes heading to Manhattan are southbound, NOT northbound
    assert dl.extract_direction("Manhattan-bound [6] trains are delayed", ["6"]) == "S"
    assert dl.extract_direction("Manhattan-bound [E] trains are delayed", ["E"]) == "S"
    assert dl.extract_direction("Manhattan-bound [7] trains are delayed", ["7"]) == "S"
    # Multi-borough routes (Brooklyn + Queens/Bronx) or unknown routes must NOT be forced to "N"
    assert dl.extract_direction("Manhattan-bound [F] trains are delayed", ["F"]) == "unknown"
    assert dl.extract_direction("Manhattan-bound trains are delayed") == "unknown"
    # Explicit directions still work
    assert dl.extract_direction("Uptown [6] trains are delayed", ["6"]) == "N"
    assert dl.extract_direction("Brooklyn-bound [F] trains are delayed", ["F"]) == "S"
    assert dl.extract_direction("Delays in both directions", ["6"]) == "both"


def test_stale_tables_and_phases_eliminate_censoring_bias():
    # 10 alerts recovered: 5 ended uncensored at lag 10 min, 5 were right-censored at lag 5 min
    rec = pd.DataFrame({
        "event_id": [f"e{i}" for i in range(10)],
        "cause": ["signal"] * 10,
        "routes": [["6"]] * 10,
        "station": ["28 St"] * 10,
        "local": [True] * 10,
        "baseline_sec": [0.0] * 10,
        "delay_seen": [True] * 10,
        "recovered_ts": [1000.0] * 10,
        "recovered_after_min": [20.0] * 10,
        "lag_min": [10.0] * 5 + [5.0] * 5,
        "censored": [False] * 5 + [True] * 5,
        "measured": [True] * 10,
    })
    st = dl.stale_tables(rec)
    # Old biased code returned 0.50 (treating 5 censored-at-5-min rows as NOT removed); KM gives 1.0 and median 10 min
    assert st["all"]["share_removed_within_15"] == pytest.approx(1.0)
    assert st["all"]["median_lag_min"] == pytest.approx(10.0)


def test_stop_gap_bins_uses_static_headway_when_trains_dropped(static):
    # On weekday morning (08:00), synthetic route 6 at 631N runs every 240s (4 min).
    # Drop 3 consecutive trips from matched arrivals: observed sched_arrival_ts diff explodes,
    # but with static=static the true 240s headway is preserved and the full ~720s extra wait is detected!
    sd = START
    while sd.weekday() >= 5:
        sd += timedelta(days=1)
    ev = static.scheduled_stop_events("631N", sd, ["6"])
    t0 = service_midnight(sd).timestamp() + 8 * 3600
    ev = ev[(ev["arrival_ts"] >= t0) & (ev["arrival_ts"] <= t0 + 3600)].reset_index(drop=True)
    # Keep every 3rd trip (2 out of 3 dropped -> 720s actual gap on a 240s timetable -> 480s extra wait!)
    kept = ev.iloc[::3].copy()
    matched = pd.DataFrame({
        "route_id": "6", "stop_id": "631N", "trip_key": kept["trip_id"],
        "arrival_ts": kept["arrival_ts"].to_numpy(float),
        "sched_arrival_ts": kept["arrival_ts"].to_numpy(float),
    })
    without_static = ph.stop_gap_bins(matched, bin_min=5, static=None)
    with_static = ph.stop_gap_bins(matched, bin_min=5, static=static)
    # Without static, observed sched spacing is 720s so extra wait reads ~0s!
    assert without_static["lateness_sec"].max() < 60.0
    # With static GTFS, true 240s scheduled headway exposes the full 480s extra wait!
    assert with_static["lateness_sec"].max() == pytest.approx(480.0, abs=30.0)


def test_delay_service_worst_route_severity_and_ny_tz(monkeypatch):
    model = {"grid_min": 10, "lifetime": {"all": {"n": 50, "survival": [1.0, 0.8, 0.6, 0.4, 0.2]}}}
    # 2026-09-14 08:30:00 EDT (-04:00) == 12:30:00 UTC
    created = datetime(2026, 9, 14, 8, 30, tzinfo=NY_TZ).timestamp()
    now = created + 15 * 60
    alert = {"alert_id": "a1", "alert_type": "Delays", "header": "Southbound [A][C][E] delays at W 4 St",
             "routes": ["A", "C", "E"], "created_at": created, "active_start": created, "active_end": None}
    # A is severely delayed (480s), C and E are normal (20s): worst-route severity must NOT dilute to median 20s!
    feed = {
        "A": {"lateness_sec": 480.0, "n_trains": 6, "n_held": 0},
        "C": {"lateness_sec": 20.0, "n_trains": 5, "n_held": 0},
        "E": {"lateness_sec": 20.0, "n_trains": 5, "n_held": 0},
    }
    # Force process timezone to UTC to verify NY_TZ formatting does not drift by 4-5 hours on CI
    monkeypatch.setenv("TZ", "UTC")
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        res = ds.assess_alert(alert, model, now, feed=feed)
    finally:
        monkeypatch.delenv("TZ", raising=False)
        if hasattr(time, "tzset"):
            time.tzset()
    assert res["phase"] == "in effect" and res["status"] == "active"
    assert res["feed"]["lateness_sec"] == 480
    assert "posted 8:30" in res["text"]


def test_pipeline_delay_model_lake_and_chronological_holdout(tmp_path):
    # Build synthetic chronological alert events: short signal alerts (~20 min) vs long track alerts (~90 min)
    rng = np.random.default_rng(42)
    t0 = datetime(2026, 9, 1, 8, 0, tzinfo=NY_TZ).timestamp()
    rows = []
    for i in range(80):
        start = t0 + i * 7200.0
        cause = "signal" if i % 2 == 0 else "track"
        dur = float(rng.uniform(10.0, 28.0) if cause == "signal" else rng.uniform(65.0, 120.0))
        cens = bool(i % 10 == 9)
        if cens:
            dur = min(dur, 40.0)
        rows.append({
            "alert_id": f"al_{i}", "alert_type": "Delays", "planned": False, "cause_category": cause,
            "created_at": start, "updated_at": start + dur * 60.0, "active_start": start, "active_end": None,
            "routes": ["6"], "stops": [], "header": f"[6] delays due to {'signal problems' if cause == 'signal' else 'track work'}",
            "description": "", "last_seen_ts": start + dur * 60.0,
        })
    # Write into a temporary Lake (alerts/mac.parquet + snapshots)
    lake = Lake(tmp_path / "lake")
    al_df = pd.DataFrame(rows)
    al_df_store = al_df.copy()
    al_df_store["routes"] = al_df_store["routes"].map(json.dumps)
    al_df_store["stops"] = al_df_store["stops"].map(json.dumps)
    (lake.root / "alerts").mkdir(parents=True, exist_ok=True)
    al_df_store.to_parquet(lake.root / "alerts" / "mac.parquet", index=False)
    snap_ts = np.arange(t0 - 300, t0 + 81 * 7200.0, 180.0)
    lake.write_days("snapshots", "mac", pd.DataFrame({
        "feed": "1234567S", "fetched_at": snap_ts, "feed_ts": snap_ts,
        "n_trip_updates": 10, "n_vehicles": 10, "n_arrivals_emitted": 5,
    }))

    loaded_al, windows, loaded_lake = dm.load_lake(lake.root)
    assert len(loaded_al) == 80 and len(windows) >= 1 and loaded_lake.root == lake.root
    ev = dl.live_events(loaded_al, windows=windows)
    assert len(ev) == 80
    ho = dm.evaluate_holdout(ev)
    assert ho["status"] == "ok" and ho["n_train"] >= 40 and ho["n_test"] >= 20
    assert ho["c_index"] is not None and ho["c_index"] > 0.7
    h30 = ho["by_horizon"]["30"]
    assert h30["n"] >= 15 and 0.0 <= h30["brier"] < h30["base_brier"] and 0.0 <= h30["ece"] <= 0.5
    tables = dl.lifecycle_tables(ev)
    model = dl.build_model(tables, {"n_measured": 0}, t0 + 82 * 7200.0, {"store": str(lake.root)})
    model["holdout"] = ho
    md = dm.report(model, ev, pd.DataFrame(), {"store": str(lake.root), "windows": len(windows), "polling_hours": 100.0,
                                               "first_day": "2026-09-01", "last_day": "2026-09-08", "prewarn_days": 0})
    assert "Chronological holdout calibration" in md and "Harrell's C-index" in md
