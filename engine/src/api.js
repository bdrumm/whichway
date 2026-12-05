// Per-station and per-line reads from D1 for any stop in the network (no targets): the last hours of arrivals,
// dwells and holds at a platform with headways per route, and a line's recent trips stop by stop.

import { tablesForWindow, dayRows, DAY_TABLES } from "./d1.js";
import { HOLD_SEC } from "./config.js";

const STOP_RE = /^[A-Z0-9]{1,8}[NS]$/;
const ROUTE_RE = /^[A-Z0-9]{1,3}$/;

export const isStopId = s => STOP_RE.test(s);

function percentile(sorted, p) {
  if (!sorted.length) return null;
  const k = (sorted.length - 1) * p;
  const lo = Math.floor(k), hi = Math.ceil(k);
  return lo === hi ? sorted[lo] : sorted[lo] + (sorted[hi] - sorted[lo]) * (k - lo);
}

/** Headways per (route, direction) from arrivals at one stop: n, median and p90 seconds, the last gap. */
export function headways(arrivals) {
  const by = new Map();
  for (const a of arrivals) { const k = `${a.route_id}|${a.direction}`; if (!by.has(k)) by.set(k, []); by.get(k).push(a.arrival_ts); }
  const out = {};
  for (const [k, ts] of by) {
    ts.sort((a, b) => a - b);
    const gaps = []; for (let i = 1; i < ts.length; i++) gaps.push(ts[i] - ts[i - 1]);
    const s = [...gaps].sort((a, b) => a - b);
    out[k] = { n: ts.length, median_sec: percentile(s, 0.5), p90_sec: percentile(s, 0.9), last_gap_sec: gaps.length ? gaps[gaps.length - 1] : null, last_arrival_ts: ts[ts.length - 1] };
  }
  return out;
}

async function windowRows(db, kind, sinceTs, now, opts) {
  const out = [];
  for (const t of await tablesForWindow(db, kind, sinceTs, now)) out.push(...await dayRows(db, kind, t.day, { sinceTs, untilTs: now + 3600, ...opts }));
  const ts = DAY_TABLES[kind].ts;
  return out.sort((a, b) => a[ts] - b[ts]);
}

/** GET /api/station/<stop_id>?hours=2 */
export async function stationApi(db, stopId, { hours = 2, now = Date.now() / 1000 } = {}) {
  if (!isStopId(stopId)) return { error: "bad stop id" };
  const h = Math.min(48, Math.max(0.25, Number(hours) || 2));
  const since = now - h * 3600;
  const [arrivals, dwells, holds] = await Promise.all([
    windowRows(db, "arrivals", since, now, { stop: stopId }),
    windowRows(db, "dwells", since, now, { stop: stopId }),
    windowRows(db, "dwells", now - 86400, now, { stop: stopId, where: "dwell_sec >= ?", params: [HOLD_SEC] }),
  ]);
  return { stop_id: stopId, now, hours: h, since_ts: since, arrivals, dwells, holds_24h: holds, headways: headways(arrivals), source: "engine" };
}

/** GET /api/line/<route>_<N|S>?minutes=60 */
export async function lineApi(db, route, direction, { minutes = 60, now = Date.now() / 1000 } = {}) {
  if (!ROUTE_RE.test(route) || !/^[NS]$/.test(direction)) return { error: "bad line" };
  const m = Math.min(24 * 60, Math.max(5, Number(minutes) || 60));
  const since = now - m * 60;
  const rows = await windowRows(db, "arrivals", since, now, { where: "route_id = ? AND direction = ?", params: [route, direction] });
  const trips = new Map();
  for (const r of rows) {
    let t = trips.get(r.trip_key);
    if (!t) { t = { trip_key: r.trip_key, trip_id: r.trip_id, train_id: r.train_id, start_date: r.start_date, stops: [] }; trips.set(r.trip_key, t); }
    if (!t.train_id && r.train_id) t.train_id = r.train_id;
    t.stops.push({ stop_id: r.stop_id, arrival_ts: r.arrival_ts, departure_ts: r.departure_ts, source: r.source, confidence: r.confidence, actual_track: r.actual_track });
  }
  const list = [...trips.values()].sort((a, b) => a.stops[0].arrival_ts - b.stops[0].arrival_ts);
  return { route, direction, now, minutes: m, since_ts: since, n_arrivals: rows.length, trips: list, source: "engine" };
}
