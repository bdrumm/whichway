// live.json from the feed bytes the engine already holds: a port of mta_delay_insights/realtime/status.py
// (live_trains, annotate_practical, route_status, recent_holds, build_live) over the client boards in
// vendor/rt-client.js, with client_schedule.json / client_lines.json standing in for the static GTFS:
//
//   lineBoard     every started train of a line: schedule match, lateness, position, holds and stalls
//   computeBoard  the monitored platforms (stations), with the client model's calibrated ETAs
//   predictBoard  the forward simulation per line (simulation, the stations' scenarios)
//   planJourneys  the configured journeys straight from the feeds
//
// What only the batch's models can give (the look-back station model, the journey models' typical times and
// leave-by budgets, the learned arrival model) is merged from an optional model-backed snapshot (``liveModel``, the
// shape of today's live.json) or left as an empty value the site guards against; engine/README.md lists every key.

import { parseFeed, lineBoard, computeBoard, predictBoard, planJourneys, calibrationAt } from "../vendor/rt-client.js";
import { alertsFrame, alertKind } from "./alerts.js";
import { directionFromStopId, directionFromTripId } from "./nyct.js";
import { HOLD_SEC } from "./config.js";

export const GAP_DEGRADED = 1.6, GAP_DISRUPTED = 2.5;          // predicted headway / scheduled headway
export const LATE_DEGRADED_SEC = 240, LATE_DISRUPTED_SEC = 480;
export const DISRUPTION_TYPES = ["delays", "suspended", "part suspended", "trains rerouted", "service change",
  "stops skipped", "express to local", "local to express", "multiple changes", "slow speeds"];
export const PAST_SLACK_SEC = 90;        // live_trains: a stop predicted this long ago has been left
export const HORIZON_SEC = 1200;         // route_status / annotate_practical: ETAs further out are rough
export const MAX_PRACTICAL_STOPS = 15;
export const GAP_FLAG_HORIZON_SEC = 1800; // propagation: a gap is only called within 30 min
const GAP_RATIO = 1.5, BUNCHING_RATIO = 0.5;   // config.DEFAULTS

// ---------------------------------------------------------------- numerics and formatting as Python has them

/** numpy's median: the mean of the two middle values of an even list. */
export function pyMedian(xs) {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b), m = s.length >> 1;
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
}

/** numpy's quantile (linear interpolation between order statistics). */
export function pyQuantile(xs, q) {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b), pos = q * (s.length - 1), lo = Math.floor(pos), f = pos - lo;
  return lo + 1 < s.length ? s[lo] + f * (s[lo + 1] - s[lo]) : s[lo];
}

/** Python's round(x, n): ties (an exact .5 at the last place) go to the even digit. */
export function pyRound(x, n = 0) {
  if (x == null || !Number.isFinite(x)) return x;
  const m = 10 ** n, v = x * m, f = Math.floor(v);
  if (v - f === 0.5) return (f % 2 === 0 ? f : f + 1) / m;
  return Math.round(v) / m;
}

/** Python's f"{x:.0f}" (ties to even: 2.5 → "2", 3.5 → "4"). */
export function fmt0(x) {
  const f = Math.floor(x), d = x - f;
  if (d === 0.5) return String(f % 2 === 0 ? f : f + 1);
  const r = Math.round(x);
  return String(r === 0 ? 0 : r);
}

/** Python's f"{p:.0%}". */
export const pct0 = p => `${fmt0(p * 100)}%`;

const NY_FMT = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZoneName: "longOffset" });

function nyParts(ts) {
  const p = {};
  for (const x of NY_FMT.formatToParts(new Date(Math.floor(ts) * 1000))) p[x.type] = x.value;
  p.hour = Number(p.hour) % 24;
  return p;
}

/** datetime.fromtimestamp(ts, NY_TZ).isoformat(): "2026-10-31T09:05:47.815226-04:00" (no fraction for a whole second). */
export function isoNewYork(ts) {
  let whole = Math.floor(ts);
  let us = Math.round((ts - whole) * 1e6);
  if (us >= 1e6) { whole += 1; us = 0; }
  const p = nyParts(whole);
  const off = (p.timeZoneName || "GMT").replace("GMT", "") || "+00:00";
  const micro = us ? "." + String(us).padStart(6, "0") : "";
  return `${p.year}-${p.month}-${p.day}T${String(p.hour).padStart(2, "0")}:${p.minute}:${p.second}${micro}${off}`;
}

/** strftime("%H:%M") in New York. */
export const hhmmNY = ts => { const p = nyParts(ts); return `${String(p.hour).padStart(2, "0")}:${p.minute}`; };
/** strftime("%-H:%M") in New York. */
export const hmNY = ts => { const p = nyParts(ts); return `${p.hour}:${p.minute}`; };
/** strftime("%-I:%M %p") in New York. */
export const h12NY = ts => { const p = nyParts(ts); return `${p.hour % 12 || 12}:${p.minute} ${p.hour < 12 ? "AM" : "PM"}`; };

const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
const sliceChars = (s, n) => [...String(s)].slice(0, n).join("");
const vehKey = trip => `${trip.start_date || ""}|${trip.trip_id}`;

// ---------------------------------------------------------------- the schedule as the static GTFS stood in

function runBetween(line, a, b) { let run = 0; for (let q = a; q < b; q++) { if (line.run_sec[q] == null) return null; run += line.run_sec[q]; } return run; }

function stopNames(schedule) {
  const m = new Map();
  for (const ln of Object.values((schedule && schedule.lines) || {})) (ln.stops || []).forEach((s, i) => { if (!m.has(s)) m.set(s, (ln.names || [])[i] || s); });
  return m;
}
const nameOf = (names, s) => (s ? (names.get(s) ?? s) : s ?? null);

/** The context the status functions share: the schedule files, the moment, the stop names and a headway cache. */
export function makeContext(schedule, lineSched, now) {
  schedule = schedule || {};
  return { schedule: { ...schedule, lines: schedule.lines || {}, targets: schedule.targets || {} }, lineSched: lineSched || {}, now, names: stopNames(schedule), cache: new Map() };
}

const splitKey = key => { const i = key.lastIndexOf("_"); return [key.slice(0, i), key.slice(i + 1)]; };

/** The service day's scheduled times at stop index ``i`` of a line, from client_lines.json (each trip's time at its
 *  last canonical stop less the canonical running time back to ``i``), sorted. */
function schedTimesAt(ctx, key, i) {
  const ck = `${key}|${i}`;
  if (ctx.cache.has(ck)) return ctx.cache.get(ck);
  const line = ctx.schedule.lines[key], out = [];
  for (const [, li, ts] of ctx.lineSched[key] || []) {
    if (li < i) continue;
    const run = runBetween(line, i, li);
    if (run != null) out.push(ts - run);
  }
  out.sort((a, b) => a - b);
  ctx.cache.set(ck, out);
  return out;
}

const diffs = a => { const d = []; for (let k = 1; k < a.length; k++) d.push(a[k] - a[k - 1]); return d; };

/** status._sched_headway: the median scheduled headway of a route at a stop within 45 min of now, else over the day. */
export function schedHeadway(ctx, route, direction, refStop, now = ctx.now) {
  const key = `${route}_${direction}`, line = ctx.schedule.lines[key];
  if (!line || !refStop) return null;
  const i = line.stops.indexOf(refStop);
  if (i < 0) return null;
  const ts = schedTimesAt(ctx, key, i);
  if (!ts.length) return null;
  let hw = diffs(ts.filter(t => t >= now - 2700 && t <= now + 2700));
  if (!hw.length) hw = diffs(ts);
  return hw.length ? pyMedian(hw) : null;
}

// ---------------------------------------------------------------- the trains

/** LiveTrain.effective_lateness_sec: the feed's lateness raised to what the position already proves. */
export const effectiveLateness = t => {
  const v = [t.lateness_sec, t.position_lateness_sec].filter(x => x != null);
  return v.length ? Math.max(...v) : null;
};

/** status.live_trains over the parsed feeds: one record per trip with the stops it has not left (past_slack_sec),
 *  fused with the line board's reading of it (schedule match, lateness, position, hold or stall) where its line is in
 *  client_schedule.json. A train is started when it has a position or the feed assigns it (lineBoard's rule); on a
 *  line the schedule does not know, the position is kept but holding/stalled are not judged (no terminals, no runs).
 *  Returns {trains, boards} (boards: line key -> lineBoard, reused by the simulation). */
export function liveTrains(feeds, ctx) {
  const { schedule, lineSched, now } = ctx;
  const boards = new Map(), onBoard = new Map();
  for (const key of Object.keys(schedule.lines)) {
    const [route, dir] = splitKey(key);
    let lb = null;
    try { lb = lineBoard(schedule, lineSched[key] || [], feeds, route, dir, now); } catch { lb = null; }
    if (!lb) continue;
    boards.set(key, lb);
    for (const t of lb.trains) onBoard.set(`${key}|${t.trip_id}`, t);
  }
  const vehicles = new Map();
  for (const fd of Object.values(feeds)) for (const v of fd.vehicles || []) if (v.trip && v.trip.trip_id) vehicles.set(vehKey(v.trip), v);
  const trains = [];
  for (const [feedKey, fd] of Object.entries(feeds)) {
    const groups = new Map();
    for (const tu of fd.trips || []) {
      if (!tu.trip || !tu.trip.trip_id) continue;
      const k = vehKey(tu.trip), g = groups.get(k);
      if (g) g.stops.push(...tu.stops); else groups.set(k, { trip: tu.trip, stops: [...tu.stops] });
    }
    for (const { trip, stops: raw } of groups.values()) {
      const rows = raw.map(s => [s.stop_id, s.arrival || s.departure || null]).filter(r => r[0] && r[1] != null && r[1] >= now - PAST_SLACK_SEC).sort((a, b) => a[1] - b[1]);
      if (!rows.length) continue;
      const direction = directionFromStopId(rows[0][0]) || directionFromTripId(trip.trip_id);
      const veh = vehicles.get(vehKey(trip)) || vehicles.get(`|${trip.trip_id}`) || null;
      const hasPos = !!(veh && veh.stop_id && veh.timestamp && veh.timestamp <= now + 60);
      const t = {
        trip_id: trip.trip_id, route_id: trip.route_id || "", direction, start_date: trip.start_date || null, feed: feedKey,
        stops: rows, next_stop_id: rows[0][0], next_eta_ts: rows[0][1],
        lateness_sec: null, sched_matched: false, sched_method: null, started: hasPos || trip.is_assigned === true,
        track_changed: raw.some(s => s.sched_track && s.actual_track && s.sched_track !== s.actual_track), train_id: trip.train_id ?? null,
        pos_status: null, pos_stop_id: null, pos_ts: null, since_update_sec: null, expected_run_sec: null,
        holding: false, stalled: false, at_origin: false, position_lateness_sec: null, corroboration: null, practical_lateness_sec: null,
      };
      const b = direction ? onBoard.get(`${t.route_id}_${direction}|${trip.trip_id}`) : null;
      if (b) {
        t.lateness_sec = b.lateness_sec; t.sched_matched = b.sched_ts != null; t.sched_method = b.sched_method;
        if (b.position) {
          const p = b.position;
          t.pos_status = p.status; t.pos_stop_id = p.stop_id; t.pos_ts = veh ? veh.timestamp : null; t.since_update_sec = p.since_sec;
          t.expected_run_sec = p.expected_run_sec; t.holding = !!p.holding; t.stalled = !!p.stalled;
          t.at_origin = p.stop_idx === 0 || (p.stop_idx != null && p.stop_idx === schedule.lines[`${t.route_id}_${direction}`].stops.length - 1);
          t.position_lateness_sec = p.position_lateness_sec; t.corroboration = b.corroboration;
        }
      } else if (hasPos && t.started) {
        t.pos_status = veh.status || "IN_TRANSIT_TO"; t.pos_stop_id = veh.stop_id; t.pos_ts = veh.timestamp;
        t.since_update_sec = Math.max(0, now - veh.timestamp); t.corroboration = "position_unknown";
      }
      trains.push(t);
    }
  }
  return { trains, boards };
}

function groupByRouteDir(trains) {
  const by = new Map();
  for (const t of trains) {
    if (!t.direction) continue;
    const k = `${t.route_id}\u0000${t.direction}`;
    if (!by.has(k)) by.set(k, { route: t.route_id, direction: t.direction, ts: [] });
    by.get(k).ts.push(t);
  }
  return [...by.values()];
}

/** status.annotate_practical: each started train's practical lateness, the gap behind the train before it on the
 *  line at the first stop where one is due, less the scheduled headway. Mutates the trains. */
export function annotatePractical(trains, ctx, maxStops = MAX_PRACTICAL_STOPS, horizonSec = HORIZON_SEC) {
  const { now } = ctx;
  for (const { route, direction, ts } of groupByRouteDir(trains)) {
    const at = new Map();
    for (const t of ts) for (const [sid, eta] of t.stops) { if (!at.has(sid)) at.set(sid, []); at.get(sid).push([eta, t.trip_id]); }
    if (!at.size) continue;
    let ref = null, most = -1;
    for (const [s, l] of at) if (l.length > most) { most = l.length; ref = s; }
    const hw = schedHeadway(ctx, route, direction, ref, now);
    if (!hw) continue;
    for (const t of ts) {
      t.practical_lateness_sec = null;
      if (!t.started) continue;
      for (const [sid, eta] of t.stops.slice(0, maxStops)) {
        if (eta > now + horizonSec) break;
        const ahead = (at.get(sid) || []).filter(([e, trip]) => trip !== t.trip_id && e < eta - 1).map(([e]) => e);
        if (ahead.length) {
          const gap = eta - Math.max(...ahead);
          if (gap <= 5400) t.practical_lateness_sec = gap - hw;
          break;
        }
      }
    }
  }
}

/** status.active_alerts over alertsFrame rows: active now (open-ended ones until updated_at + 3 h), with the kind. */
export function activeAlerts(rows, now) {
  const out = [];
  for (const r of rows || []) {
    const startOk = r.active_start == null || r.active_start <= now;
    const base = r.updated_at ?? r.active_start;
    const end = r.active_end != null ? r.active_end : (base != null ? base + 3 * 3600 : null);
    if (startOk && end != null && end >= now) out.push({ ...r, kind: alertKind(r.alert_type, r.header) });
  }
  return out;
}

/** status.route_status: per route and direction, trains in service, lateness, the largest gap forming on the line
 *  within the horizon, bunching, holds and stalls, the unplanned alerts and the status label. */
export function routeStatus(trains, alertsNow, ctx, horizonSec = HORIZON_SEC) {
  const { now, names } = ctx;
  annotatePractical(trains, ctx);
  const groups = groupByRouteDir(trains).sort((a, b) => cmp(a.route, b.route) || cmp(a.direction, b.direction));
  const out = [];
  for (const { route, direction, ts } of groups) {
    const etas = new Map();
    for (const t of ts) for (const [s, eta] of t.stops) if (eta <= now + horizonSec) { if (!etas.has(s)) etas.set(s, []); etas.get(s).push(eta); }
    let bestGap = 0, gapStop = null, gapWhen = null, nHw = 0, nBunch = 0, refStop = null, most = -1;
    for (const [s, l] of etas) if (l.length > most) { most = l.length; refStop = s; }
    const schedHw = refStop ? schedHeadway(ctx, route, direction, refStop, now) : null;
    for (const [s, l] of etas) {
      if (l.length < 2) continue;
      const lst = [...l].sort((a, b) => a - b);
      for (let i = 1; i < lst.length; i++) {
        const a = lst[i - 1], b = lst[i];
        nHw += 1;
        if (schedHw && b - a <= 0.5 * schedHw) nBunch += 1;
        if (b - a > bestGap) { bestGap = b - a; gapStop = s; gapWhen = b; }
      }
    }
    const started = ts.filter(t => t.started);
    const lat = started.map(effectiveLateness).filter(v => v != null);
    const medLate = lat.length ? pyMedian(lat) : null, p90Late = lat.length ? pyQuantile(lat, 0.9) : null;
    const prac = started.map(t => t.practical_lateness_sec).filter(v => v != null);
    const worstPrac = prac.length ? Math.max(...prac) : null;
    const nHolding = started.filter(t => t.holding).length, nStalled = started.filter(t => t.stalled).length;
    const nPos = started.filter(t => t.pos_status).length, nOpt = started.filter(t => t.corroboration === "feed_optimistic").length;
    const unplanned = (alertsNow || []).filter(a => (a.routes || []).includes(route) && a.kind === "delay");
    const disruptive = unplanned.filter(a => { const at = String(a.alert_type).toLowerCase(); return DISRUPTION_TYPES.some(p => at.startsWith(p)); });
    const gapRatio = (schedHw && bestGap) ? bestGap / schedHw : null;
    // lateness counts as the extra wait it makes, which the largest gap over the scheduled headway already judges;
    // only where no gap could be measured does the timetable's median stand in (status.py, Oct 12)
    const lateNow = prac.length ? null : medLate;
    let status;
    if (disruptive.length || (gapRatio && gapRatio >= GAP_DISRUPTED) || (lateNow != null && lateNow >= LATE_DISRUPTED_SEC) || nStalled >= 2) status = "disrupted";
    else if (unplanned.length || (gapRatio && gapRatio >= GAP_DEGRADED) || (lateNow != null && lateNow >= LATE_DEGRADED_SEC) || nStalled || nHolding >= 2) status = "degraded";
    else status = "good";
    out.push({
      route_id: route, direction, trains: started.length, scheduled_not_started: ts.length - started.length,
      matched: started.filter(t => t.sched_matched).length,
      median_lateness_sec: medLate, p90_lateness_sec: p90Late,
      worst_practical_sec: worstPrac, median_practical_sec: prac.length ? pyMedian(prac) : null, n_practical: prac.length,
      positions: { n: nPos, holding: nHolding, stalled: nStalled, feed_optimistic: nOpt,
        stalled_trains: started.filter(t => t.stalled).slice(0, 5).map(t => ({ trip_id: t.trip_id, train_id: t.train_id, toward: nameOf(names, t.pos_stop_id), since_sec: t.since_update_sec, expected_run_sec: t.expected_run_sec })),
        holding_trains: started.filter(t => t.holding).slice(0, 5).map(t => ({ trip_id: t.trip_id, train_id: t.train_id, at: nameOf(names, t.pos_stop_id), since_sec: t.since_update_sec })) },
      sched_headway_sec: schedHw, max_gap_sec: bestGap || null,
      max_gap_ratio: gapRatio, max_gap_stop: gapStop, max_gap_stop_name: gapStop ? nameOf(names, gapStop) : null,
      max_gap_at_ts: gapWhen, bunching_share: nHw ? nBunch / nHw : null,
      unplanned_alerts: unplanned.length, alert_headers: unplanned.slice(0, 3).map(a => sliceChars(a.header, 160)),
      status,
    });
  }
  return out;
}

/** LiveTrain.as_dict */
export function trainDict(t, names) {
  return {
    trip_id: t.trip_id, route_id: t.route_id, direction: t.direction, feed: t.feed,
    next_stop_id: t.next_stop_id, next_stop_name: nameOf(names, t.next_stop_id),
    next_eta_ts: t.next_eta_ts, lateness_sec: t.lateness_sec, sched_matched: t.sched_matched, sched_method: t.sched_method,
    started: t.started, stops_ahead: t.stops.length, track_changed: !!t.track_changed, train_id: t.train_id,
    position: t.pos_status ? { status: t.pos_status, stop_id: t.pos_stop_id, stop_name: nameOf(names, t.pos_stop_id), since_sec: t.since_update_sec,
      expected_run_sec: t.expected_run_sec, holding: t.holding, stalled: t.stalled, position_lateness_sec: t.position_lateness_sec, corroboration: t.corroboration } : null,
    effective_lateness_sec: effectiveLateness(t), practical_lateness_sec: t.practical_lateness_sec,
  };
}

/** build_live's train-based incidents: a stalled train, or one holding twice the hold threshold. */
export function trainIncidents(trains, alertedRoutes, ctx) {
  const { now, names } = ctx, out = [];
  for (const t of trains) {
    if (!(t.started && (t.stalled || (t.holding && (t.since_update_sec || 0) >= 2 * HOLD_SEC)))) continue;
    const nm = nameOf(names, t.pos_stop_id);
    const where = t.stalled ? `between the previous stop and ${nm}` : `at ${nm}`;
    const alerted = alertedRoutes.has(t.route_id);
    out.push({ kind: t.stalled ? "stalled" : "holding", route_id: t.route_id, direction: t.direction, trip_id: t.trip_id, train_id: t.train_id,
      to_stop: t.pos_stop_id, to_name: nm, n_trains: 1, n_slow: 1,
      mean_loss_sec: (t.since_update_sec || 0) - (t.expected_run_sec || 0), first_seen_ts: t.pos_ts, last_seen_ts: now, alerted,
      text: `${t.route_id} ${t.direction === "N" ? "northbound" : "southbound"} train ${t.train_id || t.trip_id} has been ${where} for ${fmt0((t.since_update_sec || 0) / 60)} min`
        + (t.stalled && t.expected_run_sec ? ` (scheduled run ${fmt0(t.expected_run_sec / 60)} min)` : "") + (alerted ? "" : " (no alert posted yet)") });
  }
  out.sort((a, b) => (a.alerted - b.alerted) || ((b.mean_loss_sec || 0) - (a.mean_loss_sec || 0)));
  return out;
}

/** status.recent_holds over the dwell rows of the last hour ({stop_id, route_id, direction, dwell_sec, stopped_from_ts}):
 *  holds (dwell ≥ HOLD_SEC) outside the terminals of the lines the schedule knows. null when the rows are unavailable. */
export function recentHolds(rows, ctx, windowSec = 3600) {
  if (rows == null) return null;
  const { schedule, names } = ctx;
  let hh = rows.filter(r => r.dwell_sec != null && r.dwell_sec >= HOLD_SEC);
  const origins = new Set();
  for (const r of new Set(hh.map(x => x.route_id).filter(x => x != null))) for (const d of ["N", "S"]) {
    const ln = schedule.lines[`${r}_${d}`];
    if (ln && ln.stops.length) { origins.add(ln.stops[0]); origins.add(ln.stops[ln.stops.length - 1]); }
  }
  hh = hh.filter(r => !origins.has(r.stop_id));
  const byStop = new Map();
  for (const r of hh) { if (!byStop.has(r.stop_id)) byStop.set(r.stop_id, []); byStop.get(r.stop_id).push(r); }
  const top = [...byStop].sort((a, b) => cmp(a[0], b[0])).map(([sid, g]) => ({ stop_id: sid, name: nameOf(names, sid), n: g.length, max_sec: Math.max(...g.map(x => x.dwell_sec)),
    routes: [...new Set(g.map(x => x.route_id).filter(x => x != null).map(String))].sort() }));
  top.sort((a, b) => (b.n - a.n) || (b.max_sec - a.max_sec));
  const byRoute = new Map();
  for (const r of hh) if (r.route_id != null) byRoute.set(String(r.route_id), (byRoute.get(String(r.route_id)) || 0) + 1);
  const br = [...byRoute].sort((a, b) => (b[1] - a[1]) || cmp(a[0], b[0])).slice(0, 8);
  return { n: hh.length, window_sec: windowSec, minutes: pyRound(hh.reduce((a, r) => a + r.dwell_sec, 0) / 60, 1), by_route: Object.fromEntries(br), top_stops: top.slice(0, 6) };
}

// ---------------------------------------------------------------- the forward simulation (predictBoard → simulate.py's shape)

function simEntry(pl, lb, line, route, direction, clientModel, now) {
  const byTrip = new Map(lb.trains.map(t => [t.trip_id, t]));
  const holdModel = !!(clientModel && clientModel.hold_survival && clientModel.hold_survival.n_holds);
  const extra = pl.scenario === "hold_persists" ? Math.max(0, ...pl.trains.map(p => p.hold_extra_sec || 0)) : 0;
  return {
    route, direction, scenario: pl.scenario, hold_extra_sec: extra, hold_model: holdModel, now,
    stops: line.stops.map((s, i) => ({ stop_id: s, name: line.names[i] })),
    trains: pl.trains.map(p => { const t = byTrip.get(p.trip_id) || {};
      return { trip_id: p.trip_id, train_id: t.train_id ?? null, points: p.points.map(pt => [pt.idx, Math.round(pt.eta_ts)]), knock_on_sec: Math.round(p.knock_on_sec || 0),
        hold_extra_sec: Math.round(p.hold_extra_sec || 0), holding: !!(t.position && t.position.holding), stalled: !!(t.position && t.position.stalled), lateness_sec: t.effective_lateness_sec ?? null }; }),
    per_stop: pl.per_stop.map(ps => ({ stop_id: line.stops[ps.idx], name: line.names[ps.idx], n_arrivals: ps.n_arrivals, next_ts: ps.next_ts, max_headway_sec: ps.max_headway_sec || null, mean_headway_sec: null })),
    worst_gap: pl.worst_gap ? { gap_sec: pl.worst_gap.gap_sec, stop_id: line.stops[pl.worst_gap.idx], at_ts: pl.worst_gap.at_ts } : null,
    n_knock_on: pl.n_knock_on, knock_on_total_sec: Math.round(pl.knock_on_total_sec || 0),
  };
}

/** simulate.simulate_routes over the line boards: the baseline per (route, direction), the hold scenarios where a train is held. */
export function simulateRoutes(boards, pairs, ctx, clientModel) {
  const { schedule, now } = ctx, out = [];
  for (const [route, direction] of pairs) {
    const key = `${route}_${direction}`, line = schedule.lines[key], lb = boards.get(key);
    if (!line || !lb || !lb.trains.length) continue;
    let pb;
    try { pb = predictBoard(lb, line, clientModel, now); } catch { continue; }
    const entry = { route, direction, scenarios: { baseline: simEntry(pb.baseline, lb, line, route, direction, clientModel, now) } };
    for (const sc of ["hold_persists", "clears_now"]) if (pb[sc]) entry.scenarios[sc] = simEntry(pb[sc], lb, line, route, direction, clientModel, now);
    entry.disturbed = entry.scenarios.baseline.trains.some(t => t.holding || t.stalled);
    out.push(entry);
  }
  return out;
}

function stationScenario(entry, stopId, now, n) {
  const base = entry.scenarios.baseline, i = base.stops.findIndex(s => s.stop_id === stopId);
  if (i < 0) return null;
  const nexts = sim => sim.trains.flatMap(t => t.points.filter(p => p[0] === i && p[1] >= now).map(p => [p[1], t.trip_id])).sort((a, b) => (a[0] - b[0]) || cmp(a[1], b[1])).slice(0, n);
  const list = xs => xs.map(([ts, tid]) => ({ trip_id: tid, eta_ts: ts }));
  const out = { route: entry.route, direction: entry.direction, disturbed: entry.disturbed, baseline: list(nexts(base)) };
  if (entry.scenarios.hold_persists) {
    const hp = nexts(entry.scenarios.hold_persists), cl = nexts(entry.scenarios.clears_now);
    out.hold_persists = list(hp); out.clears_now = list(cl);
    const baseMap = new Map(nexts(base).map(([ts, tid]) => [tid, ts]));
    const deltas = hp.filter(([, tid]) => baseMap.has(tid)).map(([ts, tid]) => ts - baseMap.get(tid));
    const hws = diffs(hp.map(([ts]) => ts));
    out.hold_effect = { extra_sec: deltas.map(d => Math.round(d)), max_headway_sec: hws.length ? Math.round(Math.max(...hws)) : null, hold_extra_sec: entry.scenarios.hold_persists.hold_extra_sec };
    out.hold_model = !!entry.scenarios.hold_persists.hold_model;
  }
  return out;
}

/** simulate.station_scenarios: per route, the next arrivals at a platform under each scenario and the effect of a persisting hold. */
export function stationScenarios(sims, stopId, now, n = 4) {
  const perRoute = sims.map(e => stationScenario(e, stopId, now, n)).filter(Boolean);
  if (!perRoute.length) return null;
  let worst = null;
  for (const r of perRoute) if (r.hold_effect && (!worst || (r.hold_effect.max_headway_sec || 0) > (worst.hold_effect.max_headway_sec || 0))) worst = r;
  let headline = null;
  if (worst) {
    const he = worst.hold_effect;
    const lead = worst.hold_model ? `If the hold on the ${worst.route} lasts ${fmt0(he.hold_extra_sec / 60)} more minutes (the 90th percentile for a hold this long), `
      : `If the hold on the ${worst.route} persists ${fmt0(he.hold_extra_sec / 60)} more minutes, `;
    if (he.extra_sec.length && Math.max(...he.extra_sec) < 60) headline = lead + `the next ${worst.route} trains here are unaffected (the held train is behind them)`;
    else if (he.extra_sec.length) {
      headline = lead + `the next ${worst.route} trains here arrive ${he.extra_sec.slice(0, 3).map(d => fmt0(d / 60)).join("/")} min later`;
      if (he.max_headway_sec) headline += ` and the gap grows to ${fmt0(he.max_headway_sec / 60)} min`;
    } else if (worst.hold_persists.length) headline = lead + `the next ${worst.route} here is not due before ${h12NY(worst.hold_persists[0].eta_ts)}`;
    else headline = lead + `no ${worst.route} train reaches this platform within the hour`;
  }
  return { disturbed: perRoute.some(r => r.disturbed), routes: perRoute, headline };
}

// ---------------------------------------------------------------- the monitored platforms (computeBoard → propagation.forecast_station's shape)

/** The median scheduled headway of a route at a target within 45 min of now, from the target's own schedule list. */
function targetSchedHeadway(tgt, route, now) {
  const ts = (tgt.sched || []).filter(([, r, t]) => r === route && t >= now - 2700 && t <= now + 2700).map(x => x[2]).sort((a, b) => a - b);
  const hw = diffs(ts);
  return hw.length ? pyMedian(hw) : null;
}

function stationForecast(bt, ctx, alertsNow, trains, sims, clientModel, modelStation) {
  const { schedule, now, names } = ctx;
  const tgt = schedule.targets[bt.id] || {}, routes = bt.routes.map(String);
  const activeCauses = {};
  for (const a of alertsNow) if (a.kind === "delay") for (const r of a.routes || []) if (routes.includes(String(r))) (activeCauses[String(r)] ||= []).push(String(a.cause_category));
  const arrivals = [];
  for (const a of bt.arrivals) {
    if (a.eta_ts < now - 30) continue;
    const modelEta = a.model_eta_ts ?? a.eta_ts, sched = a.sched_ts ?? null;
    arrivals.push({
      trip_id: a.trip_id, route_id: a.route, feed_eta_ts: a.eta_ts, model_eta_ts: modelEta, eta_lo_ts: a.model_lo_ts ?? a.eta_ts, eta_hi_ts: a.model_hi_ts ?? a.eta_ts,
      minutes_away: pyRound((a.eta_ts - now) / 60, 1), model_source: "client_model", track_changed: !!a.track_changed, sched_method: a.sched_method ?? null,
      position: a.position ? { status: a.position.status, stop_name: a.position.stop_name, since_sec: a.position.since_sec, at_origin: !!a.position.at_origin,
        holding: !!a.position.holding, stalled: !!a.position.stalled, corroboration: a.corroboration } : null,
      agreement: Math.abs(modelEta - a.eta_ts) < 45 ? "agree" : modelEta > a.eta_ts ? "model_later" : "model_earlier",
      sched_ts: sched, feed_lateness_sec: sched != null ? a.eta_ts - sched : null, model_lateness_sec: sched != null ? modelEta - sched : null,
      now_at_stop: a.next_stop_id ?? null, now_at_stop_name: nameOf(names, a.next_stop_id), now_lateness_sec: a.started ? a.lateness_sec : null,
      started: !!a.started, stops_away: a.stops_away, carry: null, calibration_n: calibrationAt(clientModel, a.route, a.eta_ts - now).n ?? 0, alert_extra_sec: null,
    });
  }
  arrivals.sort((x, y) => x.model_eta_ts - y.model_eta_ts);
  const schedHw = {};
  for (const r of routes) schedHw[r] = targetSchedHeadway(tgt, r, now);
  const effects = [], perRoute = {};
  for (const r of routes) {
    const lst = arrivals.filter(a => a.route_id === r), hws = [];
    let prev = now;
    for (const a of lst) {
      const hw = a.model_eta_ts - prev;
      a.headway_sec = prev !== now ? hw : null;
      const ratio = schedHw[r] ? hw / schedHw[r] : null;
      const within = a.model_eta_ts <= now + GAP_FLAG_HORIZON_SEC;
      a.gap = !!(ratio && ratio >= GAP_RATIO && prev !== now && within);
      a.bunched = !!(ratio && ratio <= BUNCHING_RATIO && prev !== now);
      if (a.gap) effects.push({ kind: "gap", route_id: r, severity: ratio >= 2.5 ? "high" : "medium",
        text: `Gap forming on the ${r}: ${fmt0(hw / 60)} min before the train due ${hhmmNY(a.model_eta_ts)} (scheduled headway ${fmt0(schedHw[r] / 60)} min)`
          + (a.now_lateness_sec && a.now_lateness_sec >= 120 ? `; that train is ${fmt0(a.now_lateness_sec / 60)} min late at ${a.now_at_stop_name}` : "") });
      hws.push(hw);
      prev = a.model_eta_ts;
    }
    const wait = lst.length ? lst[0].model_eta_ts - now : null;
    perRoute[r] = { next_eta_ts: lst.length ? lst[0].model_eta_ts : null, wait_sec: wait, sched_headway_sec: schedHw[r], n_upcoming: lst.length,
      max_headway_sec: hws.length > 1 ? Math.max(...hws.slice(1)) : null, gap_now: !!(wait && schedHw[r] && wait >= GAP_RATIO * schedHw[r]) };
    if (perRoute[r].gap_now) effects.push({ kind: "wait", route_id: r, severity: "medium", text: `No ${r} train for ${fmt0(wait / 60)} min (scheduled every ${fmt0(schedHw[r] / 60)}); next due ${hhmmNY(lst[0].model_eta_ts)}` });
  }
  for (const [r, causes] of Object.entries(activeCauses)) for (const c of [...new Set(causes)])
    effects.push({ kind: "alert", route_id: r, severity: "medium", text: `Unplanned '${c.replace(/_/g, " ")}' alert active on the ${r}; no local history yet for its effect` });
  const rank = { high: 0, medium: 1, low: 2 };
  effects.sort((a, b) => (rank[a.severity] ?? 3) - (rank[b.severity] ?? 3));
  const status = effects.some(e => e.severity === "high") ? "disrupted" : effects.length ? "degraded" : "normal";
  const cal = (clientModel && clientModel.eta_calibration) || {}, carry = (clientModel && clientModel.lateness_carry) || {};
  const upstream = trains.filter(t => routes.includes(t.route_id)).map(t => ({ t, k: t.stops.findIndex(s => s[0] === bt.stop_id) })).filter(x => x.k > 0).slice(0, 12)
    .map(({ t, k }) => ({ route_id: t.route_id, trip_id: t.trip_id, at: nameOf(names, t.next_stop_id), lateness_sec: t.lateness_sec, stops_away: k }));
  return {
    id: bt.id, label: bt.label ?? bt.station_name ?? "", stop_id: bt.stop_id, station_name: bt.station_name ?? null, direction: bt.direction ?? null, routes,
    status, arrivals: arrivals.slice(0, 12), per_route: perRoute, effects: effects.slice(0, 10),
    model: (modelStation && modelStation.model) || { fitted_at: (clientModel && clientModel.generated_at) || null, n_arrivals: 0, n_days: 0,
      calibrated_routes: routes.filter(r => cal.by_route && cal.by_route[r]), carry_routes: routes.filter(r => carry.by_route && carry.by_route[r]) },
    upstream_now: upstream, scenarios: stationScenarios(sims, bt.stop_id, now),
  };
}

// ---------------------------------------------------------------- the journeys (planJourneys → journey.plan_journey's shape)

function journeyPlans(feeds, ctx, trains, clientModel, liveModel) {
  const { schedule, now } = ctx;
  if (!(schedule.journeys || []).length) return [];
  let planned;
  try { planned = planJourneys(schedule, feeds, now); } catch (exc) { return schedule.journeys.map(j => ({ id: j.id, label: j.label, error: String(exc && exc.message || exc).slice(0, 200), options: [], legs: j.legs })); }
  const byTrip = new Map(trains.map(t => [t.trip_id, t]));
  const modelBy = new Map(((liveModel && liveModel.journeys) || []).map(j => [j.id, j]));
  return planned.journeys.map(j => {
    const spec = schedule.journeys.find(x => x.id === j.id) || { legs: [] }, mj = modelBy.get(j.id);
    const options = j.options.map(o => {
      const last = o.legs[o.legs.length - 1], cal = calibrationAt(clientModel, last.route, o.arrive_ts - now);
      const legs = o.legs.map((l, li) => { const spl = spec.legs[li] || {}, tr = byTrip.get(l.trip_id);
        return { leg: li, route_id: l.route, trip_id: l.trip_id, train_id: l.train_id ?? null, from: spl.from_stop ?? null, to: spl.to_stop ?? null, dest_in_feed: true, warning: null,
          connection_margin_sec: l.connection_margin_sec, next_if_missed_sec: null, connection_risk: l.connection_margin_sec == null ? null : l.connection_margin_sec < 120 ? "tight" : "ok",
          from_name: l.from_name, to_name: l.to_name, board_ts: l.board_ts, arrive_ts: l.arrive_ts, wait_sec: l.wait_sec, transfer_sec: l.transfer_sec, ride_sec: l.ride_sec,
          ride_feed_sec: l.ride_sec, ride_model_sec: null, sched_ride_sec: null, excess_pred_sec: 0, ride_source: "feed", ride_lo_sec: l.ride_sec, ride_hi_sec: l.ride_sec,
          train_lateness_sec: tr ? effectiveLateness(tr) : null, train_now_at: l.position ? l.position.stop_name : null, started: l.started, holding: l.holding, stalled: l.stalled }; });
      return { depart_ts: o.depart_ts, arrive_ts: o.arrive_ts, total_sec: o.total_sec, total_lo_sec: o.total_sec + Number(cal.p10), total_hi_sec: o.total_sec + Number(cal.p90),
        wait_sec: legs[0] ? legs[0].wait_sec : null, routes: o.routes, legs, warnings: o.warnings, tight_connection: legs.some(l => l.connection_risk === "tight") };
    });
    return { id: j.id, label: j.label, legs: spec.legs, options, best: options[0] || null, typical_total_sec: mj && mj.typical_total_sec != null ? mj.typical_total_sec : null,
      model: (mj && mj.model) || { fitted_at: null, n_samples: 0, coef: {} }, stringline: [] };
  });
}

/** journey.compare_alternatives: journeys with the same origin and destination ranked by the arrival of their best option. */
export function routeChoice(plans, schedule) {
  const groups = new Map();
  for (const p of plans) {
    const spec = (schedule.journeys || []).find(j => j.id === p.id);
    if (!spec || p.error || !spec.legs.length) continue;
    const k = `${spec.legs[0].from_name}\u0000${spec.legs[spec.legs.length - 1].to_name}`;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(p);
  }
  const out = [];
  for (const [k, ps] of groups) {
    if (ps.length < 2) continue;
    const ranked = ps.filter(p => p.best).sort((a, b) => a.best.arrive_ts - b.best.arrive_ts);
    if (!ranked.length) continue;
    const best = ranked[0], [o, d] = k.split("\u0000");
    const alts = ranked.map(p => ({ id: p.id, label: p.label, arrive_ts: p.best.arrive_ts, total_sec: p.best.total_sec, depart_ts: p.best.depart_ts, range_sec: p.best.total_hi_sec - p.best.total_lo_sec,
      routes: p.best.routes, tight_connection: !!p.best.tight_connection, warnings: p.best.warnings || [], typical_total_sec: p.typical_total_sec ?? null, vs_best_sec: p.best.arrive_ts - best.best.arrive_ts }));
    const margin = alts.length > 1 ? alts[1].vs_best_sec : null;
    const confident = margin != null && margin > 0.5 * Math.max(alts[0].range_sec, 60);
    const withTyp = alts.filter(a => a.typical_total_sec);
    const typicalBest = withTyp.length ? withTyp.reduce((m, a) => (a.typical_total_sec < m.typical_total_sec ? a : m)) : null;
    out.push({ origin: o, destination: d, best_id: best.id, best_label: best.label, alternatives: alts, margin_sec: margin, confident: !!confident,
      typical_best_id: typicalBest ? typicalBest.id : null,
      recommendation: `Take the ${best.label}: arrives ${hhmmNY(best.best.arrive_ts)}, ` + (margin ? `${fmt0(margin / 60)} min ahead of the next option` : "only option with a catchable train")
        + (confident || margin == null ? "" : " (close call: the ranges overlap)") + (typicalBest && typicalBest.id !== best.id ? `; usually the ${typicalBest.label} is faster at this hour` : "") });
  }
  return out;
}

// ---------------------------------------------------------------- the snapshot

/** The lines the simulation runs for: the monitored platforms' routes in their direction, and the journeys' legs. */
function simulationPairs(schedule) {
  const set = new Set();
  for (const t of Object.values(schedule.targets)) for (const r of t.routes || []) set.add(`${r}_${t.direction || "N"}`);
  for (const j of schedule.journeys || []) for (const l of j.legs || []) { const d = l.from_stop && "NS".includes(l.from_stop.slice(-1)) ? l.from_stop.slice(-1) : "N"; for (const r of l.routes || []) set.add(`${r}_${d}`); }
  return [...set].sort().map(splitKey);
}

/**
 * status.build_live for the Worker. ``feedsRaw``: {feedKey: Uint8Array} of the FeedMessages; ``alertsDoc``: the MTA
 * alerts JSON; ``schedule`` / ``lineSched`` / ``clientModel``: client_schedule.json, client_lines.json (its ``lines``
 * or the whole file), client_model.json; ``now``: epoch seconds; ``holdsLastHour``: the dwell rows of the last hour
 * (an array, or a synchronous accessor ``now => rows``; null when the store is unavailable); ``liveModel``: an optional
 * model-backed snapshot to merge the model-only fields from.
 */
export function buildLive({ feedsRaw, alertsDoc, schedule, lineSched, clientModel = null, now, holdsLastHour = null, liveModel = null, source = "engine" }) {
  now = Number(now ?? Date.now() / 1000);
  // client_lines.json whole ({generated_at, service_date, lines}) or its ``lines`` map (line keys are "6_N", never "lines")
  const ctx = makeContext(schedule, lineSched && lineSched.lines && !Array.isArray(lineSched.lines) ? lineSched.lines : lineSched, now);
  const feeds = {};
  for (const [k, bytes] of Object.entries(feedsRaw || {})) { if (!bytes) continue; try { feeds[k] = parseFeed(bytes); } catch { /* an unparsable feed is skipped, as live_trains does */ } }
  const { trains, boards } = liveTrains(feeds, ctx);
  let alertRows = [];
  try { alertRows = alertsFrame(alertsDoc || { entity: [] }); } catch { alertRows = []; }
  const alertsNow = activeAlerts(alertRows, now);
  const routes = routeStatus(trains, alertsNow, ctx);
  const sims = simulateRoutes(boards, simulationPairs(ctx.schedule), ctx, clientModel);
  let board = { targets: [] };
  try { board = computeBoard(ctx.schedule, feeds, now, clientModel); } catch { board = { targets: [] }; }
  const modelStations = new Map(((liveModel && liveModel.stations) || []).map(s => [s.id, s]));
  const stations = board.targets.map(bt => stationForecast(bt, ctx, alertsNow, trains, sims, clientModel, modelStations.get(bt.id)));
  const alertedRoutes = new Set();
  for (const a of alertsNow) if (a.kind === "delay") for (const r of a.routes || []) alertedRoutes.add(String(r));
  const incidents = trainIncidents(trains, alertedRoutes, ctx);
  const plans = journeyPlans(feeds, ctx, trains, clientModel, liveModel);
  const unplanned = alertsNow.filter(a => a.kind === "delay");
  const alertsOut = unplanned.slice(0, 60).map(a => ({ alert_id: a.alert_id, alert_type: a.alert_type, cause_category: a.cause_category, routes: [...(a.routes || [])],
    header: sliceChars(a.header, 240), active_start: a.active_start ?? null, planned: false }));
  const summary = { good: 0, degraded: 0, disrupted: 0 };
  for (const r of routes) summary[r.status] += 1;
  const started = trains.filter(t => t.started);
  const holdRows = typeof holdsLastHour === "function" ? holdsLastHour(now) : holdsLastHour;
  return {
    generated_at: isoNewYork(now), generated_ts: now, source,
    feeds: Object.keys(feedsRaw || {}).sort(), trains_total: started.length, trains_scheduled_not_started: trains.length - started.length,
    trains_matched: started.filter(t => t.sched_matched).length,
    summary, routes, alerts: alertsOut, stations, journeys: plans,
    learned_model: (liveModel && liveModel.learned_model) || { ready: false },
    track_changes: trains.filter(t => t.track_changed && t.started).slice(0, 40).map(t => trainDict(t, ctx.names)),
    incidents_developing: incidents,
    route_choice: routeChoice(plans, ctx.schedule), leave_by: (liveModel && liveModel.leave_by) || [],
    simulation: sims, simulation_error: null,
    holds_last_hour: recentHolds(Array.isArray(holdRows) ? holdRows : null, ctx),
    positions: { n_with_position: started.filter(t => t.pos_status).length, holding: started.filter(t => t.holding).length,
      stalled: started.filter(t => t.stalled).length, feed_optimistic: started.filter(t => t.corroboration === "feed_optimistic").length },
  };
}
