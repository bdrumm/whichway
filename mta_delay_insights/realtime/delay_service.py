"""Score the delay alerts in the feed right now against the lifecycle model: when each was posted and where, how
likely it is to be gone soon, and whether the feed still bears it out (see analysis/delay_lifecycle.py and
docs/delay_model_report.md).

    assess_alerts(alerts_now, model, now, feed={"F": {"lateness_sec": 240, "n_trains": 9, "n_held": 1}, ...})

`feed` is what the boards say per route at `now`: the median lateness of its trains in service and how many are
held or overdue. Without it the score rests on the curves alone.
"""
from __future__ import annotations

from datetime import datetime
import time

import numpy as np
import pandas as pd

from ..analysis import phases as ph
from ..analysis.delay_lifecycle import extract_direction, extract_station
from ..analysis.survival_hazard import (
    alert_covariates_from_record,
    is_valid_hazard_payload,
    score_logistic_hazard,
)
from ..sources.alerts import alert_kind, classify_cause
from ..sources.gtfs_static import NY_TZ

NORMAL_LATENESS_SEC = 120.0      # a line whose trains run within two minutes of the timetable reads as normal
MIN_GROUP_N = 8
CAUSE_WORDS = {
    "rolling_stock": "a train problem", "signal": "signal problems", "switch": "a switch problem", "track": "track work or a track condition",
    "medical": "a medical call", "police": "police activity", "person_on_track": "a person on the track", "fire_smoke": "fire or smoke",
    "power": "a power problem", "obstruction": "an obstruction", "water_weather": "weather", "crowding_dwell": "crowding",
    "crew": "crew availability", "reduced_service": "reduced service", "planned_work": "work on the line", "investigation": "an investigation",
    "unknown": "an unstated cause",
}


def _interp(curve: list[float], grid_start: float, step: float, t: float) -> float:
    """S(t) from a grid curve, linearly between points, held at the ends."""
    if not curve:
        return 1.0
    x = (t - grid_start) / step
    if x <= 0:
        return float(curve[0])
    if x >= len(curve) - 1:
        return float(curve[-1])
    i = int(x)
    f = x - i
    return float(curve[i] * (1 - f) + curve[i + 1] * f)


def _pick(model: dict, routes: list[str], cause: str, relative: bool) -> tuple[list[float], float, str]:
    """The most specific curve with enough behind it: route×cause, cause, route, all. Returns (curve, grid start, name)."""
    L = model.get("lifetime", {})
    step = float(model.get("grid_min", 10))
    if relative:
        R = L.get("relative", {})
        start = float(R.get("grid_start", -120))
        for r in routes:
            g = R.get("by_route", {}).get(r)
            cg = R.get("by_cause", {}).get(cause)
            if cg and cg.get("n", 0) >= MIN_GROUP_N:
                return cg["survival"], start, f"cause {cause}"
            if g and g.get("n", 0) >= MIN_GROUP_N:
                return g["survival"], start, f"line {r}"
        cg = R.get("by_cause", {}).get(cause)
        if cg and cg.get("n", 0) >= MIN_GROUP_N:
            return cg["survival"], start, f"cause {cause}"
        return R.get("all", {}).get("survival", []), start, "all alerts"
    for r in routes:
        g = L.get("by_route_cause", {}).get(f"{r}|{cause}")
        if g and g.get("n", 0) >= MIN_GROUP_N:
            return g["survival"], 0.0, f"line {r}, {cause}"
    g = L.get("by_cause", {}).get(cause)
    if g and g.get("n", 0) >= MIN_GROUP_N:
        return g["survival"], 0.0, f"cause {cause}"
    for r in routes:
        g = L.get("by_route", {}).get(r)
        if g and g.get("n", 0) >= MIN_GROUP_N:
            return g["survival"], 0.0, f"line {r}"
    return L.get("all", {}).get("survival", []), 0.0, "all alerts"


def clear_probabilities(curve: list[float], grid_start: float, step: float, t: float, horizons=(15, 30, 60)) -> tuple[dict, float]:
    """P(gone within h | still posted at t) for each horizon, and the expected remaining minutes (capped at the grid)."""
    s0 = max(_interp(curve, grid_start, step, t), 0.02)
    probs = {h: float(max(0.0, min(1.0, 1 - _interp(curve, grid_start, step, t + h) / s0))) for h in horizons}
    end = grid_start + step * (len(curve) - 1)
    ts = np.arange(t, end + 1e-9, 1.0)
    if ts.size < 2:
        return probs, 0.0
    cond = np.array([_interp(curve, grid_start, step, x) / s0 for x in ts])
    expected = float(np.trapezoid(np.minimum(cond, 1.0), ts)) if hasattr(np, "trapezoid") else float(np.trapz(np.minimum(cond, 1.0), ts))
    return probs, expected


PHASE_WORDS = {"starting": "starting", "in effect": "in effect", "waning": "waning", "stale": "stale", "unconfirmed": "no sign in the feed"}


def _phase_params(model: dict) -> tuple[float, float, float, float]:
    """start_min, never_min, margin_sec, stale_min from the calibrated phases, else the module defaults."""
    phm = model.get("phases") or {}
    ev = phm.get("evidence") or {}
    return (float(ev.get("start_min") or ph.DEFAULT_START_MIN), float(ev.get("never_min") or ph.DEFAULT_NEVER_MIN),
            float(phm.get("margin_sec") or ph.MARGIN_SEC), float(phm.get("stale_min") or ph.STALE_BINS * ph.BIN_MIN))


def _phase_gone(model: dict, phase: str, cause: str, h: int = 30, min_n: int = 8) -> float | None:
    """P(gone within h min) for alerts in this phase, by cause where the record is deep enough, else overall."""
    phm = model.get("phases") or {}
    overall = ((phm.get("by_phase") or {}).get(phase) or {}).get(f"p_gone_{h}")
    row = ((phm.get("by_cause") or {}).get(cause) or {}).get("phases", {}).get(phase)
    if row and row.get(f"n_gone_{h}", 0) >= min_n and row.get(f"p_gone_{h}") is not None and overall is not None:
        n = float(row[f"n_gone_{h}"])
        return float((n * row[f"p_gone_{h}"] + 10 * overall) / (n + 10))      # the cause's own rate, shrunk toward all alerts
    return None if overall is None else float(overall)


def interpret(phase: str, age_min: float, excess_sec: float | None, peak_sec: float, recovered_min: float | None, seen: bool,
              p_gone_30: float | None, never_min: float, where: str = "", expected_remaining_min: float | None = None) -> str:
    """One line for a rider: the phase and what in the feed says so."""
    gone = f"{p_gone_30:.0%} of such alerts gone within 30 min" if p_gone_30 is not None else None
    at = f" {where}" if where else ""
    if phase == "in effect":
        bits = [f"trains {max(excess_sec or 0, 0) / 60:.0f} min late{at}, {age_min:.0f} min in"]
        if expected_remaining_min is not None:
            bits.append(f"typically {expected_remaining_min:.0f} min to go")
    elif phase == "waning":
        if excess_sec is not None and excess_sec >= 0.5 * ph.MARGIN_SEC and peak_sec > 0 and excess_sec < peak_sec:
            bits = [f"delay down to {excess_sec / 60:.0f} min from {peak_sec / 60:.0f}{at}"]
        elif recovered_min is not None:
            bits = [f"trains back to normal{at} {recovered_min:.0f} min ago" if recovered_min >= 1 else f"trains just back to normal{at}"]
        else:
            bits = [f"trains back to normal{at}"]
        if gone:
            bits.append(gone)
    elif phase == "stale":
        if seen and recovered_min is not None:
            bits = [f"trains normal{at} for {recovered_min:.0f} min after a {peak_sec / 60:.0f} min delay"]
        elif seen:
            bits = [f"trains normal{at} again"]
        else:
            bits = [f"posted {age_min / 60:.0f} h ago with nothing in the feed{at} since"]
        if gone:
            bits.append(gone)
    elif phase == "starting":
        bits = [f"posted {age_min:.0f} min ago, nothing in the feed{at} yet; alerts that register do so within {never_min:.0f} min"]
    else:  # unconfirmed
        bits = [f"nothing in the feed{at} {age_min:.0f} min after posting"]
        if gone:
            bits.append(gone)
    return f"{PHASE_WORDS.get(phase, phase)} · " + " · ".join(bits)


def assess_alert(a: dict, model: dict, now: float, feed: dict | None = None, history: dict | None = None,
                 *, concurrent_alerts: float = 0.0, weather: dict | None = None) -> dict:
    routes = [str(r) for r in (a.get("routes") or [])]
    header = a.get("header") or ""
    cause = a.get("cause_category") or classify_cause(header)
    created = float(a.get("created_at") or a.get("active_start") or now)
    age = max(0.0, (now - created) / 60.0)
    stated_end = a.get("active_end")
    stated_end = float(stated_end) if stated_end is not None and not (isinstance(stated_end, float) and np.isnan(stated_end)) and float(stated_end) > created else None
    step = float(model.get("grid_min", 10))
    hazard_payload = model.get("hazard_model")
    use_hazard = is_valid_hazard_payload(hazard_payload)

    if stated_end is not None:
        rel = (now - stated_end) / 60.0
        curve, start, basis = _pick(model, routes, cause, relative=True)
        if curve:
            probs, expected = clear_probabilities(curve, start, step, rel)
        elif use_hazard:
            covs = alert_covariates_from_record(a, created, cause=cause, concurrent_alerts=concurrent_alerts, weather=weather)
            sc = score_logistic_hazard(hazard_payload, covs, elapsed_sec=age * 60.0, horizons_sec=(900.0, 1800.0, 3600.0))
            probs = {15: sc["p_clear_900s"], 30: sc["p_clear_1800s"], 60: sc["p_clear_3600s"]}
            expected = sc["expected_remaining_sec"] / 60.0
            basis = f"hazard ({cause})"
        else:
            probs, expected = clear_probabilities(curve, start, step, rel)
    elif use_hazard:
        covs = alert_covariates_from_record(a, created, cause=cause, concurrent_alerts=concurrent_alerts, weather=weather)
        sc = score_logistic_hazard(hazard_payload, covs, elapsed_sec=age * 60.0, horizons_sec=(900.0, 1800.0, 3600.0))
        probs = {15: sc["p_clear_900s"], 30: sc["p_clear_1800s"], 60: sc["p_clear_3600s"]}
        expected = sc["expected_remaining_sec"] / 60.0
        basis = f"hazard ({cause})"
    else:
        curve, start, basis = _pick(model, routes, cause, relative=False)
        probs, expected = clear_probabilities(curve, start, step, age)

    # the feed now, on the alert's lines: worst/max route severity so one delayed route is not diluted by normal siblings
    late = held = n = 0.0
    seen = False
    if feed:
        vals = [feed[r] for r in routes if r in feed]
        if vals:
            seen = True
            n = sum(float(v.get("n_trains", 0)) for v in vals)
            held = sum(float(v.get("n_held", 0)) for v in vals)
            active_vals = [v for v in vals if float(v.get("n_trains", 0)) > 0] or vals
            late = float(max(float(v.get("lateness_sec", 0)) for v in active_vals))
    feed_normal = seen and n >= 2 and late < NORMAL_LATENESS_SEC and held == 0
    feed_active = seen and (late >= NORMAL_LATENESS_SEC or held > 0)

    stale_tab = model.get("stale", {})
    gone_after_recovery = (stale_tab.get("by_cause", {}).get(cause) or stale_tab.get("all") or {}).get("share_removed_within_30")
    # the chance the alert is stale now: the feed looks normal and alerts like it are usually gone soon after that
    if feed_normal:
        stale = max(probs[30], gone_after_recovery or 0.0) if age >= 10 else probs[30]
    elif feed_active:
        stale = min(probs[30], 0.25)
    else:
        stale = probs[30]
    if age < 10:
        status = "fresh"
    elif feed_active:
        status = "active"
    elif age >= 240 and feed_normal:
        status = "standing"
    elif stale >= 0.5:
        status = "likely stale"
    else:
        status = "aging"

    station = extract_station(header)
    direction = extract_direction(header, routes)
    where = (station + " · " if station else "") + "/".join(routes) + {"N": " uptown", "S": " downtown", "both": " both ways", "unknown": ""}[direction]

    # the phase: from the alert's trajectory in the store (the server), else from the feed's reading now alone
    start_min, never_min, margin, stale_min = _phase_params(model)
    if history and history.get("phase"):
        phase = str(history["phase"])
        excess_now = history.get("excess_now_sec")
        peak = float(history.get("peak_excess_sec") or 0.0)
        recovered_min = history.get("recovered_min")
        h_seen = bool(history.get("seen"))
        local = bool(history.get("local"))
        # the boards are fresher than the store's bins: trains late near the station now is in effect whatever the bins said
        if feed_active and phase in ("stale", "unconfirmed", "starting"):
            phase, excess_now, peak = "in effect", max(late, excess_now or 0.0), max(peak, late)
            h_seen = True
    else:
        excess_now = late if seen and n >= 2 else None
        h_seen = feed_active
        peak = late if feed_active else 0.0
        recovered_min = None
        local = False
        phase = ph.phase_now(age, excess_now, h_seen, peak, recovered_min, start_min, never_min, margin, stale_min=stale_min)
    if age >= 240 and phase in ("unconfirmed", "starting"):
        phase = "stale"       # a notice standing for hours with nothing in the feed is boilerplate, not a delay
    p_gone_30 = _phase_gone(model, phase, cause, 30)
    if p_gone_30 is None:
        p_gone_30 = float(probs[30])
    # the chip: active while the alert is starting, in effect or waning; stale once the feed has read normal for a
    # while after the delay, or never showed it in the time alerts that register take to (the calibration: alerts in
    # either state end at much the same rate, 37-46% gone within 30 min, against 30% in effect)
    is_active = phase in ("starting", "in effect", "waning")
    near = (f"near {station}" if station and local else "on the " + "/".join(routes))
    interpretation = interpret(phase, age, excess_now, peak, recovered_min, h_seen, p_gone_30, never_min, near,
                               expected if phase == "in effect" else None)
    posted = datetime.fromtimestamp(created, NY_TZ).strftime("%-H:%M")
    bits = [f"{CAUSE_WORDS.get(cause, cause)} on the {'/'.join(routes)}" + (f" at {station}" if station else ""),
            f"posted {posted} ({age:.0f} min ago)"]
    if stated_end is not None:
        bits.append(f"MTA's end {datetime.fromtimestamp(stated_end, NY_TZ).strftime('%-H:%M')}" + (" passed" if now > stated_end else ""))
    bits.append(f"{probs[30]:.0%} gone within 30 min")
    if seen:
        bits.append("trains at normal spacing now" if late < NORMAL_LATENESS_SEC else f"gaps {late / 60:.0f} min over the timetable's" + (f", {int(held)} held" if held else ""))
    return {
        "alert_id": a.get("alert_id"), "routes": routes, "cause": cause, "kind": alert_kind(a.get("alert_type"), header),
        "station": station, "direction": direction, "where": where, "posted_ts": created, "age_min": round(age, 1),
        "stated_end_ts": stated_end, "p_clear_15": round(probs[15], 3), "p_clear_30": round(probs[30], 3), "p_clear_60": round(probs[60], 3),
        "expected_remaining_min": round(expected, 1), "basis": basis,
        "feed": {"seen": seen, "lateness_sec": round(late), "n_trains": int(n), "n_held": int(held)},
        "stale_score": round(float(stale), 3), "status": status, "text": " · ".join(bits) + f" → {status}",
        "phase": phase, "active": bool(is_active), "priority": ph.PRIORITY.get(phase, 9), "p_gone_30_phase": round(float(p_gone_30), 3),
        "interpretation": interpretation,
        "trajectory": {"excess_now_sec": None if excess_now is None else round(float(excess_now)), "peak_excess_sec": round(float(peak)),
                       "recovered_min": None if recovered_min is None else round(float(recovered_min), 1), "seen": bool(h_seen),
                       "local": bool(local), "bins": (history or {}).get("bins") or []},
    }


def assess_alerts(alerts_now: pd.DataFrame | list[dict], model: dict, now: float | None = None, feed: dict | None = None,
                  histories: dict | None = None) -> list[dict]:
    """Every live unplanned delay alert assessed, in the order a rider should read them: in effect, starting, waning,
    unconfirmed, stale; within a phase the later trains first. `histories`: alert_id -> summarize_trajectory()."""
    now = now or time.time()
    rows = alerts_now.to_dict(orient="records") if isinstance(alerts_now, pd.DataFrame) else list(alerts_now)
    eligible = []
    for a in rows:
        if alert_kind(a.get("alert_type"), a.get("header") or "") != "delay":
            continue
        if "delay" not in str(a.get("alert_type") or "").lower():
            continue
        if set(str(r) for r in (a.get("routes") or [])) <= {"SI"}:
            continue
        eligible.append(a)
    conc = float(max(0, len(eligible) - 1))
    out = [
        assess_alert(a, model, now, feed, (histories or {}).get(a.get("alert_id")), concurrent_alerts=conc)
        for a in eligible
    ]
    out.sort(key=lambda x: (x["priority"], -(x["trajectory"].get("excess_now_sec") or 0), x["age_min"]))
    return out


def alert_histories(store, static, lines: dict, alerts_now: list[dict], model: dict, now: float, reach: int = 3) -> dict:
    """Each live delay alert's trajectory from the store's arrivals since an hour before it was posted, summarized
    for assess_alert: the phase by the calibrated rules, the excess now, the peak and the recovery."""
    from ..analysis.schedule_match import match_arrivals
    start_min, never_min, _, _ = _phase_params(model)
    out: dict = {}
    for a in alerts_now:
        routes = [str(r) for r in (a.get("routes") or [])]
        header = a.get("header") or ""
        if not routes or alert_kind(a.get("alert_type"), header) != "delay" or "delay" not in str(a.get("alert_type") or "").lower():
            continue
        created = float(a.get("created_at") or a.get("active_start") or now)
        try:
            arr = store.arrivals(None, created - ph.PRE_MIN * 60, now + 1, route_ids=routes)
            if arr is None or arr.empty:
                continue
            m = match_arrivals(arr, static)
            bins = ph.signal_bins(m, str((model.get("phases") or {}).get("signal") or "lateness"), ph.BIN_MIN, static=static)
            stops = ph.station_stops(extract_station(header), routes, extract_direction(header, routes), lines or {}, reach)
            t = ph.trajectory(bins, created, now, routes, stops or None)
            if t.empty:
                continue
            t.attrs["local"] = bool(stops)
            out[a.get("alert_id")] = ph.summarize_trajectory(t, now, start_min, never_min)
        except Exception as exc:  # one alert's history must not block the rest
            out[a.get("alert_id")] = {"phase": None, "error": str(exc)[:120]}
    return out


def prewarnings(matched_recent: pd.DataFrame, alerts_now: pd.DataFrame | list[dict], model: dict, now: float | None = None,
                stop_name=None, hold_sec: float = 2 * 300) -> list[dict]:
    """Slowdowns holding right now (analysis/prewarn.py's episodes over the last hour of schedule-matched arrivals),
    each with where it is, since when, what the trains lost, whether a delay alert already covers the line, and the
    share of such slowdowns an alert naming a nearby station followed within 30 and 60 minutes, with its lift over
    chance. The pre-warning for a line with no alert: a slowdown notice first, with the alert clause in the text
    only where the record shows a real lift."""
    from ..analysis import prewarn as pw
    now = now or time.time()
    pwm = model.get("prewarn") or {}
    if matched_recent is None or matched_recent.empty or not pwm.get("all"):
        return []
    losses = pw.segment_losses(matched_recent)
    eps = pw.slowdown_episodes(losses)
    if eps.empty:
        return []
    eps = eps[eps["end_ts"] >= now - hold_sec]
    rows = alerts_now.to_dict(orient="records") if isinstance(alerts_now, pd.DataFrame) else list(alerts_now or [])
    alerted = set()
    for a in rows:
        if alert_kind(a.get("alert_type"), a.get("header") or "") == "delay" and "delay" in str(a.get("alert_type") or "").lower():
            alerted |= {str(r) for r in (a.get("routes") or [])}
    name = stop_name or (lambda s: s)
    out = []
    for e in eps.itertuples(index=False):
        route = str(e.route_id)
        p30, p60, lift, basis = pw.score_slowdown(pwm, route, float(e.peak_loss_sec), int(e.peak_n_slow), e.band)
        covered = route in alerted
        since = max(0.0, (now - e.onset_ts) / 60)
        where = f"{name(e.from_stop)} → {name(e.to_stop)}"
        way = {"N": "uptown", "S": "downtown"}.get(e.direction, "")
        text = (f"{route} {way}: {e.peak_n_slow} of {e.peak_n} trains lost {e.peak_loss_sec / 60:.1f} min between {where} over the last 20 min, "
                f"since {datetime.fromtimestamp(float(e.onset_ts), NY_TZ).strftime('%-H:%M')}")
        if covered:
            text += " · a delay alert is already posted"
        else:
            text += " · no alert yet"
            if lift >= 1.5 and p30 >= 0.04:
                text += f" · an alert nearby follows {p30:.0%} of such slowdowns within 30 min, {lift:.0f}× the usual"
        out.append({"route": route, "direction": e.direction, "from_stop": e.from_stop, "to_stop": e.to_stop, "where": where,
                    "onset_ts": float(e.onset_ts), "since_min": round(since, 1), "loss_sec": round(float(e.peak_loss_sec)), "n_slow": int(e.peak_n_slow),
                    "n_trains": int(e.peak_n), "alerted": covered, "p_alert_30": round(p30, 3), "p_alert_60": round(p60, 3), "lift_30": round(lift, 2),
                    "basis": basis, "text": text})
    out.sort(key=lambda x: (x["alerted"], -x["loss_sec"] * x["n_slow"]))
    return out


def feed_from_routes(routes: list[dict]) -> dict:
    """`feed` for assess_alerts from the live snapshot's per-route summaries (realtime.status.route_status): both
    directions of a route pooled, the median practical lateness (the gap over the scheduled headway; the timetable's
    median where no gap was measured) weighted by trains, held and stalled counted together. A line-wide worst gap
    reads 2-6 min on an ordinary afternoon (Oct 12), too noisy to call a delay; one big gap shows in the store's bins."""
    per: dict[str, dict] = {}
    for r in routes or []:
        route = str(r.get("route_id") or "")
        n = int(r.get("trains") or 0)
        # the trains' median practical lateness (the gap over the scheduled headway: a line slid evenly off its timetable
        # reads normal), else the timetable's median when no gap was measured
        late = r.get("median_practical_sec") if r.get("median_practical_sec") is not None else r.get("median_lateness_sec")
        pos = r.get("positions") or {}
        d = per.setdefault(route, {"late_w": 0.0, "w": 0, "n_trains": 0, "n_held": 0})
        if late is not None and n > 0:
            d["late_w"] += float(late) * n
            d["w"] += n
        d["n_trains"] += n
        d["n_held"] += int(pos.get("holding") or 0) + int(pos.get("stalled") or 0)
    return {r: {"lateness_sec": d["late_w"] / d["w"] if d["w"] else 0.0, "n_trains": d["n_trains"], "n_held": d["n_held"]} for r, d in per.items()}


def feed_from_boards(boards: dict) -> dict:
    """`feed` for assess_alerts from the live boards (realtime.status / build_live): per route, the median effective
    lateness of trains in service (the median practical lateness: the gap over the scheduled headway; the median
    timetable lateness when no train has one) and the held or overdue count."""
    per: dict[str, dict] = {}
    for key, b in (boards or {}).items():
        route = str(b.get("route") or key.split("_")[0])
        trains = b.get("trains") or []
        live = [t for t in trains if t.get("started", True)]
        lat = [float(t.get("effective_lateness_sec") or t.get("lateness_sec") or 0) for t in live]
        prac = [float(t["practical_lateness_sec"]) for t in live if t.get("practical_lateness_sec") is not None]
        held = sum(1 for t in trains if (t.get("position") or {}).get("holding") or (t.get("position") or {}).get("stalled"))
        d = per.setdefault(route, {"lateness": [], "practical": [], "n_trains": 0, "n_held": 0})
        d["lateness"].extend(lat)
        d["practical"].extend(prac)
        d["n_trains"] += len(lat)
        d["n_held"] += held
    return {r: {"lateness_sec": float(np.median(d["practical"])) if d["practical"] else (float(np.median(d["lateness"])) if d["lateness"] else 0.0),
                "n_trains": d["n_trains"], "n_held": d["n_held"]}
            for r, d in per.items()}
