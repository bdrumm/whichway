import tempfile
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from mta_delay_insights import synthetic
from mta_delay_insights.models import ArrivalModel, Profiles, build_training_rows, train_arrival_model
from mta_delay_insights.models.features import FEATURES, K_SET, ROUTES, STATE_ONLY_FEATURES, live_features
from tests.conftest import START


def _rows(static, days=10, k_set=(1, 2, 3, 5)):
    sc = synthetic.Scenario("t", START, START + timedelta(days=3), START + timedelta(days=days),
                            issues=list(synthetic.SCENARIOS["mixed"]), directions=("N",))
    sim = synthetic.simulate(static, sc)
    return build_training_rows(sim.arrivals, static, sim.alerts, sim.weather_daily, None, None, k_set=k_set), sim


def test_training_rows_are_causal_and_complete(static):
    assert K_SET == tuple(range(1, 21)), "dense k grid 1..20 eliminates unseen-k sawtooth"
    assert "SS" in ROUTES, "Staten Island / shuttle route SS must be encoded"
    assert "feed_excess" not in STATE_ONLY_FEATURES

    rows, _ = _rows(static, 6, k_set=(1, 2, 3, 5))
    assert len(rows) > 5000 and set(FEATURES) <= set(rows.columns)
    assert set(rows["k"]) == {1, 2, 3, 5}
    assert (rows["t_d"] > rows["t"]).all() and (rows["sched_run_sec"] > 0).all()
    # New high-signal features are populated and finite
    assert np.allclose(rows["sched_sec_per_stop"], rows["sched_run_sec"] / rows["k"])
    assert np.allclose(rows["log_sched_run"], np.log1p(rows["sched_run_sec"]))
    assert rows["headway_ratio"].notna().mean() > 0.7
    assert rows["gap_behind_sec"].notna().mean() > 0.5
    assert rows["leader2_lateness"].notna().mean() > 0.7
    assert rows["gap_ahead_2"].notna().mean() > 0.7
    assert rows["downstream_recent_excess"].notna().mean() > 0.9
    # leader_same_route is NaN whenever gap_ahead_sec is NaN (matches learned.py)
    no_lead = rows["gap_ahead_sec"].isna()
    assert rows.loc[no_lead, "leader_same_route"].isna().all()
    # momentum & segment state
    assert rows["mom1"].isna().mean() < 0.5 and rows["seg_recent_excess"].notna().mean() > 0.9
    assert rows["alert_active"].max() == 1.0
    assert rows["route_code"].isin([5, 3]).all()   # '6' and '4'


def test_dest_recent_lateness_enforces_900s_tolerance_and_route_keyed_seg(static):
    """dest_recent_lateness must return NaN when no arrival occurred at d within [t - 900, t),
    and seg_recent_excess must isolate routes sharing (u, d) (express vs local)."""
    sc = synthetic.Scenario("t", START, START + timedelta(days=1), START + timedelta(days=2),
                            issues=[], directions=("N",))
    sim = synthetic.simulate(static, sc)
    arr = sim.arrivals.copy()
    # Inject a 3-hour gap in the middle of the day; any row whose destination d truly had NO arrival
    # within [t - 900, t) must have NaN dest_recent_lateness (never a 3h stale pre-gap value!).
    t_mid = float(arr["arrival_ts"].median())
    arr = arr[(arr["arrival_ts"] < t_mid) | (arr["arrival_ts"] > t_mid + 3 * 3600)].copy()
    rows = build_training_rows(arr, static, k_set=(1,))
    after = rows[(rows["t"] > t_mid + 3 * 3600) & (rows["t"] < t_mid + 3 * 3600 + 600)].sort_values("t")
    assert len(after) > 0
    # Verify exact [t - 900, t) window semantics against the underlying arrivals table
    n_checked_empty = 0
    for r in after.head(40).itertuples(index=False):
        prior_d = arr[(arr["stop_id"] == r.d) & (arr["arrival_ts"] >= r.t - 900.0) & (arr["arrival_ts"] < r.t)]
        if prior_d.empty:
            assert np.isnan(r.dest_recent_lateness), "stale pre-gap arrival leaked past 900s tolerance"
            n_checked_empty += 1
        else:
            assert np.isfinite(r.dest_recent_lateness)
    assert n_checked_empty >= 5, "expected at least 5 post-gap rows with no arrival at d in [t-900, t)"

    # Express ('4') and local ('6') sharing (u, d) must not pool seg_recent_excess
    p_rows = rows[(rows["route_id"] == "4") & (rows["k"] == 1)]
    assert len(p_rows) > 0
    # Verify route-keyed Profiles isolate express vs local on the same (u, d)
    df_prof = pd.DataFrame({
        "trip_key": [f"t{i}" for i in range(400)],
        "route_id": ["4"] * 200 + ["6"] * 200,
        "direction": "N", "u": "635N", "d": "631N", "k": [1] * 200 + [3] * 200,
        "daytype": 0, "hour": 8.0, "lateness_u": 0.0,
        "delta_sec": [10.0] * 200 + [120.0] * 200,
    })
    pf = Profiles().fit(df_prof)
    probe = pd.DataFrame([
        {"route_id": "4", "direction": "N", "u": "635N", "d": "631N", "k": 1, "daytype": 0, "hour": 8.0, "lateness_u": 0.0},
        {"route_id": "6", "direction": "N", "u": "635N", "d": "631N", "k": 3, "daytype": 0, "hour": 8.0, "lateness_u": 0.0},
    ])
    res = pf.apply(probe)
    assert res["prof_seg_excess"].iloc[0] < 25.0 and res["prof_seg_excess"].iloc[1] > 100.0


def test_profiles_sum_k1_extrapolates_to_unseen_horizons():
    """Elementary k=1 profiles sum cleanly along u -> ... -> d into sum_k1_prof for unseen k."""
    edges = [("S0", "S1", 20.0), ("S1", "S2", 30.0), ("S2", "S3", 40.0), ("S3", "S4", 50.0)]
    recs = []
    for i in range(80):
        for u, v, val in edges:
            recs.append({"trip_key": f"t{i}", "route_id": "6", "direction": "N", "u": u, "d": v,
                         "k": 1, "daytype": 0, "hour": 8.0, "lateness_u": 0.0, "delta_sec": val})
    pf = Profiles().fit(pd.DataFrame(recs))
    # Query k=4 (S0 -> S4) which was NEVER seen as a direct (u, d) pair!
    probe = pd.DataFrame([{"route_id": "6", "direction": "N", "u": "S0", "d": "S4", "k": 4, "daytype": 0, "hour": 8.0}])
    out = pf.apply(probe)
    assert np.isfinite(out["sum_k1_prof"].iloc[0])
    assert abs(out["sum_k1_prof"].iloc[0] - 140.0) < 15.0
    assert abs(out["prof_seg_excess"].iloc[0] - out["sum_k1_prof"].iloc[0]) < 1e-9


def test_reconstructed_track_changed_recovers_archive_reroutes(static):
    sc = synthetic.Scenario("t", START, START + timedelta(days=1), START + timedelta(days=3),
                            issues=[], directions=("N",))
    sim = synthetic.simulate(static, sc)
    arr = sim.arrivals.copy()
    arr["sched_track"] = None  # Archive days have 100% NULL sched_track
    arr["actual_track"] = "M1"
    # Reroute 5% of arrivals at one stop onto track M2
    reroute = (arr["stop_id"] == arr["stop_id"].iloc[0]) & (np.arange(len(arr)) % 20 == 0)
    arr.loc[reroute, "actual_track"] = "M2"
    rows = build_training_rows(arr, static, k_set=(1,))
    assert rows["reconstructed_track_changed"].notna().mean() > 0.9
    assert 0.0 < rows["reconstructed_track_changed"].mean() < 0.2


def test_model_trains_beats_schedule_and_calibrates(static):
    rows, _ = _rows(static, 12, k_set=(1, 2, 3, 5))
    model = train_arrival_model(rows, max_iter=120, gap_sec=4 * 3600)
    card = model.card
    assert card["status"] == "ok" and model.ready and card["n_test"] > 1000 and card["n_val"] > 500
    assert "feed_excess" not in model.features, "state model excludes feed_excess by default"
    # Verify strict chronological separation: train < val < test
    assert card["train_span"][1] < card["val_span"][0]
    assert card["val_span"][1] < card["test_span"][0]
    ev = card["evaluation"]
    # Strictly beats schedule (no tautological * 1.02 slack!)
    assert ev["mae_model"] < ev["mae_schedule"]
    assert 0.65 <= ev["coverage_p10_p90"] <= 0.92
    assert ev["crossing_rate"] == 0.0
    assert ev["by_k"] and all(b["n"] > 0 for b in ev["by_k"])
    assert card["importance"][0]["mae_increase"] >= 0
    pred = model.predict(rows.head(20))
    assert (pred["p10"] <= pred["p50"]).all() and (pred["p50"] <= pred["p90"]).all()
    with tempfile.TemporaryDirectory() as d:
        model.save(Path(d) / "m.joblib")
        m2 = ArrivalModel.load(Path(d) / "m.joblib")
        assert np.allclose(m2.predict(rows.head(5))["p50"], pred["p50"].head(5))
        assert (Path(d) / "m.card.json").exists()
    # a serving row built by live_features predicts without error
    lf = live_features("6", "N", 3, 270.0, 120.0, 20.0, 40.0, 240.0, 30.0, 1.0, 300.0, 15.0, 40.0, None, 0.0, rows["t"].iloc[-1])
    p = model.predict(pd.DataFrame([lf]))
    assert np.isfinite(p["p50"].iloc[0]) and p["p10"].iloc[0] <= p["p50"].iloc[0] <= p["p90"].iloc[0]


def test_insufficient_data_yields_unready_model(static):
    rows, _ = _rows(static, 4, k_set=(1, 3))
    model = train_arrival_model(rows.head(100))
    assert not model.ready and model.card["status"] == "insufficient_data"
    assert model.predict(rows.head(3)).empty, "unready model must return empty predictions (no tautology)"
