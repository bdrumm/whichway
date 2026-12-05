"""Cause attribution: several independent *lenses* each produce evidence.

Each lens answers "what fraction of the problem events at the target does this
explanation cover, and how much more likely is a problem when the explanation
is present?" (share explained and lift). Ranking combines lenses per cause.

Evidence comes in two kinds:

* **location** evidence says *where* the delay originates (inherited from
  upstream, accumulated on the approach, already late at the terminal);
* **cause** evidence says *why* (signal alert active, planned work, merge
  conflicts at an interlining point, missing trains, dwell-time pattern,
  weather, MTA-reported incident categories, ...).

Lenses
------
temporal            - are problems concentrated in a few hours / day types?
alerts              - were unplanned MTA alerts (signal, track, police...) active?
planned_work        - were planned service changes active?
upstream            - was the train already late upstream (inherited) or did it
                      lose time on the approach (local)? which segment loses time?
run_time_pattern    - is time lost on one segment (restriction / signal timer)
                      or spread across stops (dwell)?
gap_inheritance     - did headway gaps already exist upstream?
merge               - do trains held behind another route at an interlining
                      stop lose time there?
terminal            - were trains already late leaving the terminal?
service_delivered   - are scheduled trains missing (cancellations)?
incidents           - which MTA-reported delay categories over-index for the line?
weather             - do problems correlate with precipitation / temperature?
prediction_volatility - did ETAs drift more on problem arrivals (holds)?
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field

import numpy as np
import pandas as pd
from scipy import stats

from .. import config
from ..sources.alerts import alert_kind
from ..sources.gtfs_static import NY_TZ, StaticGTFS
from . import trends as tr
from .significance import mann_whitney_p

PEAK_HOURS = {7, 8, 9, 16, 17, 18, 19}
LATE_NIGHT_HOURS = {22, 23, 0, 1, 2, 3, 4, 5}
LOCATION_LENSES = {"upstream", "gap_inheritance"}
LIFT_LENSES = {"alerts", "planned_work", "weather", "incidents"}   # lenses whose lift is informative for ranking

MIN_PROBLEMS = 10       # fewest problem arrivals for a pattern lens to speak
MIN_LATE = 5            # fewest late arrivals for the upstream / terminal lenses
MIN_GAPS = 8            # fewest gap arrivals for the gap-inheritance lens
MILD_LATE_SEC = 120     # fallback lateness threshold when few trains are formally late


@dataclass
class Evidence:
    lens: str
    cause: str
    share_explained: float
    lift: float
    confidence: float
    summary: str
    details: dict = field(default_factory=dict)

    @property
    def kind(self) -> str:
        """'location' evidence says *where* delay originates; 'cause' evidence says *why*."""
        return "location" if self.lens in LOCATION_LENSES else "cause"

    def as_dict(self) -> dict:
        d = asdict(self)
        d["kind"] = self.kind
        d["details"] = _jsonable(self.details)
        return d


def _jsonable(obj):
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return None if np.isnan(obj) else float(obj)
    if isinstance(obj, float) and np.isnan(obj):
        return None
    if isinstance(obj, pd.DataFrame):
        return _jsonable(obj.to_dict(orient="records"))
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return obj


def _lift(p_with: float, p_without: float) -> float:
    if not np.isfinite(p_with) or not np.isfinite(p_without):
        return float("nan")
    if p_without <= 0:
        return float("inf") if p_with > 0 else 1.0
    return float(p_with / p_without)


def _finite_lift(x: float) -> float:
    return 1.0 if not np.isfinite(x) else x


# --------------------------------------------------------------------------- #
# Lenses
# --------------------------------------------------------------------------- #
def temporal_lens(flagged: pd.DataFrame) -> list[Evidence]:
    out: list[Evidence] = []
    if flagged.empty or flagged["problem"].sum() < MIN_PROBLEMS:
        return out
    hp = tr.hour_pattern(flagged)
    conc = tr.concentration(hp, top_n=2)
    top = set(conc["top_hours"])
    in_top = flagged["hour"].isin(top)
    lift = _lift(flagged.loc[in_top, "problem"].mean(), flagged.loc[~in_top, "problem"].mean()) if (~in_top).any() else float("nan")
    if conc["concentrated"]:
        if top & PEAK_HOURS:
            cause, conf = "peak_capacity_dwell", 0.3
            why = "problems cluster in peak hours, consistent with dwell-time / crowding / capacity limits"
        elif top & LATE_NIGHT_HOURS:
            cause, conf = "planned_work", 0.4
            why = "problems cluster late at night, typical of planned track work windows"
        else:
            cause, conf = "time_specific", 0.35
            why = "problems cluster in specific off-peak hours"
        out.append(Evidence("temporal", cause, conc["problem_share"], _finite_lift(lift), conf,
                            f"{conc['problem_share']:.0%} of problem arrivals fall in hours {sorted(top)} "
                            f"(which carry {conc['arrival_share']:.0%} of arrivals); {why}.",
                            {"hour_pattern": hp, "top_hours": sorted(top)}))
    dp = tr.dow_pattern(flagged)
    if not dp.empty and dp["problems"].sum() > 0:
        wk = dp[dp["dow"] >= 5]
        wd = dp[dp["dow"] < 5]
        if len(wk) and len(wd) and wk["arrivals"].sum() > 0 and wd["arrivals"].sum() > 0:
            rate_wk = wk["problems"].sum() / wk["arrivals"].sum()
            rate_wd = wd["problems"].sum() / wd["arrivals"].sum()
            l = _lift(rate_wk, rate_wd)
            if np.isfinite(l) and l >= 1.5 and wk["problems"].sum() >= MIN_PROBLEMS:
                out.append(Evidence("temporal", "planned_work", float(wk["problems"].sum() / dp["problems"].sum()), l, 0.4,
                                    f"Weekend problem rate is {l:.1f}x the weekday rate; weekend service changes / planned work likely.",
                                    {"dow_pattern": dp}))
    return out


def alerts_lens(flagged: pd.DataFrame, alerts: pd.DataFrame, route_ids: list[str], stop_ids: list[str],
                open_end_grace_sec: float = 3 * 3600, defaults: config.AnalysisDefaults = config.DEFAULTS) -> list[Evidence]:
    out: list[Evidence] = []
    if flagged.empty or alerts is None or alerts.empty:
        return out
    ts = flagged["arrival_ts"].values
    routes = flagged["route_id"].astype(str).values
    unplanned_masks: dict[str, np.ndarray] = {}
    planned_hit = np.zeros(len(flagged), dtype=bool)
    stop_set = set(stop_ids)
    for a in alerts.itertuples(index=False):
        if alert_kind(a.alert_type, a.header) == "notice":
            continue  # boarding changes, station notices etc. are not delay conditions
        if a.routes and not (set(a.routes) & set(route_ids)):
            continue
        if a.stops and stop_set and not (set(a.stops) & stop_set) and not a.routes:
            continue
        start = a.active_start if a.active_start is not None and np.isfinite(a.active_start) else -np.inf
        end = a.active_end if a.active_end is not None and np.isfinite(a.active_end) else (
            (a.updated_at if a.updated_at is not None and np.isfinite(a.updated_at) else start) + open_end_grace_sec)
        m = (ts >= start) & (ts <= end)
        if a.routes:
            m &= np.isin(routes, list(a.routes))
        if not m.any():
            continue
        if a.planned:
            planned_hit |= m
        else:
            cat = str(a.cause_category) if (a.cause_category is not None and str(a.cause_category).strip()) else "unknown"
            if cat not in unplanned_masks:
                unplanned_masks[cat] = np.zeros(len(flagged), dtype=bool)
            unplanned_masks[cat] |= m
    prob = flagged["problem"].values.astype(bool)
    n_prob = int(prob.sum())
    if n_prob < MIN_LATE:
        return out
    if unplanned_masks:
        covered_any = np.logical_or.reduce(list(unplanned_masks.values()))
        no_alert_mask = ~covered_any
        cat_rows: list[tuple[int, str, Evidence]] = []
        for cat in sorted(unplanned_masks):
            cat_mask = unplanned_masks[cat]
            if not cat_mask.any():
                continue
            n_cat_prob = int(prob[cat_mask].sum())
            cat_share = n_cat_prob / n_prob
            if cat_share < 0.03:
                continue
            # Per-category p_with vs clean no-alert baseline (falling back to ~cat_mask if every train had an alert)
            p_with = float(prob[cat_mask].mean())
            if no_alert_mask.any():
                p_without = float(prob[no_alert_mask].mean())
            elif (~cat_mask).any():
                p_without = float(prob[~cat_mask].mean())
            else:
                continue
            p_without_cat = float(prob[~cat_mask].mean()) if (~cat_mask).any() else float("nan")
            lift = _lift(p_with, p_without)
            conf = 0.7 if lift >= defaults.alert_lift_threshold else 0.45
            ev = Evidence(
                "alerts", cat, float(cat_share), _finite_lift(lift), conf,
                f"{cat_share:.0%} of problem arrivals happened while an MTA '{cat}' alert was active "
                f"for the line (problem rate {p_with:.0%} with '{cat}' alert vs {p_without:.0%} without alerts, lift {lift:.1f}x).",
                {"alert_category": cat, "n_problem_covered": n_cat_prob, "n_covered": int(cat_mask.sum()),
                 "p_with": p_with, "p_without": p_without, "p_without_cat": p_without_cat, "multi_label": True},
            )
            cat_rows.append((-n_cat_prob, cat, ev))
        cat_rows.sort(key=lambda x: (x[0], x[1]))
        out.extend(ev for _, _, ev in cat_rows)
    if n_prob and planned_hit.any():
        p_with = float(prob[planned_hit].mean())
        p_without = float(prob[~planned_hit].mean()) if (~planned_hit).any() else float("nan")
        lift = _lift(p_with, p_without)
        share = float(prob[planned_hit].sum() / n_prob)
        if share >= 0.03:
            out.append(Evidence("planned_work", "planned_work", float(share), _finite_lift(lift),
                                0.6 if lift >= 1.3 else 0.35,
                                f"{share:.0%} of problem arrivals occurred during planned service changes (lift {lift:.1f}x).",
                                {"p_with": p_with, "p_without": p_without}))
    return out


def _segment_excess_stats(
    target_df: pd.DataFrame,
    upstream_df: pd.DataFrame,
    stops_chain: list[str],
    name,
) -> pd.DataFrame:
    """Per-segment run-time excess (actual minus scheduled) across ALL trips in ``target_df``."""
    if target_df is None or target_df.empty or upstream_df is None or upstream_df.empty:
        return pd.DataFrame()
    tgt = target_df.drop_duplicates("trip_key")
    arr_piv = upstream_df.pivot_table(index="trip_key", columns="stop_id", values="arrival_ts", aggfunc="first")
    sch_piv = upstream_df.pivot_table(index="trip_key", columns="stop_id", values="sched_arrival_ts", aggfunc="first")
    tgt_arr = tgt.set_index("trip_key")["arrival_ts"]
    tgt_sch = tgt.set_index("trip_key")["sched_arrival_ts"]
    common_tks = [tk for tk in tgt["trip_key"] if tk in arr_piv.index]
    if not common_tks:
        return pd.DataFrame()
    arr_sub = arr_piv.reindex(common_tks)
    sch_sub = sch_piv.reindex(common_tks)
    t_arr_sub = tgt_arr.reindex(common_tks)
    t_sch_sub = tgt_sch.reindex(common_tks)

    rows = []
    for i in range(len(stops_chain) - 1):
        s_from, s_to = stops_chain[i], stops_chain[i + 1]
        if s_from not in arr_sub.columns or s_from not in sch_sub.columns:
            continue
        a0 = pd.to_numeric(arr_sub[s_from], errors="coerce").to_numpy(dtype=float)
        c0 = pd.to_numeric(sch_sub[s_from], errors="coerce").to_numpy(dtype=float)
        if s_to == "__target__":
            a1 = pd.to_numeric(t_arr_sub, errors="coerce").to_numpy(dtype=float)
            c1 = pd.to_numeric(t_sch_sub, errors="coerce").to_numpy(dtype=float)
        else:
            if s_to not in arr_sub.columns or s_to not in sch_sub.columns:
                continue
            a1 = pd.to_numeric(arr_sub[s_to], errors="coerce").to_numpy(dtype=float)
            c1 = pd.to_numeric(sch_sub[s_to], errors="coerce").to_numpy(dtype=float)
        ok = np.isfinite(a0) & np.isfinite(a1) & np.isfinite(c0) & np.isfinite(c1)
        if not ok.any():
            continue
        exc = (a1[ok] - a0[ok]) - (c1[ok] - c0[ok])
        rows.append({
            "from": s_from, "to": s_to, "from_name": name(s_from),
            "to_name": "target" if s_to == "__target__" else name(s_to),
            "n": int(exc.size),
            "mean_excess_sec": float(np.mean(exc)),
            "median_excess_sec": float(np.median(exc)),
            "p75_excess_sec": float(np.quantile(exc, 0.75)),
        })
    return pd.DataFrame(rows)


def upstream_lens(
    flagged: pd.DataFrame,
    upstream_matched: pd.DataFrame,
    upstream_stops: list[str],
    static: StaticGTFS | None,
    defaults: config.AnalysisDefaults = config.DEFAULTS,
    route_label: str = "",
    baseline_flagged: pd.DataFrame | None = None,
    baseline_upstream_matched: pd.DataFrame | None = None,
) -> list[Evidence]:
    """``upstream_stops`` nearest-first. ``upstream_matched`` has lateness at those stops.

    Emits a *location* evidence (inherited vs local share among late trains) and, from
    **unconditional** per-segment run-time excess across ALL trains (window minus baseline
    when baseline frames are provided, eliminating ``is_late`` collider selection bias),
    a *cause* evidence (single slow segment vs spread-out dwell loss).
    """
    out: list[Evidence] = []
    if upstream_matched is None or upstream_matched.empty or not upstream_stops or flagged.empty:
        return out
    late = flagged[flagged["is_late"]]
    thr = defaults.late_threshold_sec
    if len(late) < MIN_LATE:
        late = flagged[flagged["lateness_sec"] >= MILD_LATE_SEC]
        thr = MILD_LATE_SEC
    if len(late) < MIN_LATE:
        return out
    name = (lambda s: static.stop_name(s) if static else s)
    rl = f"[{route_label}] " if route_label else ""
    piv = upstream_matched.pivot_table(index="trip_key", columns="stop_id", values="lateness_sec", aggfunc="first")
    chain = list(reversed(upstream_stops))  # farthest -> nearest
    origins: dict[str, int] = {}
    inherited = 0
    n_eval = 0
    for row in late.itertuples(index=False):
        if row.trip_key not in piv.index:
            continue
        lats = piv.loc[row.trip_key]
        known = [(s, lats.get(s, np.nan)) for s in chain]
        known = [(s, l) for s, l in known if np.isfinite(l)]
        if not known:
            continue
        n_eval += 1
        nearest_stop, nearest_lat = known[-1]
        if nearest_lat >= thr * 0.6:
            inherited += 1
            origin = next((s for s, l in known if l >= thr * 0.6), known[0][0])
            if origin == known[0][0] and known[0][1] >= thr * 0.6:
                origin = f"at_or_before:{known[0][0]}"
        else:
            origin = f"approach:{nearest_stop}->target"
        origins[origin] = origins.get(origin, 0) + 1
    if n_eval < MIN_LATE:
        return out
    inh_share = inherited / n_eval
    local_share = 1 - inh_share
    # Unconditional per-segment run-time excess across ALL trains (eliminating is_late collider bias).
    stops_chain = chain + ["__target__"]
    win_segs = _segment_excess_stats(flagged, upstream_matched, stops_chain, name)
    has_base = (baseline_flagged is not None and not baseline_flagged.empty
                and baseline_upstream_matched is not None and not baseline_upstream_matched.empty)
    if not win_segs.empty:
        win_segs["window_mean_excess_sec"] = win_segs["mean_excess_sec"]
        win_segs["window_median_excess_sec"] = win_segs["median_excess_sec"]
        win_segs["unconditional"] = True
        if has_base:
            base_segs = _segment_excess_stats(baseline_flagged, baseline_upstream_matched, stops_chain, name)
            if not base_segs.empty:
                bmap = base_segs.set_index(["from", "to"])
                bm_mean = [float(bmap.loc[(r["from"], r["to"]), "mean_excess_sec"]) if (r["from"], r["to"]) in bmap.index else 0.0
                           for _, r in win_segs.iterrows()]
                bm_med = [float(bmap.loc[(r["from"], r["to"]), "median_excess_sec"]) if (r["from"], r["to"]) in bmap.index else 0.0
                          for _, r in win_segs.iterrows()]
                win_segs["baseline_mean_excess_sec"] = bm_mean
                win_segs["baseline_median_excess_sec"] = bm_med
                win_segs["mean_excess_sec"] = win_segs["window_mean_excess_sec"] - win_segs["baseline_mean_excess_sec"]
                win_segs["median_excess_sec"] = win_segs["window_median_excess_sec"] - win_segs["baseline_median_excess_sec"]
    segs = win_segs
    worst = segs.sort_values("mean_excess_sec", ascending=False).iloc[0] if len(segs) else None
    origin_tbl = sorted(origins.items(), key=lambda kv: -kv[1])
    origin_desc = ", ".join(f"{_origin_label(o, name)}: {n}" for o, n in origin_tbl[:4])
    qual = "late" if thr == defaults.late_threshold_sec else f"mildly late (>= {MILD_LATE_SEC}s)"
    if inh_share >= defaults.upstream_origin_share_threshold:
        cause, conf = "upstream_propagation", 0.7
        summ = (f"{rl}{inh_share:.0%} of {qual} trains were already late at {name(upstream_stops[0])} (inherited delay). "
                f"Origins: {origin_desc}.")
    elif local_share >= defaults.upstream_origin_share_threshold:
        cause, conf = "local_segment", 0.7
        summ = (f"{rl}{local_share:.0%} of {qual} trains lost their time between {name(upstream_stops[0])} and the target "
                f"(local cause on the approach: signals/timers, merge holds, dwell). Origins: {origin_desc}.")
    else:
        cause, conf = "mixed_origin", 0.4
        summ = f"{rl}Delay origin is mixed: {inh_share:.0%} inherited upstream, {local_share:.0%} on the approach. Origins: {origin_desc}."
    if worst is not None and worst["mean_excess_sec"] > 30:
        ref_lbl = "vs baseline" if has_base else "vs schedule"
        summ += (f" Largest unconditional time loss on segment {worst['from_name']} -> {worst['to_name']} "
                 f"(mean +{worst['mean_excess_sec']:.0f}s {ref_lbl} across all trains).")
    out.append(Evidence("upstream", cause, float(max(inh_share, local_share)), float("nan"), conf, summ,
                        {"route": route_label, "inherited_share": inh_share, "local_share": local_share, "n_evaluated": n_eval,
                         "late_share": float(len(late) / max(len(flagged), 1)),
                         "lateness_threshold_sec": thr, "unconditional_segments": True, "baseline_adjusted": bool(has_base),
                         "origins": [{"origin": o, "label": _origin_label(o, name), "n": n} for o, n in origin_tbl],
                         "segments": segs}))
    # Run-time pattern: one slow segment vs. loss spread across stops (on unconditional segment excess).
    if len(segs) >= 2:
        lossy = segs[segs["mean_excess_sec"] >= 20]
        total = float(segs["mean_excess_sec"].clip(lower=0).sum())
        if total > 0 and worst is not None:
            top_share = float(worst["mean_excess_sec"] / total)
            seg_desc = ", ".join(f"{r.from_name} -> {r.to_name} +{r.mean_excess_sec:.0f}s" for r in lossy.itertuples(index=False))
            if len(lossy) >= 3 and top_share < 0.5:
                out.append(Evidence("run_time_pattern", "dwell_time", float(min(1.0, len(lossy) / max(len(segs), 1))), float("nan"), 0.5,
                                    f"{rl}Time is lost a little at every stop ({seg_desc}): a dwell-time / crowding pattern rather than one bad segment.",
                                    {"route": route_label, "segments": lossy, "top_segment_share": top_share, "unconditional": True}))
            elif len(segs) >= 3 and worst["mean_excess_sec"] >= 60 and top_share >= 0.6:
                out.append(Evidence("run_time_pattern", "segment_restriction", top_share, float("nan"), 0.5,
                                    f"{rl}{top_share:.0%} of the run-time loss sits on one segment ({worst['from_name']} -> {worst['to_name']}, "
                                    f"unconditional mean +{worst['mean_excess_sec']:.0f}s): a signal timer, speed restriction, or failure on that segment.",
                                    {"route": route_label, "segment": f"{worst['from_name']} -> {worst['to_name']}",
                                     "top_segment_share": top_share, "unconditional": True}))
    return out


def _origin_label(origin: str, name) -> str:
    if origin.startswith("at_or_before:"):
        return f"at or before {name(origin.split(':', 1)[1])}"
    if origin.startswith("approach:"):
        return f"on approach from {name(origin.split(':', 1)[1].split('->')[0])}"
    return f"at {name(origin)}"


def gap_inheritance_lens(flagged: pd.DataFrame, upstream_matched: pd.DataFrame, nearest_upstream: str | None,
                         static: StaticGTFS | None, defaults: config.AnalysisDefaults = config.DEFAULTS,
                         route_label: str = "") -> list[Evidence]:
    out: list[Evidence] = []
    gaps = flagged[flagged["is_gap"]]
    if len(gaps) < MIN_GAPS or upstream_matched is None or upstream_matched.empty or not nearest_upstream:
        return out
    up = upstream_matched[upstream_matched["stop_id"] == nearest_upstream].sort_values("arrival_ts").copy()
    if route_label:
        up = up[up["route_id"].astype(str) == route_label]
    if up.empty:
        return out
    up["headway_sec"] = up.groupby("route_id")["arrival_ts"].diff()
    ref = up["sched_headway_sec"] if "sched_headway_sec" in up else pd.Series(np.nan, index=up.index)
    fallback = up.groupby(pd.to_datetime(up["arrival_ts"], unit="s", utc=True).dt.hour)["headway_sec"].transform("median")
    up["ratio"] = up["headway_sec"] / ref.fillna(fallback)
    up_gap = up.set_index("trip_key")["ratio"]
    ratios = gaps["trip_key"].map(up_gap)
    known = ratios.dropna()
    if len(known) < MIN_GAPS:
        return out
    inherited = float((known >= defaults.gap_ratio).mean())
    nm = static.stop_name(nearest_upstream) if static else nearest_upstream
    rl = f"[{route_label}] " if route_label else ""
    if inherited >= 0.6:
        cause, conf, txt = "upstream_propagation", 0.6, f"{rl}{inherited:.0%} of headway gaps at the target already existed at {nm}."
    elif inherited <= 0.3:
        cause, conf, txt = "local_segment", 0.6, f"{rl}Only {inherited:.0%} of gaps existed at {nm}: gaps open up on the approach (holds, merges, slow segment)."
    else:
        cause, conf, txt = "mixed_origin", 0.3, f"{rl}{inherited:.0%} of gaps existed at {nm}."
    out.append(Evidence("gap_inheritance", cause, inherited if cause != "local_segment" else 1 - inherited, float("nan"), conf, txt,
                        {"route": route_label, "inherited_gap_share": inherited, "n": int(len(known))}))
    return out


def _clean_track(series: pd.Series | None, n: int) -> np.ndarray:
    """Normalize ``actual_track`` values to stripped strings or None."""
    if series is None:
        return np.array([None] * n, dtype=object)
    out = np.empty(n, dtype=object)
    for i, v in enumerate(series):
        if v is None or (isinstance(v, (float, np.floating)) and np.isnan(v)) or pd.isna(v):
            out[i] = None
        else:
            s = str(v).strip()
            out[i] = None if (not s or s.lower() in ("nan", "none")) else s
    return out


def match_same_track_leaders(
    mine_df: pd.DataFrame,
    others_df: pd.DataFrame,
    projected_col: str = "projected",
) -> tuple[np.ndarray, np.ndarray, np.ndarray, bool]:
    """Find the most recent other-route arrival before each train's ``projected`` time.

    When ``actual_track`` is populated on both ``mine_df`` and ``others_df``, strictly
    restricts matches to the EXACT same physical track (eliminating cross-track fake
    express/local merge conflicts). Falls back to stop-level matching when track data
    is unavailable.

    Returns ``(gap_sec, leader_lateness, leader_route, track_filtered)``.
    """
    n = len(mine_df)
    gap = np.full(n, np.inf, dtype=float)
    leader_lat = np.full(n, np.nan, dtype=float)
    leader_route = np.full(n, None, dtype=object)
    if n == 0 or others_df.empty:
        return gap, leader_lat, leader_route, False

    proj = mine_df[projected_col].to_numpy(dtype=float)
    m_trk = _clean_track(mine_df["actual_track"] if "actual_track" in mine_df.columns else None, n)
    o_trk = _clean_track(others_df["actual_track"] if "actual_track" in others_df.columns else None, len(others_df))
    has_track = bool(any(t is not None for t in m_trk) and any(t is not None for t in o_trk))

    o_ts_all = others_df["arrival_ts"].to_numpy(dtype=float)
    o_lat_all = pd.to_numeric(others_df["lateness_sec"], errors="coerce").to_numpy(dtype=float) if "lateness_sec" in others_df.columns else np.full(len(others_df), np.nan)
    o_rt_all = others_df["route_id"].astype(str).to_numpy(dtype=object) if "route_id" in others_df.columns else np.full(len(others_df), "", dtype=object)

    def _match_subset(m_idx: np.ndarray, o_idx: np.ndarray) -> None:
        if m_idx.size == 0 or o_idx.size == 0:
            return
        ots = o_ts_all[o_idx]
        order = np.argsort(ots)
        ots_s = ots[order]
        olat_s = o_lat_all[o_idx[order]]
        ort_s = o_rt_all[o_idx[order]]
        p_sub = proj[m_idx]
        pos = np.searchsorted(ots_s, p_sub, side="right") - 1
        ok = pos >= 0
        if ok.any():
            sel_m = m_idx[ok]
            sel_o = pos[ok]
            gap[sel_m] = p_sub[ok] - ots_s[sel_o]
            leader_lat[sel_m] = olat_s[sel_o]
            leader_route[sel_m] = ort_s[sel_o]

    if not has_track:
        _match_subset(np.arange(n), np.arange(len(others_df)))
        return gap, leader_lat, leader_route, False

    # Same-track matching: each populated track matches ONLY the same track; untracked rows match only untracked rows.
    tracks = {t for t in m_trk if t is not None}
    for trk in sorted(tracks):
        m_idx = np.where(m_trk == trk)[0]
        o_idx = np.where(o_trk == trk)[0]
        _match_subset(m_idx, o_idx)
    m_none = np.where(pd.isna(m_trk))[0]
    o_none = np.where(pd.isna(o_trk))[0]
    if m_none.size and o_none.size:
        _match_subset(m_none, o_none)
    return gap, leader_lat, leader_route, True


def stratified_aipw_effect(
    df: pd.DataFrame,
    treat_col: str = "conflict",
    outcome_col: str = "delta",
    cov_col: str | None = "same_route_gap_sec",
    block_col: str | None = "service_date",
    min_treated: int = 15,
    min_control: int = 15,
    alpha: float = 0.05,
) -> dict | None:
    """Doubly-robust Stratified AIPW-ATT (and AIPW-ATE) controlling for ``(hour, daytype)``
    and pre-treatment same-route gap ahead, with day-clustered influence-function SE/CI/p.

    Eliminates time-of-day congestion confounding where peak hours have both higher
    conflict probability and higher dwell losses even with zero true merge physics.
    """
    if df.empty or treat_col not in df.columns or outcome_col not in df.columns:
        return None
    d = df.copy()
    d["_y"] = pd.to_numeric(d[outcome_col], errors="coerce")
    d = d[np.isfinite(d["_y"])].copy()
    d["_t"] = d[treat_col].astype(bool)
    n_t_all = int(d["_t"].sum())
    n_c_all = int((~d["_t"]).sum())
    if n_t_all < min_treated or n_c_all < min_control:
        return None

    raw_diff = float(d.loc[d["_t"], "_y"].mean() - d.loc[~d["_t"], "_y"].mean())

    # Derive NY local hour & daytype if not already present
    if "hour" not in d.columns or "daytype" not in d.columns:
        if "arrival_ts" in d.columns:
            loc = pd.to_datetime(d["arrival_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ)
            if "hour" not in d.columns:
                d["hour"] = loc.dt.hour.astype(int)
            if "daytype" not in d.columns:
                d["daytype"] = np.where(loc.dt.dayofweek >= 5, "weekend", "weekday")
        else:
            if "hour" not in d.columns:
                d["hour"] = 0
            if "daytype" not in d.columns:
                d["daytype"] = "weekday"

    if "hour_band" not in d.columns:
        h = d["hour"].astype(int)
        d["hour_band"] = np.where(h.isin([7, 8, 9]), "am_peak",
                                  np.where(h.isin([16, 17, 18, 19]), "pm_peak",
                                           np.where((h >= 10) & (h < 16), "midday", "offpeak")))

    # Choose finest stratification with sufficient treated/control overlap
    strata_candidates = [("hour", "daytype"), ("hour",), ("hour_band", "daytype")]
    ov = None
    strata_used: tuple[str, ...] = ()
    min_ov_t = max(5, min(10, min_treated // 2))
    min_ov_c = max(5, min(10, min_control // 2))
    for cols in strata_candidates:
        if not all(c in d.columns for c in cols):
            continue
        key = d[list(cols)].astype(str).agg("|".join, axis=1)
        counts = pd.DataFrame({"k": key, "t": d["_t"].astype(int)}).groupby("k", sort=False)["t"].agg(["sum", "size"])
        counts["c"] = counts["size"] - counts["sum"]
        good_keys = set(counts[(counts["sum"] >= 2) & (counts["c"] >= 2)].index)
        sub = d.loc[key.isin(good_keys)].copy()
        if int(sub["_t"].sum()) >= min_ov_t and int((~sub["_t"]).sum()) >= min_ov_c:
            sub["_stratum"] = key.loc[sub.index]
            ov = sub
            strata_used = cols
            break
    if ov is None:
        return None  # Complete separation by hour/daytype: no causal overlap

    y = ov["_y"].to_numpy(dtype=float)
    t = ov["_t"].to_numpy(dtype=float)
    s_labels = ov["_stratum"].to_numpy(dtype=object)
    uniq_s, s_inv = np.unique(s_labels, return_inverse=True)
    n_ov = len(ov)
    n1 = float(t.sum())
    n0 = float(n_ov - n1)

    # Propensity scores e(S) = P(T=1 | S), clipped for positivity
    s_n = np.bincount(s_inv, minlength=len(uniq_s)).astype(float)
    s_t = np.bincount(s_inv, weights=t, minlength=len(uniq_s)).astype(float)
    s_c = s_n - s_t
    e_s = np.clip(s_t / np.maximum(s_n, 1.0), 0.05, 0.95)
    e = e_s[s_inv]

    # Outcome models mu_0(X, S) and mu_1(X, S) with stratum fixed effects + optional same-route gap slope
    y0_mean_s = np.bincount(s_inv, weights=(1.0 - t) * y, minlength=len(uniq_s)) / np.maximum(s_c, 1.0)
    y1_mean_s = np.bincount(s_inv, weights=t * y, minlength=len(uniq_s)) / np.maximum(s_t, 1.0)
    mu0 = y0_mean_s[s_inv].copy()
    mu1 = y1_mean_s[s_inv].copy()

    cov_used = False
    if cov_col and cov_col in ov.columns:
        x_raw = pd.to_numeric(ov[cov_col], errors="coerce").to_numpy(dtype=float)
        fin_x = np.isfinite(x_raw)
        if fin_x.sum() >= 10:
            x = np.clip(np.where(fin_x, x_raw, float(np.nanmedian(x_raw[fin_x]))), 0.0, 1800.0)
            x0_mean_s = np.bincount(s_inv, weights=(1.0 - t) * x, minlength=len(uniq_s)) / np.maximum(s_c, 1.0)
            x1_mean_s = np.bincount(s_inv, weights=t * x, minlength=len(uniq_s)) / np.maximum(s_t, 1.0)
            # Fit pooled within-stratum slope on controls (and treated) with tiny ridge stabilization
            dx0 = x - x0_mean_s[s_inv]
            m0 = (t == 0.0)
            denom0 = float(np.sum(dx0[m0] ** 2))
            if denom0 > 1e-6:
                ridge0 = 1e-3 * n0 * float(np.var(x[m0]) + 1.0)
                beta0 = float(np.sum(dx0[m0] * (y[m0] - y0_mean_s[s_inv[m0]])) / (denom0 + ridge0))
                mu0 = y0_mean_s[s_inv] + beta0 * dx0
                cov_used = True
            dx1 = x - x1_mean_s[s_inv]
            m1 = (t == 1.0)
            denom1 = float(np.sum(dx1[m1] ** 2))
            if denom1 > 1e-6:
                ridge1 = 1e-3 * n1 * float(np.var(x[m1]) + 1.0)
                beta1 = float(np.sum(dx1[m1] * (y[m1] - y1_mean_s[s_inv[m1]])) / (denom1 + ridge1))
                mu1 = y1_mean_s[s_inv] + beta1 * dx1

    # Doubly-robust AIPW-ATT estimator (Hajek-stabilized control odds weights)
    w0_raw = (1.0 - t) * (e / (1.0 - e))
    w0_sum = float(w0_raw.sum())
    w0 = w0_raw * (n1 / w0_sum) if w0_sum > 0 else w0_raw
    att = float(np.sum(t * (y - mu0)) / n1 - np.sum(w0 * (y - mu0)) / n1)

    # Also compute AIPW-ATE for diagnostic completeness
    psi_ate = (mu1 - mu0) + t * (y - mu1) / e - (1.0 - t) * (y - mu0) / (1.0 - e)
    ate = float(np.mean(psi_ate))

    # Asymptotically linear influence function for ATT (cluster-robust by service_date when >= 3 days)
    phi = (n_ov / n1) * (t * (y - mu0 - att) - w0 * (y - mu0))
    n_clusters = None
    if block_col and block_col in ov.columns:
        blk = ov[block_col].astype(str).to_numpy()
        uniq_b, b_inv = np.unique(blk, return_inverse=True)
        g = len(uniq_b)
        if g >= 3:
            u_g = np.bincount(b_inv, weights=phi, minlength=g)
            var_att = float((g / (g - 1.0)) * np.sum(u_g ** 2) / (n_ov ** 2))
            df_t = float(g - 1)
            n_clusters = int(g)
        else:
            var_att = float(np.var(phi, ddof=1) / n_ov) if n_ov > 1 else 0.0
            df_t = float(max(1, n_ov - 1))
    else:
        var_att = float(np.var(phi, ddof=1) / n_ov) if n_ov > 1 else 0.0
        df_t = float(max(1, n_ov - 1))

    se = float(np.sqrt(max(0.0, var_att)))
    t_crit = float(stats.t.ppf(1.0 - alpha / 2.0, df=df_t))
    ci_lo = float(att - t_crit * se)
    ci_hi = float(att + t_crit * se)
    if se > 0 and np.isfinite(se):
        p_val = float(2.0 * stats.t.sf(abs(att) / se, df=df_t))
    else:
        p_val = 1.0 if att == 0.0 else 0.0

    return {
        "extra_sec": att,
        "ate_sec": ate,
        "raw_extra_sec": raw_diff,
        "se": se,
        "ci_lo": ci_lo,
        "ci_hi": ci_hi,
        "p_value": p_val,
        "n_overlap": int(n_ov),
        "n_conflict": int(n1),
        "n_free": int(n0),
        "n_conflict_all": n_t_all,
        "n_free_all": n_c_all,
        "strata_used": list(strata_used),
        "n_strata": int(len(uniq_s)),
        "cov_controlled": cov_used,
        "n_clusters": n_clusters,
    }


def merge_lens(flagged: pd.DataFrame, upstream_matched: pd.DataFrame, route_id: str, upstream_stops: list[str],
               merge_stops: dict[str, list[str]], static: StaticGTFS | None, conflict_window_sec: int = 180,
               min_extra_sec: float = 45.0) -> list[Evidence]:
    """Do trains of ``route_id`` lose time at an interlining stop when another route's train
    is just ahead of where they *would* have arrived on the **same physical track**?

    Restricts conflict detection to same ``actual_track`` when track data is populated and
    estimates a doubly-robust stratified AIPW merge effect controlling for ``(hour, daytype)``
    and pre-treatment same-route headway gap so peak congestion does not masquerade as merge delay.
    """
    out: list[Evidence] = []
    if upstream_matched is None or upstream_matched.empty or flagged.empty or not upstream_stops:
        return out
    chain = list(reversed(upstream_stops))  # farthest -> nearest
    um = upstream_matched.dropna(subset=["sched_arrival_ts"]).copy()
    um["route_id"] = um["route_id"].astype(str)
    mine = um[um["route_id"] == str(route_id)]
    others = um[um["route_id"] != str(route_id)]
    if mine.empty or others.empty:
        return out
    tgt = flagged[flagged["route_id"].astype(str) == str(route_id)].drop_duplicates("trip_key").set_index("trip_key")
    shared = {s for stops in merge_stops.values() for s in stops}
    best = None
    for i, s in enumerate(chain):
        if s not in shared or i == 0:
            continue
        prev = chain[i - 1]
        at_s = mine[mine["stop_id"] == s].drop_duplicates("trip_key").set_index("trip_key")
        at_prev_df = mine[mine["stop_id"] == prev].drop_duplicates("trip_key").sort_values("arrival_ts").copy()
        if at_prev_df.empty:
            continue
        # Pre-treatment same-route gap ahead at previous stop (within service day)
        if "service_date" in at_prev_df.columns:
            at_prev_df["same_route_gap_sec"] = at_prev_df.groupby("service_date")["arrival_ts"].diff()
        else:
            at_prev_df["same_route_gap_sec"] = at_prev_df["arrival_ts"].diff()
        at_prev = at_prev_df.set_index("trip_key")[["lateness_sec", "same_route_gap_sec"]].rename(
            columns={"lateness_sec": "lat_prev"})
        j = at_s.join(at_prev, how="inner").dropna(subset=["lat_prev", "lateness_sec"])
        if len(j) < 40:
            continue
        j["projected"] = j["sched_arrival_ts"] + j["lat_prev"]
        oth_s = others[others["stop_id"] == s]
        if oth_s.empty:
            continue
        gap, _, leader_rt, track_filtered = match_same_track_leaders(j, oth_s, projected_col="projected")
        j["conflict"] = gap <= conflict_window_sec
        j["leader_route"] = leader_rt
        j["delta"] = j["lateness_sec"] - j["lat_prev"]
        loc = pd.to_datetime(j["arrival_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ)
        j["hour"] = loc.dt.hour.astype(int)
        j["daytype"] = np.where(loc.dt.dayofweek >= 5, "weekend", "weekday")
        if "service_date" not in j.columns:
            j["service_date"] = (loc - pd.Timedelta(hours=3)).dt.date

        eff = stratified_aipw_effect(j, treat_col="conflict", outcome_col="delta",
                                     cov_col="same_route_gap_sec", block_col="service_date")
        if eff is None:
            continue
        extra = eff["extra_sec"]
        p = eff["p_value"]
        if extra >= min_extra_sec and p < 0.05 and eff["ci_lo"] > 0 and (best is None or extra > best["extra"]):
            c = j[j["conflict"]]
            tgt_c = tgt.reindex(c.index)
            share = float(tgt_c["problem"].sum() / max(tgt["problem"].sum(), 1)) if "problem" in tgt else float("nan")
            lr_series = pd.Series([r for r in c["leader_route"] if r is not None and str(r)])
            leaders = lr_series.value_counts().to_dict() if not lr_series.empty else oth_s["route_id"].value_counts().to_dict()
            best = {
                "stop": s, "extra": extra, "raw_extra": eff["raw_extra_sec"], "ate": eff["ate_sec"],
                "ci_lo": eff["ci_lo"], "ci_hi": eff["ci_hi"], "p": p,
                "n_conflict": int(eff["n_conflict_all"]), "n_free": int(eff["n_free_all"]),
                "n_overlap": int(eff["n_overlap"]), "share": share, "leaders": leaders,
                "conflict_rate": float(len(c) / len(j)), "track_filtered": track_filtered,
                "strata_used": eff["strata_used"], "cov_controlled": eff["cov_controlled"],
            }
    if best:
        nm = static.stop_name(best["stop"]) if static else best["stop"]
        trk_note = " on the same track" if best["track_filtered"] else ""
        out.append(Evidence("merge", "interlining_merge", best["share"], float("nan"), 0.6,
                            f"[{route_id}] Trains that would arrive at {nm}{trk_note} within {conflict_window_sec}s behind a "
                            f"{'/'.join(map(str, best['leaders']))} train lose {best['extra']:.0f}s more there than others "
                            f"(stratified AIPW, p={best['p']:.3f}; {best['conflict_rate']:.0%} of trips affected); "
                            f"{best['share']:.0%} of problem arrivals at the target had such a conflict.",
                            {"merge_stop": best["stop"], "merge_stop_name": nm, "leader_routes": best["leaders"],
                             "extra_sec": best["extra"], "raw_extra_sec": best["raw_extra"], "ate_sec": best["ate"],
                             "ci_lo": best["ci_lo"], "ci_hi": best["ci_hi"], "p": best["p"],
                             "n_conflict": best["n_conflict"], "n_free": best["n_free"], "n_overlap": best["n_overlap"],
                             "track_filtered": best["track_filtered"], "stratified": True,
                             "strata_used": best["strata_used"], "cov_controlled": best["cov_controlled"]}))
    return out


def terminal_lens(flagged: pd.DataFrame, terminal_matched: pd.DataFrame | None, terminal_stop: str | None,
                  static: StaticGTFS | None, defaults: config.AnalysisDefaults = config.DEFAULTS,
                  route_label: str = "") -> list[Evidence]:
    out: list[Evidence] = []
    late = flagged[flagged["is_late"]]
    if len(late) < MIN_LATE or terminal_matched is None or terminal_matched.empty or not terminal_stop:
        return out
    t = terminal_matched[terminal_matched["stop_id"] == terminal_stop].set_index("trip_key")["lateness_sec"]
    l = late["trip_key"].map(t).dropna()
    if len(l) < MIN_LATE:
        return out
    share = float((l >= defaults.late_threshold_sec * 0.6).mean())
    nm = static.stop_name(terminal_stop) if static else terminal_stop
    rl = f"[{route_label}] " if route_label else ""
    if share >= 0.4:
        out.append(Evidence("terminal", "terminal_dispatch", share, float("nan"), 0.6,
                            f"{rl}{share:.0%} of late trains were already late leaving {nm}: crew/rolling-stock availability or terminal dispatch.",
                            {"route": route_label, "n": int(len(l)), "terminal": terminal_stop}))
    return out


def service_delivered_lens(profile: pd.DataFrame) -> list[Evidence]:
    out: list[Evidence] = []
    if profile.empty or profile["n_sched"].isna().all():
        return out
    p = profile.dropna(subset=["service_delivered"])
    p = p[p["n_actual"] >= 4]
    prob_buckets = p[p["problem_share"] > 0]
    if len(prob_buckets) < 3:
        return out
    missing = prob_buckets["service_delivered"] < 0.9
    share = float(missing.mean())
    overall = float(p["service_delivered"].mean())
    if share >= 0.3 and overall < 0.97:
        out.append(Evidence("service_delivered", "missing_service", share, float("nan"), 0.7,
                            f"{share:.0%} of hours with problems ran fewer than 90% of scheduled trains "
                            f"(overall service delivered {overall:.0%}): cancellations or missing trips are creating gaps.",
                            {"service_delivered_overall": overall, "hours_below_90pct": int(missing.sum())}))
    return out


MTA_CATEGORY_MAP = {
    # Current Open Data reporting categories (Trains Delayed / Delay-Causing Incidents)
    "police & medical": "police_medical", "operating conditions": "operating_conditions",
    "external factors": "external_environment", "infrastructure & equipment": "infrastructure",
    "crew availability": "crew", "planned row work": "planned_work",
    # Older / more detailed category names
    "signals": "signal", "track": "track", "subway car": "rolling_stock", "rolling stock": "rolling_stock",
    "persons on trackbed/police/medical": "police_medical", "police": "police_medical", "medical": "police_medical",
    "planned row work": "planned_work", "planned work": "planned_work", "infrastructure & equipment": "infrastructure",
    "infrastructure and equipment": "infrastructure", "operating environment": "external_environment",
    "crew availability": "crew", "external factors": "external_environment", "other": "unknown",
    "capacity": "peak_capacity_dwell", "service delivery": "peak_capacity_dwell", "unruly customer": "police_medical",
    "weather": "weather", "stations & structure": "infrastructure",
}


def map_mta_category(cat: str | None) -> str:
    c = (cat or "").strip().lower()
    for k in sorted(MTA_CATEGORY_MAP, key=len, reverse=True):  # most specific label first
        if k in c:
            return MTA_CATEGORY_MAP[k]
    return "unknown" if not c else c.replace(" ", "_")


def incidents_lens(incidents: pd.DataFrame | None, lines: list[str], months: list[pd.Timestamp] | None = None) -> list[Evidence]:
    """Over-index the line's delay/incident category mix against all lines (Open Data)."""
    out: list[Evidence] = []
    if incidents is None or incidents.empty:
        return out
    df = incidents.copy()
    count_col = "delays" if "delays" in df else ("incidents" if "incidents" in df else "count")
    cat_col = "reporting_category" if "reporting_category" in df else "category"
    if cat_col not in df:
        return out
    if months:
        df = df[pd.to_datetime(df["month"]).isin(months)]
    if df.empty:
        return out
    df["line_norm"] = df["line"].astype(str).str.upper().str.strip()
    wanted = {l.upper() for l in lines}
    line_df = df[df["line_norm"].isin(wanted)]
    if line_df.empty:
        return out
    line_mix = line_df.groupby(cat_col)[count_col].sum()
    sys_mix = df.groupby(cat_col)[count_col].sum()
    line_share = line_mix / line_mix.sum()
    sys_share = sys_mix / sys_mix.sum()
    tbl = pd.DataFrame({"line_share": line_share, "system_share": sys_share.reindex(line_share.index)}).fillna(0)
    tbl["over_index"] = tbl["line_share"] / tbl["system_share"].replace(0, np.nan)
    tbl = tbl.sort_values("line_share", ascending=False)
    for cat, row in tbl.head(3).iterrows():
        if row["line_share"] < 0.08:
            continue
        cause = map_mta_category(cat)
        oi = row["over_index"] if np.isfinite(row["over_index"]) else 1.0
        conf = 0.45 if oi >= 1.2 else 0.2
        out.append(Evidence("incidents", cause, float(row["line_share"]), float(oi), conf,
                            f"MTA reports '{cat}' as {row['line_share']:.0%} of delays on line(s) {', '.join(lines)} "
                            f"({oi:.1f}x the system share) in the analysed months.",
                            {"category": cat, "table": tbl.reset_index().rename(columns={cat_col: "category"})}))
    return out


WEATHER_VARS = {"precip_mm": "rain", "snow_cm": "snow", "wind_max_kmh": "wind", "temp_max_c": "heat"}


def weather_lens(profile: pd.DataFrame, weather_daily: pd.DataFrame | None,
                 defaults: config.AnalysisDefaults = config.DEFAULTS) -> list[Evidence]:
    out: list[Evidence] = []
    if weather_daily is None or weather_daily.empty or profile.empty:
        return out
    daily = tr.daily_series(profile, "problem_share").rename("problem_rate").reset_index()
    daily.columns = ["date", "problem_rate"]
    w = weather_daily.copy()
    w["date"] = pd.to_datetime(w["date"]).dt.date
    daily["date"] = pd.to_datetime(daily["date"]).dt.date
    j = daily.merge(w, on="date", how="inner")
    if len(j) < 10 or j["problem_rate"].sum() == 0:
        return out
    best = None
    for col, label in WEATHER_VARS.items():
        if col not in j or j[col].nunique() < 3:
            continue
        rho, p = stats.spearmanr(j["problem_rate"], j[col])
        # Only positive associations are physically plausible for these variables.
        if np.isfinite(rho) and rho > 0 and (best is None or rho > best[1]):
            best = (label, float(rho), float(p))
    adverse = j["adverse_hours"] > 0 if "adverse_hours" in j else pd.Series(False, index=j.index)
    lift = _lift(j.loc[adverse, "problem_rate"].mean(), j.loc[~adverse, "problem_rate"].mean()) if adverse.any() and (~adverse).any() else float("nan")
    share = float(j.loc[adverse, "problem_rate"].sum() / max(j["problem_rate"].sum(), 1e-9)) if adverse.any() else 0.0
    if best and best[1] >= max(0.4, defaults.weather_correlation_threshold) and best[2] < 0.05:
        out.append(Evidence("weather", "weather", share, _finite_lift(lift), 0.5,
                            f"Daily problem rate rises with {best[0]} (Spearman rho={best[1]:.2f}, p={best[2]:.3f}); "
                            f"adverse-weather days have {lift:.1f}x the problem rate.",
                            {"variable": best[0], "rho": best[1], "p": best[2], "adverse_days": int(adverse.sum())}))
    elif np.isfinite(lift) and lift >= 1.5 and adverse.sum() >= 3 and share >= 0.25:
        out.append(Evidence("weather", "weather", share, lift, 0.4,
                            f"Adverse-weather days have {lift:.1f}x the problem rate ({int(adverse.sum())} adverse days).",
                            {"adverse_days": int(adverse.sum())}))
    return out


def prediction_volatility_lens(flagged: pd.DataFrame) -> list[Evidence]:
    out: list[Evidence] = []
    if flagged.empty or "pred_drift_sec" not in flagged or flagged["pred_drift_sec"].isna().all():
        return out
    prob = flagged["problem"]
    if prob.sum() < MIN_PROBLEMS or (~prob).sum() < MIN_PROBLEMS:
        return out
    d_p = flagged.loc[prob, "pred_drift_sec"].abs().mean()
    d_n = flagged.loc[~prob, "pred_drift_sec"].abs().mean()
    lift = _lift(d_p, d_n)
    if np.isfinite(lift) and lift >= 1.5 and d_p >= 60:
        out.append(Evidence("prediction_volatility", "operational_holds", float("nan"), lift, 0.3,
                            f"ETAs for problem arrivals drifted {d_p:.0f}s on average vs {d_n:.0f}s otherwise ({lift:.1f}x): "
                            f"trains are being held or re-dispatched upstream.",
                            {"drift_problem_sec": d_p, "drift_other_sec": d_n}))
    return out


# --------------------------------------------------------------------------- #
# Ranking
# --------------------------------------------------------------------------- #
def rank_causes(evidences: list[Evidence], kind: str = "cause") -> list[dict]:
    """Aggregate evidence per cause (or per location finding) into a ranked list with a 0-1 support score."""
    buckets: dict[str, list[Evidence]] = {}
    for e in evidences:
        if e.kind != kind:
            continue
        buckets.setdefault(e.cause, []).append(e)
    ranked = []
    for cause, evs in buckets.items():
        score = 0.0
        for e in evs:
            share = e.share_explained if np.isfinite(e.share_explained) else 0.3
            lift = min(_finite_lift(e.lift), 3.0) / 1.5 if (np.isfinite(e.lift) and e.lens in LIFT_LENSES) else 1.0
            score += share * e.confidence * lift
        ranked.append({"cause": cause, "score": round(float(min(score, 1.0)), 3), "lenses": sorted({e.lens for e in evs}),
                       "evidence": [e.summary for e in evs]})
    ranked.sort(key=lambda r: -r["score"])
    return ranked
