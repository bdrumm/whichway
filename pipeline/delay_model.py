"""Fit the delay-alert lifecycle model and write it out, with the report of the modelling exercise.

    python -m pipeline.delay_model --store data/mta.sqlite --out data/delay_model.json --report docs/delay_model_report.md

The alerts and the polling windows come from a collector store (the Mac's, which polls for hours at a stretch and
keeps each alert's real last-seen time); the arrivals in the same store give when the line recovered. The daily
archive on the data branch can be added with --data-dir once its last-seen times are per alert (Oct 10 2026 on).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from mta_delay_insights.analysis import delay_lifecycle as dl
from mta_delay_insights.analysis import phases as ph
from mta_delay_insights.analysis import prewarn as pw
from mta_delay_insights.analysis import survival_hazard as sh
from mta_delay_insights.analysis.schedule_match import match_arrivals
from mta_delay_insights.lake import Lake
from mta_delay_insights.realtime import delay_service as ds
from mta_delay_insights.sources.alerts import classify_cause
from mta_delay_insights.sources.gtfs_static import NY_TZ
from pipeline import lib


def _merge_windows(windows: list[tuple[float, float]], gap_sec: float = 300.0) -> list[tuple[float, float]]:
    if not windows:
        return []
    ws = sorted((float(a), float(b)) for a, b in windows if b >= a)
    out = [ws[0]]
    for a, b in ws[1:]:
        pa, pb = out[-1]
        if a <= pb + gap_sec:
            out[-1] = (pa, max(pb, b))
        else:
            out.append((a, b))
    return out


def load_lake(lake_dir: Path) -> tuple[pd.DataFrame, list[tuple[float, float]], Lake]:
    lake = Lake(lake_dir)
    al = lake.alerts()
    if not al.empty:
        al["planned"] = al["planned"].fillna(False).astype(bool)
        al["cause_category"] = al["header"].fillna("").map(classify_cause)
    windows: list[tuple[float, float]] = []
    snap = lake.read_range("snapshots")
    if snap is not None and not snap.empty and "fetched_at" in snap.columns:
        windows.extend(dl.polling_windows(snap["fetched_at"].dropna().to_numpy(dtype=float)))
    runs_path = lake.root / "branch" / "runs.json"
    if runs_path.exists():
        try:
            windows.extend(dl.collect_windows(json.loads(runs_path.read_text())))
        except Exception:
            pass
    return al, _merge_windows(windows), lake


def lake_arrivals_since(lake: Lake, days: float) -> pd.DataFrame:
    arr_days = lake.days("arrivals")
    if not arr_days:
        return pd.DataFrame()
    cutoff = arr_days[-1] - timedelta(days=int(np.ceil(days)))
    frames = []
    for d in arr_days:
        if d < cutoff:
            continue
        f = lake.arrivals(d)
        if f is not None and not f.empty:
            cols = [c for c in ("trip_key", "trip_id", "route_id", "start_date", "direction", "stop_id", "arrival_ts") if c in f.columns]
            frames.append(f[cols])
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def lake_arrivals_around(lake: Lake, events: pd.DataFrame, before_sec: float = 3600, after_sec: float = 4 * 3600) -> pd.DataFrame:
    if events.empty:
        return pd.DataFrame()
    spans: list[tuple[float, float, tuple[str, ...]]] = [(r.start_ts - before_sec, min(r.end_ts, r.start_ts + after_sec), tuple(r.routes)) for r in events.itertuples()]
    lo, hi = min(s[0] for s in spans), max(s[1] for s in spans)
    d_lo = datetime.fromtimestamp(lo, NY_TZ).date() - timedelta(days=1)
    d_hi = datetime.fromtimestamp(hi, NY_TZ).date() + timedelta(days=1)
    frames = []
    for d in lake.days("arrivals"):
        if d < d_lo or d > d_hi:
            continue
        f = lake.arrivals(d)
        if f is None or f.empty:
            continue
        cols = [c for c in ("trip_key", "trip_id", "route_id", "start_date", "direction", "stop_id", "arrival_ts") if c in f.columns]
        f = f[cols]
        ts = f["arrival_ts"].to_numpy(dtype=float)
        routes = f["route_id"].astype(str).to_numpy()
        keep = np.zeros(len(f), dtype=bool)
        for s, e, rs in spans:
            m = (ts >= s) & (ts <= e)
            if rs:
                m &= np.isin(routes, list(rs))
            keep |= m
        if keep.any():
            frames.append(f[keep])
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def fit_alert_hazard_model(
    events: pd.DataFrame,
    *,
    weather_hourly: pd.DataFrame | None = None,
    bin_sec: float = 300.0,
    n_bins: int = 72,
    l2_reg: float = 2.0,
    min_events: int = 20,
) -> dict | None:
    """Fit a compact JSON-serializable discrete-time logistic survival hazard on alert clearance."""
    surv_df = sh.prepare_lifecycle_alert_events(events, weather_hourly=weather_hourly, max_horizon_sec=bin_sec * n_bins)
    if len(surv_df) < min_events or int(surv_df["event"].sum()) < 5:
        return None
    usable_covs = [
        c for c in sh.ALERT_LOGISTIC_COVARIATES
        if c in surv_df.columns and surv_df[c].nunique(dropna=True) >= 2
    ]
    mdl = sh.DiscreteSurvivalHazardModel(
        bin_sec=bin_sec, n_bins=n_bins, backend="logistic", covariates=usable_covs, l2_reg=l2_reg,
    ).fit(surv_df)
    return mdl.to_dict() if mdl.ready else None


def _score_holdout_alerts(
    test_ev: pd.DataFrame,
    train_model: dict,
    dur: np.ndarray,
    cens: np.ndarray,
    g_at,
    horizons: tuple[int, ...],
    n_bins: int,
) -> dict:
    preds: dict[int, list[float]] = {h: [] for h in horizons}
    exp_rem: list[float] = []
    starts = test_ev["start_ts"].to_numpy(dtype=float)
    ends = test_ev["end_ts"].to_numpy(dtype=float)
    for idx_i, r in enumerate(test_ev.itertuples(index=False)):
        t_i = float(r.start_ts)
        conc = float(np.sum((starts < t_i) & (ends > t_i)))
        stated_end = (t_i + float(r.stated_end_min) * 60.0) if pd.notna(r.stated_end_min) else None
        a = {"alert_id": r.alert_id, "routes": list(r.routes or []), "header": r.header or "",
             "cause_category": r.cause, "created_at": t_i, "active_start": t_i,
             "active_end": stated_end, "alert_type": "Delays"}
        res = ds.assess_alert(a, train_model, t_i, feed=None, history=None, concurrent_alerts=conc)
        for h in horizons:
            preds[h].append(float(res.get(f"p_clear_{h}", 0.0)))
        exp_rem.append(float(res.get("expected_remaining_min", 0.0)))

    by_horizon: dict[str, dict] = {}
    for h in horizons:
        p = np.asarray(preds[h], dtype=float)
        y = np.zeros(len(dur), dtype=float)
        w = np.zeros(len(dur), dtype=float)
        gh = g_at(float(h))
        for i in range(len(dur)):
            if dur[i] <= h and not cens[i]:
                y[i] = 1.0
                w[i] = 1.0 / g_at(dur[i])
            elif dur[i] > h:
                y[i] = 0.0
                w[i] = 1.0 / gh
        w_sum = float(w.sum())
        n_eff = int((w > 0).sum())
        if w_sum <= 0 or n_eff == 0:
            by_horizon[str(h)] = {"n": 0, "brier": None, "base_brier": None, "ece": None, "obs_rate": None, "mean_pred": None}
            continue
        brier = float(np.sum(w * (p - y) ** 2) / w_sum)
        obs_rate = float(np.sum(w * y) / w_sum)
        mean_pred = float(np.sum(w * p) / w_sum)
        base_brier = float(np.sum(w * (obs_rate - y) ** 2) / w_sum)
        edges = np.linspace(0.0, 1.0, n_bins + 1)
        ece = 0.0
        for b in range(n_bins):
            lo, hi = edges[b], edges[b + 1]
            in_b = (w > 0) & ((p >= lo) & (p <= hi if b == n_bins - 1 else p < hi))
            wb = float(w[in_b].sum())
            if wb > 0:
                ece += (wb / w_sum) * abs(float(np.sum(w[in_b] * p[in_b]) / wb) - float(np.sum(w[in_b] * y[in_b]) / wb))
        by_horizon[str(h)] = {
            "n": n_eff, "brier": round(brier, 4), "base_brier": round(base_brier, 4),
            "brier_skill": round(1.0 - brier / base_brier, 4) if base_brier > 1e-9 else None,
            "ece": round(ece, 4), "obs_rate": round(obs_rate, 4), "mean_pred": round(mean_pred, 4),
        }

    exp_arr = np.asarray(exp_rem, dtype=float)
    concordant = ties = comparable = 0.0
    n_t = len(dur)
    for i in range(n_t):
        if cens[i]:
            continue
        ti, pi = dur[i], exp_arr[i]
        for j in range(n_t):
            if i == j:
                continue
            if dur[j] > ti or (dur[j] == ti and cens[j]):
                comparable += 1.0
                if exp_arr[j] > pi:
                    concordant += 1.0
                elif exp_arr[j] == pi:
                    ties += 1.0
    c_index = round((concordant + 0.5 * ties) / comparable, 4) if comparable > 0 else None
    return {"c_index": c_index, "n_comparable_pairs": int(comparable), "by_horizon": by_horizon}


def evaluate_holdout(events: pd.DataFrame, train_frac: float = 0.7, horizons: tuple[int, ...] = (15, 30, 60),
                     n_bins: int = 10) -> dict:
    """Chronological holdout calibration report for BOTH Kaplan-Meier and covariate-conditioned
    discrete-time logistic survival hazard models: IPCW Brier score, ECE per horizon, and Harrell's C-index.

    Training alerts active across the split boundary are right-censored at ``cutoff_ts`` so zero future
    information leaks into the training curves or hazard weights.
    """
    ev = events[events["duration_min"] > 0].sort_values("start_ts").reset_index(drop=True)
    if len(ev) < 20:
        return {"status": "insufficient_data", "n_events": int(len(ev))}
    split = int(len(ev) * train_frac)
    split = max(10, min(len(ev) - 10, split))
    cutoff_ts = float(ev.iloc[split]["start_ts"])
    train_ev = ev[ev["start_ts"] < cutoff_ts].copy()
    test_ev = ev[ev["start_ts"] >= cutoff_ts].copy()
    if len(train_ev) < 10 or len(test_ev) < 10:
        return {"status": "insufficient_data", "n_train": int(len(train_ev)), "n_test": int(len(test_ev))}
    # Right-censor training alerts still active at cutoff_ts (no lookahead into the test window)
    cross = train_ev["end_ts"] > cutoff_ts
    train_ev.loc[cross, "end_ts"] = cutoff_ts
    train_ev.loc[cross, "duration_min"] = (cutoff_ts - train_ev.loc[cross, "start_ts"]) / 60.0
    train_ev.loc[cross, "censored"] = True
    train_ev = train_ev[train_ev["duration_min"] > 0]
    tables = dl.lifecycle_tables(train_ev)
    train_model_km = dl.build_model(tables, {}, cutoff_ts, {})

    dur = test_ev["duration_min"].to_numpy(dtype=float)
    cens = test_ev["censored"].fillna(False).astype(bool).to_numpy(dtype=bool)
    g_grid = np.arange(0.0, max(361.0, float(np.ceil(np.max(dur))) + 1.0), 1.0)
    g_surv = dl.km_survival(dur, ~cens, grid=g_grid)

    def g_at(t: float) -> float:
        i = int(np.clip(np.floor(t), 0, len(g_surv) - 1))
        return max(0.05, float(g_surv[i]))

    km_eval = _score_holdout_alerts(test_ev, train_model_km, dur, cens, g_at, horizons, n_bins)

    hz_payload = fit_alert_hazard_model(train_ev)
    hz_eval = None
    if hz_payload is not None:
        train_model_hz = dict(train_model_km)
        train_model_hz["hazard_model"] = hz_payload
        hz_eval = _score_holdout_alerts(test_ev, train_model_hz, dur, cens, g_at, horizons, n_bins)

    return {
        "status": "ok", "n_train": int(len(train_ev)), "n_test": int(len(test_ev)),
        "n_test_ended": int((~cens).sum()), "cutoff_ts": cutoff_ts,
        "cutoff_day": datetime.fromtimestamp(cutoff_ts, NY_TZ).strftime("%Y-%m-%d"),
        "c_index": km_eval["c_index"], "n_comparable_pairs": km_eval["n_comparable_pairs"],
        "by_horizon": km_eval["by_horizon"],
        "km": km_eval,
        "hazard_model": hz_eval,
    }


def load_store(path: Path) -> tuple[pd.DataFrame, list[tuple[float, float]], sqlite3.Connection]:
    con = sqlite3.connect(str(path))
    snap = pd.read_sql("select fetched_at from snapshots", con)
    windows = dl.polling_windows(snap["fetched_at"].values)
    al = pd.read_sql("select * from alerts", con)
    for c in ("routes", "stops"):
        al[c] = al[c].map(lambda v: json.loads(v) if isinstance(v, str) and v.startswith("[") else [])
    al["planned"] = al["planned"].astype(bool)
    al["cause_category"] = al["header"].map(classify_cause)        # the classifier may have learnt since the row was stored
    return al, windows, con


def arrivals_since(con: sqlite3.Connection, days: float) -> pd.DataFrame:
    """All of the store's arrivals in the last `days` days (for the slowdown episodes, which need every line)."""
    lo = time.time() - days * 86400
    return pd.read_sql("select trip_key, trip_id, route_id, start_date, direction, stop_id, arrival_ts from arrivals where arrival_ts >= ?", con, params=(lo,))


def match_in_chunks(arr: pd.DataFrame, static, chunk: int = 50000) -> pd.DataFrame:
    parts = []
    for i in range(0, len(arr), chunk):
        parts.append(match_arrivals(arr.iloc[i:i + chunk], static))
        print(f"  matched {min(i + chunk, len(arr))}/{len(arr)}", flush=True)
    return pd.concat(parts) if parts else arr


def arrivals_around(con: sqlite3.Connection, events: pd.DataFrame, before_sec: float = 3600, after_sec: float = 4 * 3600) -> pd.DataFrame:
    """The store's arrivals inside the windows the events span, on their routes only."""
    if events.empty:
        return pd.DataFrame()
    spans: list[tuple[float, float, tuple[str, ...]]] = [(r.start_ts - before_sec, min(r.end_ts, r.start_ts + after_sec), tuple(r.routes)) for r in events.itertuples()]
    lo, hi = min(s[0] for s in spans), max(s[1] for s in spans)
    a = pd.read_sql("select trip_key, trip_id, route_id, start_date, direction, stop_id, arrival_ts from arrivals where arrival_ts between ? and ?", con, params=(lo, hi))
    if a.empty:
        return a
    ts = a["arrival_ts"].values
    keep = np.zeros(len(a), dtype=bool)
    routes = a["route_id"].astype(str).values
    for s, e, rs in spans:
        m = (ts >= s) & (ts <= e)
        if rs:
            m &= np.isin(routes, list(rs))
        keep |= m
    return a[keep].reset_index(drop=True)


def report(model: dict, events: pd.DataFrame, rec: pd.DataFrame, sources: dict) -> str:
    L = model["lifetime"]
    g = model["grid_min"]
    def s_at(curve, t):
        i = int(t // g)
        return curve[i] if 0 <= i < len(curve) else None
    lines = []
    lines.append("# Delay alerts: how long they live, how long the delay lives, and the gap\n")
    lines.append(f"Generated {datetime.fromtimestamp(model['generated_at'], NY_TZ).strftime('%Y-%m-%d %H:%M')} from {sources['store']}: "
                 f"{model['n_events']} unplanned delay alerts (Staten Island Railway excluded) between "
                 f"{sources['first_day']} and {sources['last_day']}, over {sources['polling_hours']:.0f} hours of polling in {sources['windows']} spans; "
                 f"{model['n_ended']} ends were observed, the rest are censored where polling stopped (Kaplan–Meier throughout).\n")
    lines.append("## 1. Lifetime of an alert\n")
    a = L["all"]
    p50_txt = f"{a['p50']:.0f} min" if a.get("p50") is not None else ">360 min"
    p25_txt = f"{a['p25']:.0f} min" if a.get("p25") is not None else ">360 min"
    lines.append(f"Still posted after 30 min: {s_at(a['survival'], 30):.0%} · 60 min: {s_at(a['survival'], 60):.0%} · 2 h: {s_at(a['survival'], 120):.0%} · 4 h: {s_at(a['survival'], 240):.0%}. "
                 f"Median {p50_txt}, lower quartile {p25_txt}; about a quarter of alerts are still up six hours later, the standing ones.\n")
    lines.append("| cause | n | median min | p75 min | still up at 2 h |\n|---|---|---|---|---|")
    for c, v in sorted(L["by_cause"].items(), key=lambda kv: -kv[1]["n"]):
        lines.append(f"| {c} | {v['n']} | {v['p50'] or '>360'} | {v['p75'] or '>360'} | {s_at(v['survival'], 120):.0%} |")
    lines.append("\n| line | n | median min | still up at 2 h |\n|---|---|---|---|")
    for r, v in sorted(L["by_route"].items(), key=lambda kv: -kv[1]["n"]):
        lines.append(f"| {r} | {v['n']} | {v['p50'] or '>360'} | {s_at(v['survival'], 120):.0%} |")
    lines.append("\n| time band | n | median min |\n|---|---|---|")
    for b, v in L["by_band"].items():
        lines.append(f"| {b} | {v['n']} | {v['p50'] or '>360'} |")
    lines.append("\n## 2. The MTA's stated end\n")
    se = L.get("stated_end", {})
    if se:
        lines.append(f"{se['n']} alerts carried a stated end, a median {se['median_stated_min']:.0f} min after creation (quartiles {se['p25_stated_min']:.0f}–{se['p75_stated_min']:.0f}). "
                     f"Of the {se['n_ended']} whose end was observed, {se['share_expired_on_time']:.0%} vanished within three minutes of it, "
                     f"{se['share_withdrawn_early']:.0%} were withdrawn earlier, and {se['share_extended']:.0%} were extended past it, by a median {se['median_extension_min']:.0f} min. "
                     "So the stated end is a deadline that is kept or pushed, not a forecast of the delay: the realtime score runs on time relative to it.\n")
        rel = L["relative"]["all"]["survival"]
        rg = L["relative"]["grid_start"]
        def r_at(t):
            i = int((t - rg) // g)
            return rel[i] if 0 <= i < len(rel) else None
        lines.append(f"Relative to the stated end, the share still posted: 30 min before {r_at(-30):.0%} · at it {r_at(0):.0%} · 10 min after {r_at(10):.0%} · 30 min after {r_at(30):.0%} · 2 h after {r_at(120):.0%}.\n")
    lines.append("## 3. Where and when\n")
    st = sorted(L["by_station"].items(), key=lambda kv: -kv[1]["n"])[:15]
    lines.append("| station named | alerts | median min | lines | causes |\n|---|---|---|---|---|")
    for s, v in st:
        lines.append(f"| {s} | {v['n']} | {v['p50'] or '>360'} | {' '.join(v['routes'])} | {', '.join(f'{k} {n}' for k, n in v['causes'].items())} |")
    lines.append(f"\nA station is named in {events['station'].notna().mean():.0%} of alerts; the direction in {1 - L['direction_share'].get('unknown', 0):.0%}.\n")
    lines.append("## 4. Staleness: the alert against the feed\n")
    stl = model["stale"]
    if stl.get("all"):
        s = stl["all"]
        lines.append(f"{stl['n_followed']} alerts could be followed in the feed: the lateness of arrivals per 10 min on the alert's lines, at the stops within three of the "
                     f"station it names in the direction it names ({stl['share_local']:.0%} of them; the whole line otherwise), against the hour before the alert less its last ten minutes. "
                     f"The feed showed a delay of two minutes or more over that baseline for {stl['share_delay_seen']:.0%} of alerts ({stl['n_delay_seen']}); the rest never registered there, "
                     f"a delay too local or too brief for the arrivals to carry, or one the alert overstated.\n")
        lines.append(f"Where a delay showed and then cleared ({stl['n_measured']} alerts): the stops were back to normal a median {s['median_recovery_min']:.0f} min after the alert was posted, "
                     f"and the alert stayed up a median {s['median_lag_min']:.0f} min after that (upper quartile {s['p75_lag_min']:.0f}); "
                     f"{s['share_removed_within_15']:.0%} were gone within 15 min of the feed looking normal, {s['share_removed_within_30']:.0%} within 30.\n")
        lines.append("| cause | n | recovery after min | alert outlives by min | gone within 30 min of recovery |\n|---|---|---|---|---|")
        for c, v in sorted(stl["by_cause"].items(), key=lambda kv: -kv[1]["n"]):
            lines.append(f"| {c} | {v['n']} | {v['median_recovery_min']:.0f} | {v['median_lag_min']:.0f} | {v['share_removed_within_30']:.0%} |")
    else:
        lines.append("No alert could be followed in the feed (no matching arrivals in the store).\n")
    pwm = model.get("prewarn") or {}
    if pwm.get("all"):
        lines.append("\n## 5. Before the alert: slowdowns the feed sees first\n")
        a = pwm["all"]
        lines.append(f"A slowdown episode is a segment where, over a trailing 20 minutes, at least two trains and at least 60% of them lost two minutes or more "
                     f"between the same two stops (the detector in realtime/incidents.py). {pwm['n_episodes']} episodes were found over {sources.get('prewarn_days', 0):.0f} days, "
                     f"about {pwm['n_episodes'] / max(sources.get('polling_hours', 1), 1):.0f} an hour across the network while polling; "
                     f"{pwm['share_already_alerted']:.0%} began while a delay alert on the line was already posted. Of the {pwm['n_open']} with no alert yet, "
                     f"a delay alert on the line followed within 30 min for {a['p_alert_30']:.0%} and within 60 min for {a['p_alert_60']:.0%}"
                     + (f", a median {a['median_lead_min']:.0f} min after the slowdown began" if a.get('median_lead_min') else "")
                     + (f". Chance alone, a random half hour on those lines, gives {a['base_p_alert_30']:.1%} and an hour {a['base_p_alert_60']:.1%}: "
                        f"a slowdown multiplies the odds of an alert by {a['lift_30']:.1f} over 30 min and {a['lift_60']:.1f} over 60" if a.get('lift_30') else "")
                     + ". Most slowdowns still lead to nothing the MTA posts, so the pre-warning is a raised chance, not a forecast.\n")
        lines.append("| trains lost | how many | n | alert within 30 min | within 60 min |\n|---|---|---|---|---|")
        for r in pwm.get("by_severity", []):
            lines.append(f"| {r['loss']} | {r['trains']} | {r['n']} | {r['p_alert_30']:.0%} | {r['p_alert_60']:.0%} |")
        if pwm.get("by_route"):
            lines.append("\n| line | slowdowns | alert within 30 min |\n|---|---|---|")
            for r, v in sorted(pwm["by_route"].items(), key=lambda kv: -kv[1]["n"])[:12]:
                lines.append(f"| {r} | {v['n']} | {v['p_alert_30']:.0%} |")
        ld = pwm.get("leads") or {}
        if ld:
            lines.append(f"\nSeen from the alerts: of {ld['n_alerts']} delay alerts, a slowdown on their lines began in the 30 minutes before {ld['share_feed_first_30']:.0%} of them"
                         + (f", where chance alone would put one there for {ld['chance_30']:.0%} (lift {ld['lift_30']:.1f})" if ld.get('lift_30') else "")
                         + f"; within the hour before, {ld['share_feed_first_60']:.0%}"
                         + (f" against {ld['chance_60']:.0%} by chance (lift {ld['lift_60']:.1f})" if ld.get('lift_60') else "")
                         + (f". Where the feed was ahead, the nearest slowdown began a median {ld['median_lead_min']:.0f} min before the alert (lower quartile {ld['p25_lead_min']:.0f})" if ld.get('median_lead_min') else "")
                         + ". Slowdowns are so common that a slowdown in the hour before an alert is only weak evidence the feed saw that incident coming; the half-hour figure is the one to read.\n")
            if ld.get("by_cause"):
                lines.append("| cause | alerts | slowdown in the 30 min before | median lead min |\n|---|---|---|---|")
                for c, v in sorted(ld["by_cause"].items(), key=lambda kv: -kv[1]["n"]):
                    lines.append(f"| {c} | {v['n']} | {v['share_feed_first_30']:.0%} | {v['median_lead_min'] if v['median_lead_min'] is None else round(v['median_lead_min'])} |")
        loc = pwm.get("local") or {}
        fa, fs = loc.get("from_alerts") or {}, loc.get("from_slowdowns") or {}
        if fa and fs:
            lines.append(f"\n**Station-local.** The line-level test is too coarse, so the same two questions within {loc['reach']} stops of the station an alert names "
                         f"({loc['n_alerts_with_station']} alerts name one the schedule knows). Seen from those alerts: a slowdown on that stretch was under way when the alert "
                         f"was posted for {fa['slowdown_under_way']:.0%}, and one began in the {fa['before_min']:.0f} min before for {fa['began_in_before']:.0%}, against "
                         f"{fa['chance']:.0%} by chance (lift {fa['lift']:.1f})"
                         + (f"; where it did, it began a median {fa['median_lead_min']:.0f} min before the alert" if fa.get('median_lead_min') else "")
                         + f". Seen from the slowdowns: of {fs['n_open']} with no alert naming a nearby station yet, one followed within 30 min for {fs['p_alert_30']:.1%} "
                         f"against {fs['chance_30']:.1%} by chance (lift {fs['lift_30']:.1f}), and within 60 min for {fs['p_alert_60']:.1%} against {fs['chance_60']:.1%} (lift {fs['lift_60']:.1f}).\n")
            if fs.get("by_severity"):
                lines.append("| trains lost | how many | n | alert nearby within 30 min | by chance | lift | within 60 min | lift |\n|---|---|---|---|---|---|---|---|")
                for v in fs["by_severity"]:
                    lines.append(f"| {v['loss']} | {v['trains']} | {v['n']} | {v['p_alert_30']:.1%} | {v['chance_30']:.1%} | {v['lift_30']:.1f} | {v['p_alert_60']:.1%} | {v['lift_60']:.1f} |")
            if fa.get("by_cause"):
                lines.append("\n| cause | alerts | slowdown under way at posting | began in the 30 min before | by chance |\n|---|---|---|---|---|")
                for c, v in sorted(fa["by_cause"].items(), key=lambda kv: -kv[1]["n"]):
                    lines.append(f"| {c} | {v['n']} | {v['slowdown_under_way']:.0%} | {v['began_in_before']:.0%} | {v['chance']:.0%} |")
        lines.append("\nThe pre-warning: a slowdown holding now on a line with no delay alert is reported with where it is, how long it has held and what the trains "
                     "lost. It is a slowdown notice, not an alert forecast: the alert clause (\"an alert nearby follows N% of such slowdowns within 30 min, L× the usual\") "
                     "is added only where the station-local severity row shows a real lift over chance, which is the heaviest slowdowns. Read the other way, the feed "
                     "sees signal, track and fire trouble coming about half the time, a few minutes ahead; police, switch and person-on-track alerts it does not.\n")
    lines.append("\n## 6. The realtime score\n")
    lines.append("For a live alert the service reports when it was posted and where (the station in the text, the lines, the direction), its age, "
                 "and from the curves above: the chance it is gone within 15, 30 and 60 minutes and the expected remaining minutes, taken from the "
                 "curve relative to the MTA's stated end when there is one (the cause's curve, shrunk toward all alerts), else from age since creation. "
                 "The feed is then read against it: the line's lateness and held trains now. A line that has looked normal for a while while the alert "
                 "stands is scored stale with the table in section 4: the share of such alerts that were gone within 30 minutes of recovery.\n")
    phm = model.get("phases") or {}
    evd, pkm = phm.get("evidence") or {}, phm.get("peak") or {}
    if evd and phm.get("by_phase"):
        lines.append("\n## 7. The phases: starting, in effect, waning, stale\n")
        fe = evd["first_evidence_min"]
        lines.append(f"The same alerts followed at {phm['bin_min']}-minute bins, as the excess of the arrivals' lateness over the hour before the alert, at the stops within three "
                     f"of the station named ({evd['share_local']:.0%} of the {evd['n']} followed; the whole line otherwise). The feed showed the delay (two minutes or more over "
                     f"the baseline) at posting for {evd['share_under_way_at_posting']:.0%}, within 10 min for {evd['share_seen_within_10']:.0%}, within 20 for "
                     f"{evd['share_seen_within_20']:.0%}, within 30 for {evd['share_seen_within_30']:.0%}, and at some point for {evd['share_seen_ever']:.0%}. Among alerts "
                     f"that showed, the first evidence came a median {fe['p50']:.0f} min after posting (upper quartile {fe['p75']:.0f}). So the score reads a fresh alert as "
                     f"*starting* until {evd['never_min']:.0f} min with nothing in the feed, and *unconfirmed* past that: an alert that was going to register has, by then.\n")
        if pkm.get("n"):
            lines.append(f"Where the feed showed it ({pkm['n']} alerts), the delay peaked a median {pkm['minutes_to_peak_p50']:.0f} min after posting, at "
                         f"{pkm['peak_excess_sec_p50'] / 60:.1f} min over the baseline; the stops came back under the margin a median "
                         f"{pkm['minutes_to_recovery_p50']:.0f} min after posting ({pkm['minutes_peak_to_recovery_p50']:.0f} after the peak), with the alert still up for "
                         f"{pkm['share_recovered_while_posted']:.0%} of them.\n")
        lines.append("Each bin of each alert's life labeled with what was knowable then, and how the alert went from there:\n")
        lines.append("| phase | share of alert-minutes | alerts | median age min | gone within 15 min | within 30 | within 60 |\n|---|---|---|---|---|---|---|")
        def pct(v):
            return "–" if v is None else f"{v:.0%}"
        for pname in ph.PHASES:
            b = phm["by_phase"].get(pname)
            if b:
                lines.append(f"| {pname} | {b['share_of_minutes']:.0%} | {b['n_alerts']} | {b['median_age_min']:.0f} | {pct(b.get('p_gone_15'))} | {pct(b.get('p_gone_30'))} | {pct(b.get('p_gone_60'))} |")
        if phm.get("phase_by_age"):
            lines.append("\nWhat a rider sees at each point of an alert's life (share of bins in each phase):\n")
            lines.append("| age | starting | in effect | waning | stale | unconfirmed |\n|---|---|---|---|---|---|")
            for band, v in phm["phase_by_age"].items():
                lines.append(f"| {band} min | {v.get('starting', 0):.0%} | {v.get('in effect', 0):.0%} | {v.get('waning', 0):.0%} | {v.get('stale', 0):.0%} | {v.get('unconfirmed', 0):.0%} |")
        if phm.get("by_cause"):
            lines.append("\n| cause | alerts | feed shows it | first evidence min | gone within 30: in effect | waning | stale | unconfirmed |\n|---|---|---|---|---|---|---|---|")
            for c, v in sorted(phm["by_cause"].items(), key=lambda kv: -kv[1]["n_alerts"]):
                g = lambda pn: pct((v["phases"].get(pn) or {}).get("p_gone_30"))
                fm = v.get("first_evidence_min_p50")
                lines.append(f"| {c} | {v['n_alerts']} | {v['share_seen_ever']:.0%} | {'–' if fm is None else round(fm)} | {g('in effect')} | {g('waning')} | {g('stale')} | {g('unconfirmed')} |")
        na = phm.get("new_alert") or {}
        if na:
            lines.append("\nA new alert, by what the trains showed when it was posted:\n")
            lines.append("| trains at posting | alerts | feed ever shows it | median lifetime min | gone within 30 min of posting | within 60 |\n|---|---|---|---|---|---|")
            for k, label in (("trains_late_at_posting", "already late near the station"), ("trains_normal_at_posting", "on time")):
                v = na.get(k)
                if v:
                    ml = v.get("median_lifetime_min")
                    lines.append(f"| {label} | {v['n']} | {v['share_seen_ever']:.0%} | {'–' if ml is None else round(ml)} | {pct(v.get('p_gone_30_at_start'))} | {pct(v.get('p_gone_60_at_start'))} |")
        lines.append("\nThe realtime score (delay_service.assess_alert, the app's DelayModel.assess) reads each live alert this way: a status of *active* or *stale*, and the "
                     "interpretation, starting / in effect / waning / unconfirmed / stale, from the alert's age, the feed's excess lateness near its station now, the peak "
                     "so far and how long the stops have read normal, with the chance it is gone within 30 minutes from the phase's own record above. The server reads the "
                     "trajectory from the store's arrivals since posting; the phone from its boards and the lateness it has seen while open.\n")
    ho = model.get("holdout") or {}
    if ho.get("status") == "ok":
        lines.append("\n## 8. Chronological holdout calibration\n")
        ci = f"{ho['c_index']:.3f}" if ho.get("c_index") is not None else "–"
        km_ci = (ho.get("km") or {}).get("c_index")
        hz_ci = (ho.get("hazard_model") or {}).get("c_index")
        extra_ci = ""
        if km_ci is not None and hz_ci is not None:
            extra_ci = f" (KM C-index = {km_ci:.3f}, discrete-time logistic hazard C-index = {hz_ci:.3f})"
        lines.append(f"Trained strictly before {ho['cutoff_day']} ({ho['n_train']} alerts, alerts crossing the boundary right-censored) "
                     f"and evaluated on the following {ho['n_test']} alerts ({ho['n_test_ended']} observed ends): Harrell's C-index = {ci}{extra_ci}.\n")
        lines.append("| horizon | n | Brier score | base Brier | Brier skill | ECE | mean pred | obs rate |\n|---|---|---|---|---|---|---|---|")
        for h_key, hv in ho.get("by_horizon", {}).items():
            if not hv.get("n"):
                continue
            bs = f"{hv['brier_skill']:+.3f}" if hv.get("brier_skill") is not None else "–"
            lines.append(f"| {h_key} min | {hv['n']} | {hv['brier']:.4f} | {hv['base_brier']:.4f} | {bs} | {hv['ece']:.4f} | {hv['mean_pred']:.1%} | {hv['obs_rate']:.1%} |")
        if ho.get("km") and ho.get("hazard_model"):
            lines.append("\n| model | horizon | IPCW Brier | ECE | C-index |\n|---|---|---|---|---|")
            for label, blk in (("Kaplan-Meier", ho["km"]), ("Logistic Hazard", ho["hazard_model"])):
                c_s = f"{blk['c_index']:.3f}" if blk.get("c_index") is not None else "–"
                for h_key, hv in (blk.get("by_horizon") or {}).items():
                    if hv.get("n"):
                        lines.append(f"| {label} | {h_key} min | {hv['brier']:.4f} | {hv['ece']:.4f} | {c_s} |")
        lines.append("")
    lines.append("## Limits\n")
    lines.append("Two weeks of alerts from one collector; ends are only observed while it polls; the station is read from the text, which names "
                 "the place of the cause rather than every stop affected; the feed's lateness is a median over the whole line, so a localised delay "
                 "can read as recovered while one segment still crawls. The curves shrink toward their parents, so thin groups lean on the overall shape.\n")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default="data/mta.sqlite")
    ap.add_argument("--lake", default=None, help="Parquet lake directory (e.g. data/lake) — reads full lake alerts & arrivals instead of --store")
    ap.add_argument("--gtfs", default="data/gtfs_subway.zip")
    ap.add_argument("--out", default="data/delay_model.json")
    ap.add_argument("--report", default="docs/delay_model_report.md")
    ap.add_argument("--lines", default="ios/WhichWay/WhichWay/Resources/Seed/client_schedule.json",
                    help="the client schedule, for the stops around a named station")
    ap.add_argument("--no-recovery", action="store_true", help="skip the arrivals matching (the stale tables)")
    ap.add_argument("--prewarn-days", type=float, default=14, help="days of arrivals for the slowdown episodes (0: skip)")
    ap.add_argument("--reuse-episodes", action="store_true", help="use the cached slowdown episodes beside --out instead of matching arrivals again")
    args = ap.parse_args()

    lake: Lake | None = None
    con: sqlite3.Connection | None = None
    if args.lake:
        al, windows, lake = load_lake(Path(args.lake))
        source_label = args.lake
    else:
        al, windows, con = load_store(Path(args.store))
        source_label = args.store
    ev = dl.live_events(al, windows=windows)
    tables = dl.lifecycle_tables(ev)
    hazard_model = fit_alert_hazard_model(ev)
    holdout = evaluate_holdout(ev)
    stale: dict = {"n_measured": 0}
    rec = pd.DataFrame()
    prewarn: dict = {}
    phases: dict = {}
    if not args.no_recovery and len(ev):
        static = lib.load_static(args.gtfs)
        lines = {}
        if Path(args.lines).exists():
            lines = json.loads(Path(args.lines).read_text()).get("lines", {})
        cache = Path(args.out).with_name("delay_episodes.csv.gz")
        matched = pd.DataFrame()
        if args.prewarn_days > 0 and args.reuse_episodes and cache.exists():
            episodes = pd.read_csv(cache)
            print(f"{len(episodes)} slowdown episodes from {cache}", flush=True)
        elif args.prewarn_days > 0:
            arr = lake_arrivals_since(lake, args.prewarn_days) if lake is not None else arrivals_since(con, args.prewarn_days)
            print(f"matching {len(arr)} arrivals from the last {args.prewarn_days:.0f} days", flush=True)
            matched = match_in_chunks(arr, static) if not arr.empty else arr
            episodes = pw.slowdown_episodes(pw.segment_losses(matched)) if not matched.empty else pd.DataFrame()
            if len(episodes):
                episodes.to_csv(cache, index=False, compression="gzip")
        else:
            episodes = pd.DataFrame()
        if len(episodes):
            labeled = pw.label_episodes(episodes, ev)
            leads = pw.alert_leads(ev, episodes)
            prewarn = pw.prewarn_tables(labeled, leads, base=pw.base_rates(ev, episodes, windows))
            prewarn["local"] = pw.local_tables(ev, episodes, lines, windows)
            print(f"{len(episodes)} slowdown episodes, {int((~labeled['covered']).sum())} with no alert yet", flush=True)
        if matched.empty:
            arr = lake_arrivals_around(lake, ev) if lake is not None else arrivals_around(con, ev)
            matched = match_arrivals(arr, static) if not arr.empty else arr
        if not matched.empty:
            bins = dl.stop_lateness_bins(matched)
            rec = dl.recovery_lag(ev, bins, windows, lines=lines)
            phases = ph.calibrate(ev, matched, lines, windows, signal=ph.SIGNAL, static=static)
            print(f"phases: {phases.get('n_followed', 0)} alerts followed at {ph.BIN_MIN}-min bins on the {ph.SIGNAL} signal", flush=True)
            stale = dl.stale_tables(rec)
    sources = {"store": source_label, "windows": len(windows), "polling_hours": sum(b - a for a, b in windows) / 3600,
               "first_day": datetime.fromtimestamp(float(ev["start_ts"].min()), NY_TZ).strftime("%Y-%m-%d") if len(ev) else None,
               "last_day": datetime.fromtimestamp(float(ev["end_ts"].max()), NY_TZ).strftime("%Y-%m-%d") if len(ev) else None,
               "prewarn_days": args.prewarn_days}
    model = dl.build_model(tables, stale, time.time(), sources)
    if hazard_model is not None:
        model["hazard_model"] = hazard_model
    model["prewarn"] = prewarn
    model["phases"] = phases
    model["holdout"] = holdout
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(dl.dumps(model))
    rp = Path(args.report)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(report(model, ev, rec, sources))
    if con is not None:
        con.close()
    print(f"{len(ev)} alerts, {tables.get('n_ended', 0)} ends observed, {stale.get('n_measured', 0)} followed in the feed -> {out} ({out.stat().st_size // 1024} KB), {rp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
