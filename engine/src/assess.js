// alerts.json from the alert rows the engine keeps: a port of pipeline/build_site.py current_alerts and
// mta_delay_insights/realtime/delay_service.py (assess_alert, assess_alerts, feed_from_routes) with
// analysis/phases.py phase_now and analysis/delay_lifecycle.py extract_station / extract_direction, over rows in
// the store's shape (alerts.js alertsFrame + AlertBook.storeRow) and the live snapshot's per-route summaries.
//
// The Worker has no store of schedule-matched arrivals, so no alert has a trajectory (delay_service.alert_histories):
// the phase comes from phase_now on the boards' reading now alone. That means "in effect" when the alert's lines
// read late now, "waning" only while a train is held on a line that otherwise reads normal, "starting" or
// "unconfirmed" by age when nothing shows, and "stale" only once a notice has stood four hours with nothing in the
// feed; the bins are always empty and peak_excess_sec is the reading now. The phone reads only alert_id,
// assessment.{phase, active, interpretation, trajectory.*} and generated_at (Core/DelayModel.swift).

import { alertKind, classifyCause } from "./alerts.js";
import { pyMedian, pyRound, fmt0, pct0, isoNewYork, hmNY } from "./live.js";

export const NORMAL_LATENESS_SEC = 120;      // a line whose trains run within two minutes of the timetable reads as normal
export const MIN_GROUP_N = 8;
export const CAUSE_WORDS = {
  rolling_stock: "a train problem", signal: "signal problems", switch: "a switch problem", track: "track work or a track condition",
  medical: "a medical call", police: "police activity", person_on_track: "a person on the track", fire_smoke: "fire or smoke",
  power: "a power problem", obstruction: "an obstruction", water_weather: "weather", crowding_dwell: "crowding",
  crew: "crew availability", reduced_service: "reduced service", planned_work: "work on the line", investigation: "an investigation",
  unknown: "an unstated cause",
};
const PHASE_WORDS = { starting: "starting", "in effect": "in effect", waning: "waning", stale: "stale", unconfirmed: "no sign in the feed" };

// analysis/phases.py
export const BIN_MIN = 5, MARGIN_SEC = 120, RECEDE = 0.5, STALE_BINS = 2;
export const PHASES = ["starting", "in effect", "waning", "stale", "unconfirmed"];
export const PRIORITY = { "in effect": 0, starting: 1, waning: 2, unconfirmed: 3, stale: 4 };
export const DEFAULT_START_MIN = 10, DEFAULT_NEVER_MIN = 30;

/** phases.phase_now: the phase from what is knowable now (the alert's age, the feed's excess now or null, whether the
 *  feed has shown the delay, the peak excess so far, how long the stops have read normal since). */
export function phaseNow(ageMin, excessSec, seen, peakExcessSec, recoveredMin, startMin = DEFAULT_START_MIN, neverMin = DEFAULT_NEVER_MIN,
  marginSec = MARGIN_SEC, recede = RECEDE, staleMin = STALE_BINS * BIN_MIN) {
  if (excessSec != null && excessSec >= marginSec) return excessSec >= recede * peakExcessSec ? "in effect" : "waning";
  if (seen) return recoveredMin == null || recoveredMin < staleMin ? "waning" : "stale";
  return ageMin < neverMin ? "starting" : "unconfirmed";
}

// ---------------------------------------------------------------- delay_lifecycle.py: the station and direction a header names

const STOP_WORDS = new Set(["Manhattan", "Brooklyn", "Queens", "Bronx", "Staten Island", "NYPD", "FDNY", "EMS", "NYC", "MTA"]);
const WORD = "[\\p{L}\\p{N}_.'’/&-]";
const STATION_RE = new RegExp(`\\b(?:at|near|between|in)\\s+((?:[A-Z0-9]${WORD}*|of)(?:\\s+(?:[A-Z0-9]${WORD}*|of|-))*)`, "gu");
const DIRECTION_RE = [
  ["both", /both directions/], ["N", /\buptown\b|\bnorthbound\b|manhattan-bound (?:\[\w+\])*|bronx-bound|queens-bound/],
  ["S", /\bdowntown\b|\bsouthbound\b|brooklyn-bound/],
];

/** The station the header names ("…track maintenance at Grand Central-42 St."), if any. */
export function extractStation(header) {
  const h = (header || "").replace(/ /g, " ");
  for (const m of h.matchAll(STATION_RE)) {
    let name = m[1].replace(/^[ .,;:]+|[ .,;:]+$/g, "");
    name = name.replace(/\s+(and|while|because|due|after|when|for|with|in|on)$/, "");
    if (!name || STOP_WORDS.has(name) || [...name].length < 3) continue;
    if (/^(the|a|an|this|that|our|its)\b/i.test(name)) continue;
    return name;
  }
  return null;
}

export function extractDirection(header) {
  const h = (header || "").toLowerCase();
  for (const [tag, re] of DIRECTION_RE) if (re.test(h)) return tag;
  return "unknown";
}

// ---------------------------------------------------------------- the lifetime curves

/** S(t) from a grid curve, linearly between points, held at the ends. */
function interp(curve, gridStart, step, t) {
  if (!curve || !curve.length) return 1;
  const x = (t - gridStart) / step;
  if (x <= 0) return Number(curve[0]);
  if (x >= curve.length - 1) return Number(curve[curve.length - 1]);
  const i = Math.trunc(x), f = x - i;
  return Number(curve[i]) * (1 - f) + Number(curve[i + 1]) * f;
}

/** The most specific curve with enough behind it: route×cause, cause, route, all → [curve, grid start, name]. */
function pick(model, routes, cause, relative) {
  const L = model.lifetime || {};
  if (relative) {
    const R = L.relative || {}, start = Number(R.grid_start ?? -120);
    for (const r of routes) {
      const g = (R.by_route || {})[r], cg = (R.by_cause || {})[cause];
      if (cg && (cg.n || 0) >= MIN_GROUP_N) return [cg.survival, start, `cause ${cause}`];
      if (g && (g.n || 0) >= MIN_GROUP_N) return [g.survival, start, `line ${r}`];
    }
    const cg = (R.by_cause || {})[cause];
    if (cg && (cg.n || 0) >= MIN_GROUP_N) return [cg.survival, start, `cause ${cause}`];
    return [(R.all || {}).survival || [], start, "all alerts"];
  }
  for (const r of routes) {
    const g = (L.by_route_cause || {})[`${r}|${cause}`];
    if (g && (g.n || 0) >= MIN_GROUP_N) return [g.survival, 0, `line ${r}, ${cause}`];
  }
  const g = (L.by_cause || {})[cause];
  if (g && (g.n || 0) >= MIN_GROUP_N) return [g.survival, 0, `cause ${cause}`];
  for (const r of routes) {
    const gr = (L.by_route || {})[r];
    if (gr && (gr.n || 0) >= MIN_GROUP_N) return [gr.survival, 0, `line ${r}`];
  }
  return [(L.all || {}).survival || [], 0, "all alerts"];
}

/** P(gone within h | still posted at t) per horizon, and the expected remaining minutes (np.trapezoid over a
 *  one-minute grid to the end of the curve, the conditional survival capped at 1). */
export function clearProbabilities(curve, gridStart, step, t, horizons = [15, 30, 60]) {
  const s0 = Math.max(interp(curve, gridStart, step, t), 0.02);
  const probs = {};
  for (const h of horizons) probs[h] = Math.max(0, Math.min(1, 1 - interp(curve, gridStart, step, t + h) / s0));
  const end = gridStart + step * ((curve || []).length - 1);
  const n = Math.ceil((end + 1e-9 - t) / 1.0);        // np.arange(t, end + 1e-9, 1.0).size
  if (!(n >= 2)) return [probs, 0];
  let expected = 0, prev = Math.min(interp(curve, gridStart, step, t) / s0, 1);
  for (let i = 1; i < n; i++) {
    const cur = Math.min(interp(curve, gridStart, step, t + i * 1.0) / s0, 1);
    expected += (prev + cur) / 2;
    prev = cur;
  }
  return [probs, expected];
}

function phaseParams(model) {
  const phm = model.phases || {}, ev = phm.evidence || {};
  return [Number(ev.start_min || DEFAULT_START_MIN), Number(ev.never_min || DEFAULT_NEVER_MIN), Number(phm.margin_sec || MARGIN_SEC), Number(phm.stale_min || STALE_BINS * BIN_MIN)];
}

/** P(gone within h min) for alerts in this phase, by cause where the record is deep enough (shrunk toward all alerts, k = 10), else overall. */
function phaseGone(model, phase, cause, h = 30, minN = 8) {
  const phm = model.phases || {};
  const overall = ((phm.by_phase || {})[phase] || {})[`p_gone_${h}`];
  const row = ((((phm.by_cause || {})[cause]) || {}).phases || {})[phase];
  if (row && (row[`n_gone_${h}`] || 0) >= minN && row[`p_gone_${h}`] != null && overall != null) {
    const n = Number(row[`n_gone_${h}`]);
    return (n * Number(row[`p_gone_${h}`]) + 10 * Number(overall)) / (n + 10);
  }
  return overall == null ? null : Number(overall);
}

/** One line for a rider: the phase and what in the feed says so. */
export function interpret(phase, ageMin, excessSec, peakSec, recoveredMin, seen, pGone30, neverMin, where = "", expectedRemainingMin = null) {
  const gone = pGone30 != null ? `${pct0(pGone30)} of such alerts gone within 30 min` : null;
  const at = where ? ` ${where}` : "";
  let bits;
  if (phase === "in effect") {
    bits = [`trains ${fmt0(Math.max(excessSec || 0, 0) / 60)} min late${at}, ${fmt0(ageMin)} min in`];
    if (expectedRemainingMin != null) bits.push(`typically ${fmt0(expectedRemainingMin)} min to go`);
  } else if (phase === "waning") {
    if (excessSec != null && excessSec >= 0.5 * MARGIN_SEC && peakSec > 0 && excessSec < peakSec) bits = [`delay down to ${fmt0(excessSec / 60)} min from ${fmt0(peakSec / 60)}${at}`];
    else if (recoveredMin != null) bits = [recoveredMin >= 1 ? `trains back to normal${at} ${fmt0(recoveredMin)} min ago` : `trains just back to normal${at}`];
    else bits = [`trains back to normal${at}`];
    if (gone) bits.push(gone);
  } else if (phase === "stale") {
    if (seen && recoveredMin != null) bits = [`trains normal${at} for ${fmt0(recoveredMin)} min after a ${fmt0(peakSec / 60)} min delay`];
    else if (seen) bits = [`trains normal${at} again`];
    else bits = [`posted ${fmt0(ageMin / 60)} h ago with nothing in the feed${at} since`];
    if (gone) bits.push(gone);
  } else if (phase === "starting") {
    bits = [`posted ${fmt0(ageMin)} min ago, nothing in the feed${at} yet; alerts that register do so within ${fmt0(neverMin)} min`];
  } else {
    bits = [`nothing in the feed${at} ${fmt0(ageMin)} min after posting`];
    if (gone) bits.push(gone);
  }
  return `${PHASE_WORDS[phase] || phase} · ` + bits.join(" · ");
}

/** delay_service.assess_alert: one alert against the lifetime curves, the feed on its lines now, and its history if any. */
export function assessAlert(a, model, now, feed = null, history = null) {
  const routes = (a.routes || []).map(String);
  const header = a.header || "";
  const cause = a.cause_category || classifyCause(header);
  const created = Number(a.created_at || a.active_start || now);
  const age = Math.max(0, (now - created) / 60);
  let statedEnd = a.active_end;
  statedEnd = statedEnd != null && Number.isFinite(Number(statedEnd)) && Number(statedEnd) > created ? Number(statedEnd) : null;
  const step = Number(model.grid_min || 10);
  let curve, start, basis, probs, expected;
  if (statedEnd != null) { [curve, start, basis] = pick(model, routes, cause, true); [probs, expected] = clearProbabilities(curve, start, step, (now - statedEnd) / 60); }
  else { [curve, start, basis] = pick(model, routes, cause, false); [probs, expected] = clearProbabilities(curve, start, step, age); }

  // the feed now, on the alert's lines
  let late = 0, held = 0, n = 0, seen = false;
  if (feed) {
    const vals = routes.filter(r => Object.prototype.hasOwnProperty.call(feed, r)).map(r => feed[r]);
    if (vals.length) {
      seen = true;
      n = vals.reduce((s, v) => s + Number(v.n_trains || 0), 0);
      held = vals.reduce((s, v) => s + Number(v.n_held || 0), 0);
      late = pyMedian(vals.map(v => Number(v.lateness_sec || 0)));
    }
  }
  const feedNormal = seen && n >= 2 && late < NORMAL_LATENESS_SEC && held === 0;
  const feedActive = seen && (late >= NORMAL_LATENESS_SEC || held > 0);

  const staleTab = model.stale || {};
  const goneAfterRecovery = (((staleTab.by_cause || {})[cause]) || staleTab.all || {}).share_removed_within_30;
  let stale;
  if (feedNormal) stale = age >= 10 ? Math.max(probs[30], goneAfterRecovery || 0) : probs[30];
  else if (feedActive) stale = Math.min(probs[30], 0.25);
  else stale = probs[30];
  let status;
  if (age < 10) status = "fresh";
  else if (feedActive) status = "active";
  else if (age >= 240 && feedNormal) status = "standing";
  else if (stale >= 0.5) status = "likely stale";
  else status = "aging";

  const station = extractStation(header), direction = extractDirection(header);
  const where = (station ? station + " · " : "") + routes.join("/") + ({ N: " uptown", S: " downtown", both: " both ways", unknown: "" })[direction];

  // the phase: from the alert's trajectory in the store, else from the feed's reading now alone
  const [startMin, neverMin, margin, staleMin] = phaseParams(model);
  let phase, excessNow, peak, recoveredMin, hSeen, local;
  if (history && history.phase) {
    phase = String(history.phase); excessNow = history.excess_now_sec ?? null; peak = Number(history.peak_excess_sec || 0);
    recoveredMin = history.recovered_min ?? null; hSeen = !!history.seen; local = !!history.local;
    if (feedActive && ["stale", "unconfirmed", "starting"].includes(phase)) { phase = "in effect"; excessNow = Math.max(late, excessNow || 0); peak = Math.max(peak, late); hSeen = true; }
  } else {
    excessNow = seen && n >= 2 ? late : null; hSeen = feedActive; peak = feedActive ? late : 0; recoveredMin = null; local = false;
    phase = phaseNow(age, excessNow, hSeen, peak, recoveredMin, startMin, neverMin, margin, RECEDE, staleMin);
  }
  if (age >= 240 && (phase === "unconfirmed" || phase === "starting")) phase = "stale";   // boilerplate standing for hours, not a delay
  let pGone30 = phaseGone(model, phase, cause, 30);
  if (pGone30 == null) pGone30 = probs[30];
  const isActive = ["starting", "in effect", "waning"].includes(phase);
  const near = station && local ? `near ${station}` : "on the " + routes.join("/");
  const interpretation = interpret(phase, age, excessNow, peak, recoveredMin, hSeen, pGone30, neverMin, near, phase === "in effect" ? expected : null);
  const bits = [`${CAUSE_WORDS[cause] ?? cause} on the ${routes.join("/")}` + (station ? ` at ${station}` : ""), `posted ${hmNY(created)} (${fmt0(age)} min ago)`];
  if (statedEnd != null) bits.push(`MTA's end ${hmNY(statedEnd)}` + (now > statedEnd ? " passed" : ""));
  bits.push(`${pct0(probs[30])} gone within 30 min`);
  if (seen) bits.push(late < NORMAL_LATENESS_SEC ? "trains at normal spacing now" : `gaps ${fmt0(late / 60)} min over the timetable's` + (held ? `, ${Math.trunc(held)} held` : ""));
  return {
    alert_id: a.alert_id ?? null, routes, cause, kind: alertKind(a.alert_type, header),
    station, direction, where, posted_ts: created, age_min: pyRound(age, 1),
    stated_end_ts: statedEnd, p_clear_15: pyRound(probs[15], 3), p_clear_30: pyRound(probs[30], 3), p_clear_60: pyRound(probs[60], 3),
    expected_remaining_min: pyRound(expected, 1), basis,
    feed: { seen, lateness_sec: pyRound(late), n_trains: Math.trunc(n), n_held: Math.trunc(held) },
    stale_score: pyRound(stale, 3), status, text: bits.join(" · ") + ` → ${status}`,
    phase, active: isActive, priority: PRIORITY[phase] ?? 9, p_gone_30_phase: pyRound(pGone30, 3),
    interpretation,
    trajectory: { excess_now_sec: excessNow == null ? null : pyRound(excessNow), peak_excess_sec: pyRound(peak),
      recovered_min: recoveredMin == null ? null : pyRound(recoveredMin, 1), seen: !!hSeen, local: !!local, bins: (history && history.bins) || [] },
  };
}

const isDelay = a => alertKind(a.alert_type, a.header || "") === "delay" && String(a.alert_type || "").toLowerCase().includes("delay");

/** delay_service.assess_alerts: every live unplanned delay alert assessed, in the order a rider should read them
 *  (in effect, starting, waning, unconfirmed, stale; within a phase the later trains first). */
export function assessDelayAlerts(alertsNow, model, now, feed = null, histories = null) {
  const out = [];
  for (const a of alertsNow || []) {
    if (!isDelay(a)) continue;
    const rs = new Set((a.routes || []).map(String));
    if ([...rs].every(r => r === "SI")) continue;
    out.push(assessAlert(a, model, now, feed, histories ? histories[a.alert_id] : null));
  }
  out.sort((x, y) => (x.priority - y.priority) || ((y.trajectory.excess_now_sec || 0) - (x.trajectory.excess_now_sec || 0)) || (x.age_min - y.age_min));
  return out;
}

/** delay_service.feed_from_routes: per route, both directions pooled, the trains-weighted median practical lateness
 *  (the timetable's median where no gap was measured) and the held or stalled count. */
export function feedFromRoutes(routes) {
  const per = new Map();
  for (const r of routes || []) {
    const route = String(r.route_id || ""), n = Math.trunc(r.trains || 0);
    const late = r.median_practical_sec != null ? r.median_practical_sec : r.median_lateness_sec;
    const pos = r.positions || {};
    if (!per.has(route)) per.set(route, { late_w: 0, w: 0, n_trains: 0, n_held: 0 });
    const d = per.get(route);
    if (late != null && n > 0) { d.late_w += Number(late) * n; d.w += n; }
    d.n_trains += n;
    d.n_held += Math.trunc(pos.holding || 0) + Math.trunc(pos.stalled || 0);
  }
  const out = {};
  for (const [r, d] of per) out[r] = { lateness_sec: d.w ? d.late_w / d.w : 0, n_trains: d.n_trains, n_held: d.n_held };
  return out;
}

/** build_site.current_alerts over store rows: the alerts whose effective end falls within the look-back, current
 *  unplanned delays first, then active planned changes, then everything else by recency; at most 400. */
export function currentAlerts(rows, now, lookbackSec = 24 * 3600) {
  const out = [];
  (rows || []).forEach((r, i) => {
    const base = r.updated_at ?? r.active_start;
    const end = r.active_end != null ? r.active_end : (base != null ? base + 3 * 3600 : null);
    if (end == null || end < now - lookbackSec) return;
    const kind = alertKind(r.alert_type, r.header);
    const start = r.active_start ?? 0;
    out.push({ i, kind, active: start <= now && end >= now, r });
  });
  const rank = { delay: 0, planned: 1, notice: 2 };
  out.sort((a, b) => (b.active - a.active) || (rank[a.kind] - rank[b.kind]) || ((b.r.active_start ?? -Infinity) - (a.r.active_start ?? -Infinity)) || (a.i - b.i));
  return out.slice(0, 400).map(({ kind, active, r }) => ({
    alert_id: r.alert_id ?? null, alert_type: r.alert_type ?? null, planned: !!r.planned, kind,
    cause_category: r.cause_category ?? null, active_start: r.active_start ?? null, active_end: r.active_end ?? null,
    created_at: r.created_at ?? null, updated_at: r.updated_at ?? null, routes: [...(r.routes || [])], header: r.header ?? "",
    active_now: active,
  }));
}

/**
 * alerts.json: the current alerts (currentAlerts) with an ``assessment`` on every active unplanned delay alert
 * (assess_current_alerts), ``feed`` from the live snapshot's routes. ``rows``: store-shaped alert rows;
 * ``delayModel``: delay_model.json (no assessment without it); ``live``: the live snapshot (its ``routes``);
 * ``histories``: alert_id → trajectory summary when a caller has one (the Worker has none).
 */
export function assessAlerts(rows, { delayModel = null, live = null, now, lookbackSec = 24 * 3600, histories = null } = {}) {
  now = Number(now ?? Date.now() / 1000);
  const cur = currentAlerts(rows, now, lookbackSec);
  if (delayModel) {
    const feed = live ? feedFromRoutes(live.routes || []) : null;
    const assessed = new Map(assessDelayAlerts(cur.filter(a => a.active_now), delayModel, now, feed, histories).map(x => [x.alert_id, x]));
    for (const a of cur) if (assessed.has(a.alert_id)) a.assessment = assessed.get(a.alert_id);
  }
  return { generated_at: isoNewYork(now), generated_ts: now, alerts: cur, prewarnings: [] };
}
