"""Synthetic unit tests for pipeline/train_ride_model.py (never touches private trip data)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from pipeline.train_ride_model import (
    FEATURE_NAMES,
    STATES,
    detect_old_fixed_stops,
    detect_push_bracketed_stops,
    evaluate_online_lag_calibration,
    extract_causal_features,
    fit_softmax_hmm,
)


def _synthetic_ride_trace(shake_baseline: float = 0.042) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Build a synthetic 360-second subway ride with 3 clear station stops under high car vibration."""
    n = 360
    ts = np.arange(n, dtype=np.float64) + 1_700_000_000.0
    rng = np.random.default_rng(7)
    step = np.full(n, 0.001) + rng.uniform(0.0, 0.001, n)
    push = np.full(n, 0.014) + rng.uniform(0.0, 0.005, n)
    shake = np.full(n, shake_baseline) + rng.uniform(0.0, 0.008, n)
    labels = np.full(n, 3, dtype=np.int32)  # train_cruise

    # Platform still [0..25), walking [25..40)
    labels[0:25] = 0
    push[0:25] = 0.006
    shake[0:25] = 0.010
    labels[25:40] = 1
    step[25:40] = 0.08
    # Depart at 40..46
    push[40:46] = 0.085
    labels[40:46] = 2

    # 3 station stops at [105..128], [205..228], [305..328], each bracketed by braking & pull-away pushes
    for s0, s1 in [(105, 128), (205, 228), (305, 328)]:
        push[s0 - 6 : s0] = 0.080
        labels[s0 - 6 : s0] = 2
        push[s0:s1] = 0.010
        shake[s0:s1] = shake_baseline * 0.72  # still > 0.02g! Old fixed rule is blind here
        labels[s0:s1] = 4
        push[s1 : s1 + 6] = 0.090
        labels[s1 : s1 + 6] = 2

    return ts, step, push, shake, labels


def test_adaptive_push_bracketed_beats_fixed_shake_under_high_baseline():
    ts, step, push, shake, _ = _synthetic_ride_trace(shake_baseline=0.042)
    old_stops = detect_old_fixed_stops(ts[40:], step[40:], push[40:], shake[40:])
    new_stops = detect_push_bracketed_stops(ts[40:], step[40:], push[40:], shake[40:])

    # Old fixed 0.02g threshold is completely blind when standing car shake is ~0.03g
    assert len(old_stops) == 0
    # Adaptive push-bracketed detector finds all 3 station stops cleanly
    assert len(new_stops) == 3
    for (pred_s, _), expected_offset in zip(new_stops, [105, 205, 305]):
        assert abs((pred_s - ts[0]) - expected_offset) <= 5.0


def test_causal_features_and_softmax_hmm_fit_and_viterbi():
    ts, step, push, shake, y = _synthetic_ride_trace()
    X = extract_causal_features(ts, step, push, shake)
    assert X.shape == (len(ts), len(FEATURE_NAMES))
    assert np.isfinite(X).all()

    # Strictly causal check: perturbing future seconds [250:] cannot alter features at [:200]
    push_mod = push.copy()
    push_mod[250:] = 0.5
    X_mod = extract_causal_features(ts, step, push_mod, shake)
    np.testing.assert_allclose(X[:200], X_mod[:200], atol=1e-12)

    hmm = fit_softmax_hmm([(X, y)], l2=0.01)
    probs = hmm.predict_proba(X)
    assert probs.shape == (len(ts), len(STATES))
    np.testing.assert_allclose(probs.sum(axis=1), 1.0, atol=1e-6)
    pred = hmm.viterbi(X)
    assert float(np.mean(pred == y)) >= 0.85


def test_online_lag_calibration_shrinks_toward_shifted_trip_lag():
    # Two synthetic trips on route F: trip A has true lag 50s, trip B has true lag 85s
    rows = []
    for tid, true_lag in [("t_a", 50.0), ("t_b", 85.0), ("t_c", 65.0)]:
        for k in range(5):
            rows.append({
                "trip_id": tid,
                "leg": 0,
                "route": "F",
                "kind": "station",
                "sure": True,
                "felt_arrive_ts": 1000.0 + k * 120.0,
                "lag_sec": true_lag + (1.0 if k % 2 == 0 else -1.0),
                "dwell_sec": 22.0,
            })
    ev = evaluate_online_lag_calibration(pd.DataFrame(rows))
    assert ev["n_subsequent_stops"] == 12
    assert ev["mae_online_per_trip_calibrator_sec"] < ev["mae_loto_empirical_route_sec"]
