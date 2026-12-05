// Browser-side live board straight from the MTA GTFS-Realtime feeds.
//
// The MTA endpoint allows cross-origin requests, so the published site can poll the feeds
// itself every 30 seconds instead of waiting for the hourly pipeline snapshot. The build
// ships data/client_schedule.json (today's scheduled arrivals at the monitored platforms,
// each line's stop sequence with scheduled running times, feed URLs and the server's
// constants) so the browser can compute lateness, holds, stalls, gaps and a "hold persists"
// scenario with the same rules the Python side uses.
//
// No dependency: a minimal protobuf wire decoder covers the GTFS-RT subset we read
// (trip updates, vehicle positions, feed timestamp) plus the NYCT extension fields
// (train id, assignment, scheduled/actual track).

const TD = new TextDecoder();

function readVarint(buf, pos) {
  // Values are accumulated with multiplication so timestamps (> 2^31) stay exact; only
  // values below 2^53 are representable, which covers every field we read.
  let value = 0, mul = 1, b;
  do { b = buf[pos++]; value += (b & 0x7f) * mul; mul *= 128; } while (b & 0x80);
  return [value, pos];
}

// Decode one message body into [field, value] pairs. Length-delimited values are returned
// as [start, end] ranges into the same buffer; varints as numbers; 32-bit as float; 64-bit skipped.
function decodeFields(buf, start, end) {
  const out = []; let pos = start;
  while (pos < end) {
    let key; [key, pos] = readVarint(buf, pos);
    const field = Math.floor(key / 8), wt = key & 7;
    if (wt === 0) { let v; [v, pos] = readVarint(buf, pos); out.push([field, v]); }
    else if (wt === 1) { out.push([field, null]); pos += 8; }
    else if (wt === 2) { let len; [len, pos] = readVarint(buf, pos); out.push([field, [pos, pos + len]]); pos += len; }
    else if (wt === 5) { out.push([field, new DataView(buf.buffer, buf.byteOffset + pos, 4).getFloat32(0, true)]); pos += 4; }
    else throw new Error(`unsupported protobuf wire type ${wt}`);
  }
  return out;
}
const str = (buf, r) => TD.decode(buf.subarray(r[0], r[1]));
const STATUS = ["INCOMING_AT", "STOPPED_AT", "IN_TRANSIT_TO"];

function parseTrip(buf, r) {
  const t = { trip_id: null, start_date: null, route_id: null, train_id: null, is_assigned: null };
  for (const [f, v] of decodeFields(buf, r[0], r[1])) {
    if (f === 1) t.trip_id = str(buf, v); else if (f === 3) t.start_date = str(buf, v); else if (f === 5) t.route_id = str(buf, v);
    else if (f === 1001 && Array.isArray(v)) for (const [ef, ev] of decodeFields(buf, v[0], v[1])) { if (ef === 1) t.train_id = str(buf, ev); else if (ef === 2) t.is_assigned = !!ev; }
  }
  return t;
}
function parseTripUpdate(buf, r) {
  const tu = { trip: null, stops: [], timestamp: null };
  for (const [f, v] of decodeFields(buf, r[0], r[1])) {
    if (f === 1) tu.trip = parseTrip(buf, v);
    else if (f === 4) tu.timestamp = v;
    else if (f === 2) {
      const s = { stop_id: null, arrival: null, departure: null, sched_track: null, actual_track: null };
      for (const [sf, sv] of decodeFields(buf, v[0], v[1])) {
        if (sf === 4) s.stop_id = str(buf, sv);
        else if (sf === 2 || sf === 3) { for (const [ef, ev] of decodeFields(buf, sv[0], sv[1])) if (ef === 2) { if (sf === 2) s.arrival = ev; else s.departure = ev; } }
        else if (sf === 1001) for (const [ef, ev] of decodeFields(buf, sv[0], sv[1])) { if (ef === 1) s.sched_track = str(buf, ev); else if (ef === 2) s.actual_track = str(buf, ev); }
      }
      tu.stops.push(s);
    }
  }
  return tu;
}
function parseVehicle(buf, r) {
  const v = { trip: null, status: null, stop_id: null, timestamp: null };
  for (const [f, val] of decodeFields(buf, r[0], r[1])) {
    if (f === 1) v.trip = parseTrip(buf, val); else if (f === 4) v.status = STATUS[val] || String(val); else if (f === 5) v.timestamp = val; else if (f === 7) v.stop_id = str(buf, val);
  }
  return v;
}

/** Parse a GTFS-RT FeedMessage (Uint8Array) into {timestamp, trips:[{trip, stops}], vehicles:[...]} */
export function parseFeed(bytes) {
  const buf = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const feed = { timestamp: null, trips: [], vehicles: [] };
  for (const [f, v] of decodeFields(buf, 0, buf.length)) {
    if (f === 1) { for (const [hf, hv] of decodeFields(buf, v[0], v[1])) if (hf === 3) feed.timestamp = hv; }
    else if (f === 2) for (const [ef, ev] of decodeFields(buf, v[0], v[1])) { if (ef === 3) feed.trips.push(parseTripUpdate(buf, ev)); else if (ef === 4) feed.vehicles.push(parseVehicle(buf, ev)); }
  }
  return feed;
}

// ---------------------------------------------------------------- board computation
export const tripSuffix = id => { const p = id.split("_"); return p.length >= 3 ? p.slice(-2).join("_") : id; };
// the suffix without its path code: some feeds (L, some G and 7 trips) publish ids like 020300_L..N
export const tripStem = id => { const m = /^(\d+_[^.]+\.\.?[NS])/.exec(tripSuffix(id)); return m ? m[1] : tripSuffix(id); };
const median = a => { if (!a.length) return null; const s = [...a].sort((x, y) => x - y); return s[Math.floor(s.length / 2)]; };

const NEAREST_TOL_SEC = 900;   // same tolerance as the offline matcher's nearest-by-route fallback
// -> [scheduled ts, method] : trip id, its stem (ids without a path code), or the nearest scheduled arrival of the
// same route (trips running on a supplement schedule whose realtime origin time differs from the static one)
function matchSched(sched, tripId, route, eta) {
  const suf = tripSuffix(tripId), stem = tripStem(tripId); let best = null, bestStem = null, near = null;
  for (const [s, r, ts] of sched) {
    if (r !== route || Math.abs(ts - eta) >= 3 * 3600) continue;
    if (s === suf) { if (best == null || Math.abs(ts - eta) < Math.abs(best - eta)) best = ts; }
    else if (tripStem(s) === stem) { if (bestStem == null || Math.abs(ts - eta) < Math.abs(bestStem - eta)) bestStem = ts; }
    if (Math.abs(ts - eta) <= NEAREST_TOL_SEC && (near == null || Math.abs(ts - eta) < Math.abs(near - eta))) near = ts;
  }
  return best != null ? [best, "trip_id"] : bestStem != null ? [bestStem, "trip_stem"] : near != null ? [near, "nearest"] : [null, null];
}
function schedHeadway(sched, route, now) {
  const ts = sched.filter(([, r, t]) => r === route && t >= now - 3600 && t <= now + 3600).map(x => x[2]);
  const d = []; for (let i = 1; i < ts.length; i++) d.push(ts[i] - ts[i - 1]);
  return median(d);
}

// Where the train is, whether it is holding or stalled, and how late its position proves it to be.
function describePosition(veh, line, targetStop, schedTarget, now, C) {
  const since = veh.timestamp ? Math.max(0, now - veh.timestamp) : null;
  const stops = line ? line.stops : [], names = line ? line.names : [], runSec = lineRunSec(line, now);
  const j = stops.indexOf(veh.stop_id), k = stops.indexOf(targetStop);
  let holding = false, stalled = false, expectedRun = null, positionLateness = null;
  const atTerminal = j === 0 || (j >= 0 && j === stops.length - 1);
  if (veh.status === "STOPPED_AT") holding = since != null && since >= C.hold_sec && !atTerminal;   // waiting or relaying at a terminal is not a hold
  else if (since != null && j > 0 && runSec[j - 1] != null) { expectedRun = runSec[j - 1]; stalled = since > expectedRun + C.stall_slack_sec; }
  if (schedTarget != null && j >= 0 && k >= 0 && j <= k) {
    // scheduled time at the position stop ~ scheduled time at the target minus the canonical running time in between
    let run = 0, ok = true; for (let q = j; q < k; q++) { if (runSec[q] == null) { ok = false; break; } run += runSec[q]; }
    if (ok) { const remaining = veh.status === "STOPPED_AT" ? 0 : (expectedRun != null ? Math.max(0, expectedRun - since) : 0); positionLateness = now + remaining - (schedTarget - run); }
  }
  return { status: veh.status, stop_id: veh.stop_id, stop_name: j >= 0 ? names[j] : veh.stop_id, since_sec: since, holding, stalled, at_origin: atTerminal, expected_run_sec: expectedRun, position_lateness_sec: positionLateness };
}

/** Build the board for every monitored platform from parsed feeds ({feedKey: parsedFeed}). */
export function computeBoard(schedule, feeds, now, model = null) {
  const C = { hold_sec: 150, stall_slack_sec: 120, past_slack_sec: 90, gap_ratio: 1.5, bunching_ratio: 0.5, hold_extra_sec: 600, min_headway_sec: 90, ...(schedule.constants || {}) };
  const trips = new Map(), vehicles = new Map();
  for (const [key, fd] of Object.entries(feeds)) {
    for (const tu of fd.trips) if (tu.trip && tu.trip.trip_id) trips.set(`${tu.trip.start_date || ""}|${tu.trip.trip_id}`, { ...tu, feed: key });
    for (const v of fd.vehicles) if (v.trip && v.trip.trip_id) vehicles.set(`${v.trip.start_date || ""}|${v.trip.trip_id}`, v);
  }
  const summary = { trips: trips.size, vehicles: vehicles.size, holding: 0, stalled: 0, feed_optimistic: 0 };
  const seen = new Set();
  const targets = [];
  for (const [id, tgt] of Object.entries(schedule.targets)) {
    const arrivals = [];
    for (const [key, tu] of trips) {
      const route = tu.trip.route_id; if (!tgt.routes.includes(route)) continue;
      const i = tu.stops.findIndex(s => s.stop_id === tgt.stop_id); if (i < 0) continue;
      const st = tu.stops[i], eta = st.arrival ?? st.departure; if (eta == null || eta < now - C.past_slack_sec || eta > now + 3600) continue;
      const [sched, schedMethod] = matchSched(tgt.sched, tu.trip.trip_id, route, eta);
      const veh = vehicles.get(key);
      const line = schedule.lines[`${route}_${tgt.direction}`];
      // NYCT publishes a vehicle with a status for every train in service; a trip still in the yard has
      // no status (its vehicle timestamp is the scheduled departure) and is not assigned
      const hasPos = !!(veh && veh.stop_id && veh.timestamp && veh.timestamp <= now + 60);
      if (hasPos && !veh.status) veh.status = "IN_TRANSIT_TO";   // the GTFS-Realtime default when current_status is absent
      const started = hasPos || tu.trip.is_assigned === true;
      const pos = hasPos ? describePosition(veh, line, tgt.stop_id, sched, now, C) : null;
      const lateness = sched != null ? eta - sched : null;
      let corroboration = "position_unknown", effective = lateness;
      if (pos && pos.position_lateness_sec != null && lateness != null) { corroboration = pos.position_lateness_sec - lateness > 60 ? "feed_optimistic" : "agree"; effective = Math.max(lateness, pos.position_lateness_sec); }
      if (pos && started && !seen.has(key)) { seen.add(key); if (pos.holding) summary.holding++; if (pos.stalled) summary.stalled++; if (corroboration === "feed_optimistic") summary.feed_optimistic++; }
      // the prediction engine's view of this arrival: the feed's ETA calibrated by route and horizon, shifted when the
      // position proves it optimistic, plus the expected remaining hold for a held train (see predictTrain)
      const timetable = isTimetableTrip(tu.stops.map(s => s.arrival ?? s.departure));
      const pe = predictTrain({ trip_id: tu.trip.trip_id, route, next_idx: 0, points: [[0, eta]], lateness_sec: lateness, effective_lateness_sec: effective, sched_ts: null, timetable,
        position: pos ? { status: pos.status, since_sec: pos.since_sec, holding: !!pos.holding, stalled: !!pos.stalled, expected_run_sec: pos.expected_run_sec ?? null } : null }, { stops: [], run_sec: [] }, model, now, "baseline").points[0];
      arrivals.push({ key, trip_id: tu.trip.trip_id, train_id: tu.trip.train_id, route, feed: tu.feed, eta_ts: eta, sched_ts: sched, sched_method: schedMethod, lateness_sec: lateness, effective_lateness_sec: effective,
        stops_away: i, next_stop_id: tu.stops[0] && tu.stops[0].stop_id, started, position: pos, corroboration, timetable,
        model_eta_ts: pe ? pe.eta_ts : null, model_lo_ts: pe ? pe.lo_ts : null, model_hi_ts: pe ? pe.hi_ts : null,
        track_changed: !!(st.actual_track && st.sched_track && st.actual_track !== st.sched_track), actual_track: st.actual_track });
    }
    arrivals.sort((a, b) => a.eta_ts - b.eta_ts);
    const perRoute = {};
    for (const r of tgt.routes) perRoute[r] = { sched_headway_sec: schedHeadway(tgt.sched, r, now), next_eta_ts: (arrivals.find(a => a.route === r) || {}).eta_ts ?? null };
    // headways and gap/bunching flags per route (trains of one route share a track; other routes may not)
    for (const r of tgt.routes) {
      let prev = null;
      for (const a of arrivals) { if (a.route !== r) continue; if (prev) { a.headway_sec = a.eta_ts - prev.eta_ts; const hw = perRoute[r].sched_headway_sec; if (hw) { a.gap = a.headway_sec > hw * C.gap_ratio; a.bunched = a.headway_sec < hw * C.bunching_ratio; } } prev = a; }
    }
    // "hold persists" scenario: held/stalled trains lose hold_extra_sec more, the feed's optimism is corrected,
    // and followers of the same route cannot arrive within min_headway_sec of their leader
    const disturbed = arrivals.some(a => a.position && (a.position.holding || a.position.stalled));
    if (disturbed) {
      for (const r of tgt.routes) {
        let prev = null;
        for (const a of arrivals) {
          if (a.route !== r) continue;
          let t = a.eta_ts;
          if (a.position && (a.position.holding || a.position.stalled)) {
            const el = a.position.stalled && !a.position.holding ? Math.max(0, (a.position.since_sec || 0) - (a.position.expected_run_sec || 0)) : (a.position.since_sec || 0);
            a.hold_extra_sec = model && model.hold_survival ? remainingHold(model.hold_survival, el).p90 : C.hold_extra_sec;
            t += a.hold_extra_sec;
          }
          if (a.corroboration === "feed_optimistic") t += a.position.position_lateness_sec - a.lateness_sec;
          if (prev != null && t < prev + C.min_headway_sec) t = prev + C.min_headway_sec;
          a.hold_eta_ts = t; prev = t;
        }
      }
    }
    targets.push({ id, stop_id: tgt.stop_id, station_name: tgt.station_name, direction: tgt.direction, routes: tgt.routes, label: tgt.label, per_route: perRoute, arrivals, disturbed,
      n_sched_today: tgt.sched.length });
  }
  return { now, summary, targets, hold_model: !!(model && model.hold_survival && model.hold_survival.n_holds) };
}

function lineRunSec(line, ts = null) {
  if (!line) return [];
  if (ts != null && line.run_sec_by_band) {
    const b = line.run_sec_by_band[bandAt(ts)];
    if (b && b.length) return b;
  }
  return line.run_sec || [];
}
const runBetween = (line, a, b, ts = null) => { const rs = lineRunSec(line, ts); let run = 0; for (let q = a; q < b; q++) { if (rs[q] == null) return null; run += rs[q]; } return run; };
const vehKey = trip => `${trip.start_date || ""}|${trip.trip_id}`;

// Vehicle observations across polls (page lifetime): the feed timestamp is the moment a state began, so seeing
// "in transit to X" (departure) and later "stopped at X" (arrival) times the segment exactly.
// Preserve the IN_TRANSIT_TO departure timestamp across an intermediate INCOMING_AT poll for the same stop.
const trainHistory = new Map();
export function resetTrainHistory() { trainHistory.clear(); }
export function observeVehicle(key, veh, now, line = null) {
  if (!veh || !veh.stop_id || !veh.timestamp || veh.timestamp > now + 60) return null;
  const status = veh.status || "IN_TRANSIT_TO";
  const prev = trainHistory.get(key);
  let lastRun = prev ? prev.lastRun : null, lastStopped = prev ? prev.lastStopped : null;
  let departTs = null;
  if (status === "STOPPED_AT") {
    const dep = prev && prev.status !== "STOPPED_AT" && prev.stop_id === veh.stop_id ? (prev.departTs ?? prev.ts) : null;
    if (dep != null && veh.timestamp > dep) {
      // the departure stop: the last stop we saw it stopped at, else the line's previous stop (the timestamps are exact either way)
      let from = prev.lastStopped && prev.lastStopped !== veh.stop_id ? prev.lastStopped : null, assumed = false;
      if (!from && line) { const j = line.stops.indexOf(veh.stop_id); if (j > 0) { from = line.stops[j - 1]; assumed = true; } }
      if (from) lastRun = { from_stop: from, to_stop: veh.stop_id, depart_ts: dep, arrive_ts: veh.timestamp, run_sec: veh.timestamp - dep, assumed_from: assumed };
    }
    lastStopped = veh.stop_id;
  } else {
    if (prev && prev.status !== "STOPPED_AT" && prev.stop_id === veh.stop_id) departTs = prev.departTs ?? prev.ts;
    else departTs = veh.timestamp;
    if (prev && prev.status === "STOPPED_AT" && prev.stop_id !== veh.stop_id) lastStopped = prev.stop_id;
  }
  trainHistory.set(key, { status, stop_id: veh.stop_id, ts: veh.timestamp, departTs, lastStopped, lastRun });
  return lastRun;
}
/** Forget vehicles not seen for ``maxAgeSec`` (a long-lived caller, like the engine Worker, calls this hourly). */
export function pruneTrainHistory(now, maxAgeSec = 3 * 3600) {
  let n = 0;
  for (const [key, v] of trainHistory) if (v.ts < now - maxAgeSec) { trainHistory.delete(key); n += 1; }
  return n;
}
/** Geometry of the segment a train is on: distance, scheduled run and speed, dead-reckoned metres covered. */
export function segmentInfo(line, pos, since) {
  if (!line || !pos || pos.stop_idx == null) return null;
  const j = pos.stop_idx;
  if (pos.status === "STOPPED_AT" || j <= 0) return null;
  const dist = (line.dist_m || [])[j - 1], run = line.run_sec[j - 1];
  if (!dist) return null;
  const frac = run ? Math.min(0.96, (since || 0) / run) : null;
  return { from_idx: j - 1, to_idx: j, dist_m: dist, sched_run_sec: run || null, sched_speed_kmh: run ? dist / run * 3.6 : null, elapsed_sec: since || 0, covered_m: frac == null ? null : dist * frac,
    avg_speed_so_far_kmh: since > 0 && frac != null ? Math.min(dist, dist * frac) / since * 3.6 : null };
}
const runSpeed = (line, lastRun) => { if (!lastRun || !line) return null; const a = line.stops.indexOf(lastRun.from_stop), b = line.stops.indexOf(lastRun.to_stop); if (a < 0 || b !== a + 1) return { ...lastRun }; const d = (line.dist_m || [])[a];
  return { ...lastRun, from_idx: a, to_idx: b, dist_m: d || null, speed_kmh: d ? d / lastRun.run_sec * 3.6 : null, sched_run_sec: line.run_sec[a] || null, sched_speed_kmh: d && line.run_sec[a] ? d / line.run_sec[a] * 3.6 : null }; };

/** Every started train of one line right now: feed projection, reported position, lateness, holds and stalls.
 *  lineSched is the entry of client_lines.json for the same key ([stem, last canonical stop idx, scheduled ts] per trip). */
export function lineBoard(schedule, lineSched, feeds, route, direction, now) {
  const line = schedule.lines[`${route}_${direction}`]; if (!line) return null;
  const C = { hold_sec: 150, stall_slack_sec: 120, ...(schedule.constants || {}) };
  const idx = new Map(line.stops.map((s, i) => [s, i]));
  const vehicles = new Map();
  for (const fd of Object.values(feeds)) for (const v of fd.vehicles) if (v.trip && v.trip.trip_id) vehicles.set(vehKey(v.trip), v);
  const trains = [];
  for (const fd of Object.values(feeds)) for (const tu of fd.trips) {
    if (!tu.trip || tu.trip.route_id !== route || !tu.stops.length) continue;
    if ((tu.stops[0].stop_id || "").slice(-1) !== direction) continue;
    const points = []; for (const s of tu.stops) { const i = idx.get(s.stop_id), t = s.arrival ?? s.departure; if (i != null && t != null) points.push([i, t]); }
    if (!points.length) continue;
    const veh = vehicles.get(vehKey(tu.trip));
    const hasPos = !!(veh && veh.stop_id && veh.timestamp && veh.timestamp <= now + 60);
    if (hasPos && !veh.status) veh.status = "IN_TRANSIT_TO";
    const lastRun = hasPos ? observeVehicle(vehKey(tu.trip), veh, now, line) : null;
    if (!(hasPos || tu.trip.is_assigned === true)) continue;
    const [j, eta] = points[0];
    // schedule at the next stop from the trip's scheduled time at its last canonical stop
    let sched = null, schedMethod = null; const stem = tripStem(tu.trip.trip_id); let best = null, near = null;
    for (const [st, li, ts] of lineSched || []) {
      if (li < j || Math.abs(ts - eta) > 4 * 3600) continue;
      if (st === stem) { if (best == null || Math.abs(ts - eta) < Math.abs(best[1] - eta)) best = [li, ts]; continue; }
      const run = runBetween(line, j, li, eta); if (run == null) continue;
      const at = ts - run;   // this trip's scheduled time at the train's next stop
      if (Math.abs(at - eta) <= NEAREST_TOL_SEC && (near == null || Math.abs(at - eta) < Math.abs(near - eta))) near = at;
    }
    if (best) { const run = runBetween(line, j, best[0], eta); if (run != null) { sched = best[1] - run; schedMethod = "trip_stem"; } }
    if (sched == null && near != null) { sched = near; schedMethod = "nearest"; }
    const lateness = sched != null ? eta - sched : null;
    let pos = null, corroboration = "position_unknown", effective = lateness;
    const runNow = lineRunSec(line, now);
    if (hasPos) {
      const pj = idx.get(veh.stop_id), since = Math.max(0, now - veh.timestamp);
      let holding = false, stalled = false, expectedRun = null, plate = null;
      if (veh.status === "STOPPED_AT") holding = since >= C.hold_sec && pj !== 0 && pj !== line.stops.length - 1;
      else if (pj != null && pj > 0 && runNow[pj - 1] != null) { expectedRun = runNow[pj - 1]; stalled = since > expectedRun + C.stall_slack_sec; }
      if (sched != null && pj != null && pj <= j) { const run = runBetween(line, pj, j, eta); if (run != null) { const remaining = veh.status === "STOPPED_AT" ? 0 : (expectedRun != null ? Math.max(0, expectedRun - since) : 0); plate = now + remaining - (sched - run); } }
      pos = { status: veh.status, stop_id: veh.stop_id, stop_idx: pj ?? null, stop_name: pj != null ? line.names[pj] : veh.stop_id, since_sec: since, holding, stalled, expected_run_sec: expectedRun, position_lateness_sec: plate };
      if (plate != null && lateness != null) { corroboration = plate - lateness > 60 ? "feed_optimistic" : "agree"; effective = Math.max(lateness, plate); }
    }
    trains.push({ trip_id: tu.trip.trip_id, train_id: tu.trip.train_id, route, points, timetable: isTimetableTrip(points.map(p => p[1])), next_idx: j, next_name: line.names[j], eta_ts: eta, sched_ts: sched, sched_method: schedMethod, lateness_sec: lateness,
      effective_lateness_sec: effective, position: pos, corroboration, track_changed: !!(tu.stops[0].actual_track && tu.stops[0].sched_track && tu.stops[0].actual_track !== tu.stops[0].sched_track),
      segment: pos ? segmentInfo(line, pos, pos.since_sec) : null, last_run: runSpeed(line, lastRun) });
  }
  trains.sort((a, b) => b.next_idx - a.next_idx || a.eta_ts - b.eta_ts);
  return { route, direction, now, stops: line.stops.map((s, i) => ({ stop_id: s, name: line.names[i] })), trains,
    n_holding: trains.filter(t => t.position && t.position.holding).length, n_stalled: trains.filter(t => t.position && t.position.stalled).length,
    n_feed_optimistic: trains.filter(t => t.corroboration === "feed_optimistic").length };
}

// ---------------------------------------------------------------- service alerts (Mercury JSON), same rules as sources/alerts.py
const MERCURY_KEY = "transit_realtime.mercury_alert";
const PLANNED_TYPE_PREFIX = ["planned", "weekend service", "buses replace trains", "no midday service", "no weekend service", "special schedule"];
const NOTICE_TYPES = ["boarding change", "station notice", "extra service", "elevator", "escalator", "accessibility", "service reminder", "shuttle bus"];
const tText = (field, lang = "en") => { const trs = (field && field.translation) || []; const t = trs.find(x => x.language === lang) || trs[0]; return t ? (t.text || "") : ""; };
export const alertKind = (type, header) => { const at = (type || "").toLowerCase(); if (PLANNED_TYPE_PREFIX.some(p => at.startsWith(p)) || /planned work|scheduled maintenance/.test((header || "").toLowerCase())) return "planned"; if (NOTICE_TYPES.some(p => at.startsWith(p))) return "notice"; return "delay"; };

/** Alerts active now (or open-ended and updated within 3 h): [{id, type, kind, header, routes, start, end}] */
export function parseAlerts(doc, now) {
  const out = [];
  for (const ent of (doc && doc.entity) || []) {
    const a = ent.alert; if (!a) continue;
    const merc = a[MERCURY_KEY] || {}; const header = tText(a.header_text); const type = merc.alert_type || null;
    const routes = [...new Set((a.informed_entity || []).map(ie => ie.route_id).filter(Boolean))].sort();
    const updated = merc.updated_at != null ? Number(merc.updated_at) : null;
    const periods = (a.active_period && a.active_period.length) ? a.active_period : [{}];
    for (const p of periods) {
      const start = p.start != null ? Number(p.start) : null, end = p.end != null ? Number(p.end) : null;
      const endEff = end != null ? end : (updated != null ? updated + 3 * 3600 : (start != null ? start + 3 * 3600 : null));
      if ((start != null && start > now) || (endEff != null && endEff < now)) continue;
      out.push({ id: ent.id, type, kind: alertKind(type, header), header, routes, start, end, updated });
    }
  }
  // unplanned delays first, then planned, then notices; newest first within a kind
  const rank = { delay: 0, planned: 1, notice: 2 };
  return out.sort((x, y) => rank[x.kind] - rank[y.kind] || (y.start || 0) - (x.start || 0));
}

// ---------------------------------------------------------------- travel mode helpers
/** Where a train is right now as a fractional stop index, dead-reckoned ``age`` seconds after the board was computed:
 *  stopped trains stay put; moving trains advance along the scheduled run to the next stop (never quite reaching it). */
export function trainProgress(train, age, line) {
  const p = train.position;
  if (!p || p.stop_idx == null) return { idx: Math.max(0, train.next_idx - 0.5), state: "unknown", since: null };
  const since = (p.since_sec || 0) + Math.max(0, age || 0);
  if (p.status === "STOPPED_AT") return { idx: p.stop_idx, state: p.holding ? "holding" : (p.at_origin ? "terminal" : "stopped"), since };
  const j = p.stop_idx;
  if (j <= 0) return { idx: 0, state: "moving", since };
  const run = line && line.run_sec[j - 1] != null ? line.run_sec[j - 1] : null;
  let frac = run ? Math.min(0.96, since / run) : 0.5;
  if (p.status === "INCOMING_AT") frac = Math.max(frac, 0.85);
  return { idx: j - 1 + frac, state: p.stalled ? "stalled" : "moving", since };
}

/** Trains of a line board that will carry a rider from stop fromIdx to stop toIdx: feed ETAs at both, ride vs schedule. */
export function segmentTrips(lb, line, fromIdx, toIdx, now, maxN = 6) {
  const schedRide = runBetween(line, fromIdx, toIdx);
  const out = [];
  for (const t of lb.trains) {
    const at = i => { const pt = t.points.find(p => p[0] === i); return pt ? pt[1] : null; };
    const board = at(fromIdx), arrive = at(toIdx);
    if (board == null || arrive == null || board < now - 60 || arrive <= board) continue;
    out.push({ ...t, board_ts: board, arrive_ts: arrive, ride_sec: arrive - board, sched_ride_sec: schedRide,
      ride_vs_sched_sec: schedRide != null ? arrive - board - schedRide : null, stops_to_origin: Math.max(1, fromIdx - t.next_idx + 1) });
  }
  return out.sort((a, b) => a.board_ts - b.board_ts).slice(0, maxN);
}

/** Two-leg trips: ride line 1 from fromIdx to xIdx1, walk walkSec, ride line 2 from xIdx2 to destIdx.
 *  Each option pairs a first-leg train with the earliest connecting train it can catch. */
export function transferTrips(lb1, line1, fromIdx, xIdx1, lb2, line2, xIdx2, destIdx, walkSec, now, maxN = 5) {
  const firsts = segmentTrips(lb1, line1, fromIdx, xIdx1, now, maxN + 2);
  const seconds = segmentTrips(lb2, line2, xIdx2, destIdx, now, 40);
  const out = [];
  for (const a of firsts) {
    const b = seconds.find(s => s.board_ts >= a.arrive_ts + walkSec);
    if (!b) continue;
    const sched = (a.sched_ride_sec || 0) + walkSec + (b.sched_ride_sec || 0);
    out.push({ legs: [a, b], board_ts: a.board_ts, arrive_ts: b.arrive_ts, total_sec: b.arrive_ts - now, ride_sec: b.arrive_ts - a.board_ts,
      wait_at_transfer_sec: b.board_ts - a.arrive_ts, connection_margin_sec: b.board_ts - a.arrive_ts - walkSec, walk_sec: walkSec,
      sched_ride_sec: sched, ride_vs_sched_sec: b.arrive_ts - a.board_ts - sched, next_if_missed_sec: (() => { const n = seconds.find(s => s.board_ts > b.board_ts); return n ? n.board_ts - b.board_ts : null; })() });
  }
  // a later first train that reaches the same connection is dominated
  const seen = new Set();
  return out.filter(o => { const k = o.legs[1].trip_id; if (seen.has(k)) return false; seen.add(k); return true; }).sort((x, y) => x.arrive_ts - y.arrive_ts).slice(0, maxN);
}

// ---------------------------------------------------------------- station graph: paths with up to one transfer
const parentOf = sid => sid.replace(/[NS]$/, "");
/** Stations (complexes) from the exported lines and transfers: Map(id -> {id, name, routes, members: [{key, route, dir, stop, idx}]}). */
export function stationIndex(schedule) {
  const root = new Map();
  const find = x => { if (!root.has(x)) root.set(x, x); let r = x; while (root.get(r) !== r) r = root.get(r); root.set(x, r); return r; };
  const union = (a, b) => { const ra = find(a), rb = find(b); if (ra !== rb) root.set(ra, rb); };
  for (const [key, ln] of Object.entries(schedule.lines || {})) for (const sid of ln.stops) { find(parentOf(sid)); for (const o of (schedule.transfers || {})[sid] || []) union(parentOf(sid), parentOf(o.stop)); }
  const stations = new Map();
  for (const [key, ln] of Object.entries(schedule.lines || {})) {
    const [route, dir] = key.split("_");
    ln.stops.forEach((sid, idx) => { const id = find(parentOf(sid)); let st = stations.get(id); if (!st) { st = { id, names: new Map(), routes: new Set(), members: [] }; stations.set(id, st); }
      st.names.set(ln.names[idx], (st.names.get(ln.names[idx]) || 0) + 1); st.routes.add(route); st.members.push({ key, route, dir, stop: sid, idx }); });
  }
  for (const st of stations.values()) { st.name = [...st.names.entries()].sort((a, b) => b[1] - a[1])[0][0]; st.routes = [...st.routes].sort(); delete st.names; }
  return { stations, stationOf: sid => find(parentOf(sid)) };
}

/** Viable paths from station o to station d: direct on a shared line, or one transfer at a downstream station. Parallel routes
 *  over the same stops are merged into one option (leg.keys lists them). Returns options sorted by scheduled time. */
export function enumeratePaths(schedule, index, oId, dId, maxOptions = 8) {
  const { stations, stationOf } = index; const o = stations.get(oId), d = stations.get(dId); if (!o || !d) return [];
  const destByKey = new Map(d.members.map(m => [m.key, m]));
  const raw = [], directRoutes = new Set();
  for (const m1 of o.members) { const dm = destByKey.get(m1.key); if (dm && dm.idx > m1.idx) directRoutes.add(m1.route); }
  for (const m1 of o.members) {
    const L1 = schedule.lines[m1.key]; const dm = destByKey.get(m1.key);
    if (dm && dm.idx > m1.idx) raw.push({ legs: [{ key: m1.key, from: m1.stop, fromIdx: m1.idx, to: dm.stop, toIdx: dm.idx }], transfer: null });
    if (directRoutes.has(m1.route)) continue;              // a line that goes there directly: no point changing off it
    for (let x = m1.idx + 1; x < L1.stops.length; x++) {
      const xs = L1.stops[x]; const xst = stationOf(xs); if (xst === oId) continue;
      if (xst === dId) break;                              // riding through the destination and doubling back is never a path
      for (const opt of (schedule.transfers || {})[xs] || []) {
        const dm2 = destByKey.get(opt.line); if (!dm2 || opt.line.split("_")[0] === m1.route) continue;
        const L2 = schedule.lines[opt.line]; const x2 = L2.stops.indexOf(opt.stop); if (x2 < 0 || dm2.idx <= x2) continue;
        if (L2.stops.slice(x2 + 1, dm2.idx).some(s => stationOf(s) === oId)) continue;   // the second leg passes back through the origin
        raw.push({ legs: [{ key: m1.key, from: m1.stop, fromIdx: m1.idx, to: xs, toIdx: x }, { key: opt.line, from: opt.stop, fromIdx: x2, to: dm2.stop, toIdx: dm2.idx }], transfer: { stop: xs, stop2: opt.stop, station: stations.get(xst) ? stations.get(xst).name : xs, walk_sec: opt.min_sec ?? 120 } });
      }
    }
  }
  // merge parallel routes: same stop pattern (from/to per leg), different routes
  const merged = new Map();
  for (const p of raw) {
    const sig = p.legs.map(l => `${l.from}>${l.to}`).join("|");
    let m = merged.get(sig);
    if (!m) { m = { id: sig, legs: p.legs.map(l => ({ from: l.from, to: l.to, keys: [], routes: [], idx: {} })), transfer: p.transfer }; merged.set(sig, m); }
    p.legs.forEach((l, i) => { if (!m.legs[i].keys.includes(l.key)) { m.legs[i].keys.push(l.key); m.legs[i].routes.push(l.key.split("_")[0]); m.legs[i].idx[l.key] = [l.fromIdx, l.toIdx]; } });
  }
  const out = [...merged.values()];
  for (const m of out) {
    m.legs.forEach(l => { l.sched_ride_sec = Math.min(...l.keys.map(k => runBetween(schedule.lines[k], l.idx[k][0], l.idx[k][1]) ?? Infinity)); if (!isFinite(l.sched_ride_sec)) l.sched_ride_sec = null; l.n_stops = Math.min(...l.keys.map(k => l.idx[k][1] - l.idx[k][0])); });
    m.sched_sec = m.legs.reduce((a, l) => a + (l.sched_ride_sec || 0), 0) + (m.transfer ? m.transfer.walk_sec : 0);
    m.label = m.legs.map(l => l.routes.join("/")).join(" → ") + (m.transfer ? ` at ${m.transfer.station}` : " direct");
  }
  return out.sort((a, b) => a.sched_sec - b.sched_sec).slice(0, maxOptions);
}

/** Stations reachable from station oId directly or with one transfer:
 *  Map(stationId -> {how: "direct"|"transfer", direct: [routes], via: [{r1, r2s: [routes], station}]}). */
export function reachableStations(schedule, index, oId) {
  const { stations, stationOf } = index; const o = stations.get(oId); const out = new Map(); if (!o) return out;
  const entry = st => { let e = out.get(st); if (!e) { e = { how: "transfer", direct: [], via: new Map() }; out.set(st, e); } return e; };
  for (const m1 of o.members) {
    const L1 = schedule.lines[m1.key];
    for (let x = m1.idx + 1; x < L1.stops.length; x++) {
      const st = stationOf(L1.stops[x]); if (st !== oId) { const e = entry(st); e.how = "direct"; if (!e.direct.includes(m1.route)) e.direct.push(m1.route); }
      const xName = stations.get(st) ? stations.get(st).name : L1.stops[x];
      for (const opt of (schedule.transfers || {})[L1.stops[x]] || []) { const r2 = opt.line.split("_")[0]; if (r2 === m1.route) continue; const L2 = schedule.lines[opt.line]; const x2 = L2 ? L2.stops.indexOf(opt.stop) : -1; if (x2 < 0) continue;
        for (let y = x2 + 1; y < L2.stops.length; y++) { const st2 = stationOf(L2.stops[y]); if (st2 === oId || st2 === st) continue; const e = entry(st2); const k = `${m1.route}|${st}`; let v = e.via.get(k); if (!v) { v = { r1: m1.route, r2s: [], station: xName }; e.via.set(k, v); } if (!v.r2s.includes(r2)) v.r2s.push(r2); } }
    }
  }
  for (const e of out.values()) { e.via = [...e.via.values()].filter(v => !e.direct.includes(v.r1)); e.direct.sort(); }
  return out;
}

/** Scheduled headway (s) of the routes of a leg at its origin stop around ``now`` from the per-line schedules (client_lines.json). */
export function schedHeadwayAt(schedule, lineSched, keys, stop, now, windowSec = 1800) {
  let rate = 0;
  for (const k of keys) {
    const line = schedule.lines[k], i = line.stops.indexOf(stop); const entries = lineSched[k] || []; if (i < 0 || !entries.length) continue;
    let n = 0;
    for (const [, li, ts] of entries) { if (li < i) continue; const run = runBetween(line, i, li); if (run == null) continue; const at = ts - run; if (Math.abs(at - now) <= windowSec) n++; }
    if (n >= 1) rate += n / (2 * windowSec);
  }
  return rate > 0 ? 1 / rate : null;
}

/** Live trips for a merged leg (several parallel routes): each route's board with its own line indices, merged by boarding time. */
export function legTrips(boards, schedule, leg, now, maxN = 6) {
  const out = [];
  for (const k of leg.keys) { const lb = boards[k], line = schedule.lines[k]; if (!lb || !line) continue; const [fi, ti] = leg.idx[k];
    for (const t of segmentTrips(lb, line, fi, ti, now, maxN)) out.push({ ...t, key: k }); }
  return out.sort((a, b) => a.board_ts - b.board_ts).slice(0, maxN);
}

/** Live itineraries for a path option (1 or 2 legs). */
export function pathTrips(boards, schedule, option, now, maxN = 5) {
  if (option.legs.length === 1) return legTrips(boards, schedule, option.legs[0], now, maxN + 4).map(t => ({ legs: [t], board_ts: t.board_ts, arrive_ts: t.arrive_ts, total_sec: t.arrive_ts - now, walk_sec: 0, sched_ride_sec: option.sched_sec, ride_vs_sched_sec: t.ride_sec - option.sched_sec }))
    .sort((x, y) => x.arrive_ts - y.arrive_ts).slice(0, maxN);   // an express boarding later can still arrive first
  const walk = option.transfer.walk_sec;
  const firsts = legTrips(boards, schedule, option.legs[0], now, maxN + 2), seconds = legTrips(boards, schedule, option.legs[1], now, 40);
  const out = [], seen = new Set();
  for (const a of firsts) {
    const b = seconds.find(s => s.board_ts >= a.arrive_ts + walk); if (!b || seen.has(b.trip_id)) continue; seen.add(b.trip_id);
    const nxt = seconds.find(s => s.board_ts > b.board_ts);
    out.push({ legs: [a, b], board_ts: a.board_ts, arrive_ts: b.arrive_ts, total_sec: b.arrive_ts - now, walk_sec: walk, wait_at_transfer_sec: b.board_ts - a.arrive_ts, connection_margin_sec: b.board_ts - a.arrive_ts - walk,
      next_if_missed_sec: nxt ? nxt.board_ts - b.board_ts : null, sched_ride_sec: option.sched_sec, ride_vs_sched_sec: (b.arrive_ts - a.board_ts) - option.sched_sec });
  }
  return out.sort((x, y) => x.arrive_ts - y.arrive_ts).slice(0, maxN);
}

/** Feeds needed for the configured journeys. */
export const journeyFeeds = schedule => [...new Set((schedule.journeys || []).flatMap(j => j.legs.flatMap(l => l.routes.map(r => (schedule.route_feeds || {})[r]))).filter(Boolean))];

/** Itineraries for every configured journey straight from the feeds: board the next train of the leg's routes at the
 *  origin, ride to the leg's destination using that train's own ETA there (calibrated by ``model`` when present),
 *  walk the transfer, repeat. */
export function planJourneys(schedule, feeds, now, maxOptions = 4, model = null) {
  const C = { hold_sec: 150, stall_slack_sec: 120, ...(schedule.constants || {}) };
  const trips = [], vehicles = new Map();
  for (const fd of Object.values(feeds)) { for (const tu of fd.trips) if (tu.trip && tu.trip.trip_id && tu.stops.length) trips.push(tu); for (const v of fd.vehicles) if (v.trip && v.trip.trip_id) vehicles.set(vehKey(v.trip), v); }
  const state = tu => {   // holding / stalled from the vehicle, if any
    const veh = vehicles.get(vehKey(tu.trip)); if (!(veh && veh.stop_id && veh.timestamp && veh.timestamp <= now + 60)) return null;
    const since = Math.max(0, now - veh.timestamp), status = veh.status || "IN_TRANSIT_TO";
    const line = schedule.lines[`${tu.trip.route_id}_${(tu.stops[0].stop_id || "").slice(-1)}`]; const j = line ? line.stops.indexOf(veh.stop_id) : -1;
    const rs = lineRunSec(line, now);
    const run = j > 0 && line ? rs[j - 1] : null;
    return { status, stop_id: veh.stop_id, stop_name: j >= 0 ? line.names[j] : veh.stop_id, since_sec: since, expected_run_sec: run ?? null,
      holding: status === "STOPPED_AT" && since >= C.hold_sec && j !== 0 && !(line && j === line.stops.length - 1),
      stalled: status !== "STOPPED_AT" && run != null && since > run + C.stall_slack_sec };
  };
  const modelPredict = (tu, fromStop, toStop, boardFeed, arriveFeed, st) => {
    if (!model) return null;
    const route = tu.trip.route_id, dir = (tu.stops[0].stop_id || "").slice(-1);
    const line = schedule.lines[`${route}_${dir}`] || { stops: [], run_sec: [] };
    const timetable = isTimetableTrip(tu.stops.map(s => s.arrival ?? s.departure));
    const idxMap = new Map((line.stops || []).map((s, q) => [s, q]));
    const fi = idxMap.get(fromStop), ti = idxMap.get(toStop);
    const pts = [];
    if (fi != null && ti != null && ti > fi) {
      for (const s of tu.stops) { const q = idxMap.get(s.stop_id), t = s.arrival ?? s.departure; if (q != null && t != null) pts.push([q, t]); }
    }
    const useLine = pts.length >= 2 && pts.some(p => p[0] === fi) && pts.some(p => p[0] === ti);
    const pTrain = {
      trip_id: tu.trip.trip_id, route, next_idx: useLine ? pts[0][0] : 0,
      points: useLine ? pts : [[0, boardFeed], [1, arriveFeed]],
      lateness_sec: null, effective_lateness_sec: null, sched_ts: null, timetable,
      position: st ? { status: st.status, since_sec: st.since_sec, holding: !!st.holding, stalled: !!st.stalled, expected_run_sec: st.expected_run_sec ?? null } : null,
    };
    const pr = predictTrain(pTrain, useLine ? line : { stops: [], run_sec: [] }, model, now, "baseline");
    const pf = pr.points.find(p => p.idx === (useLine ? fi : 0));
    const pt = pr.points.find(p => p.idx === (useLine ? ti : 1));
    if (!pf || !pt) return null;
    const board = pf.eta_ts, arrive = Math.max(board + 30, pt.eta_ts);
    return { board_ts: board, arrive_ts: arrive, board_lo_ts: pf.lo_ts, arrive_lo_ts: pt.lo_ts, arrive_hi_ts: pt.hi_ts, hold_extra_sec: pr.hold_extra_sec };
  };
  // trains serving (from -> to) for a leg: [board_ts, arrive_ts, trip]
  const rides = (leg, notBefore) => {
    const out = [];
    for (const tu of trips) {
      if (!leg.routes.includes(tu.trip.route_id)) continue;
      const i = tu.stops.findIndex(s => s.stop_id === leg.from_stop); if (i < 0) continue;
      const k = tu.stops.findIndex((s, q) => q > i && s.stop_id === leg.to_stop); if (k < 0) continue;
      const boardFeed = tu.stops[i].departure ?? tu.stops[i].arrival, arriveFeed = tu.stops[k].arrival ?? tu.stops[k].departure;
      if (boardFeed == null || arriveFeed == null) continue;
      const st = state(tu);
      const mp = modelPredict(tu, leg.from_stop, leg.to_stop, boardFeed, arriveFeed, st);
      const board = mp ? mp.board_ts : boardFeed, arrive = mp ? mp.arrive_ts : arriveFeed;
      if (board < notBefore) continue;
      const veh = vehicles.get(vehKey(tu.trip));
      // a trip still in the yard is listed with its timetable: usable, but shown as not departed
      const started = !!(veh && veh.stop_id && veh.timestamp && veh.timestamp <= now + 60) || tu.trip.is_assigned === true;
      out.push({ board_ts: board, arrive_ts: arrive, feed_board_ts: boardFeed, feed_arrive_ts: arriveFeed, mp, st, tu, started });
    }
    return out.sort((a, b) => a.board_ts - b.board_ts);
  };
  const journeys = [];
  for (const j of schedule.journeys || []) {
    const options = [];
    for (const first of rides(j.legs[0], now).slice(0, maxOptions)) {
      const legs = []; let t = now, ok = true;
      for (let li = 0; li < j.legs.length; li++) {
        const leg = j.legs[li], transfer = li ? (leg.transfer_min || 0) * 60 : 0;
        const ride = li === 0 ? first : rides(leg, t + transfer)[0];
        if (!ride) { ok = false; break; }
        const st = ride.st, desc = ride.tu.trip, mp = ride.mp;
        legs.push({ route: desc.route_id, trip_id: desc.trip_id, train_id: desc.train_id, started: ride.started, from_name: leg.from_name, to_name: leg.to_name, board_ts: ride.board_ts, arrive_ts: ride.arrive_ts,
          wait_sec: ride.board_ts - t - transfer, transfer_sec: transfer, ride_sec: ride.arrive_ts - ride.board_ts, position: st, holding: !!(st && st.holding), stalled: !!(st && st.stalled),
          connection_margin_sec: li ? ride.board_ts - t - transfer : null,
          ...(mp ? { ride_source: "client_model", feed_board_ts: ride.feed_board_ts, feed_arrive_ts: ride.feed_arrive_ts, arrive_lo_ts: mp.arrive_lo_ts, arrive_hi_ts: mp.arrive_hi_ts } : {}) });
        t = ride.arrive_ts;
      }
      if (!ok) continue;
      const warnings = legs.filter(l => l.holding || l.stalled).map(l => `${l.route} train ${(l.train_id || l.trip_id).trim()} is ${l.holding ? "holding" : "stalled"} at ${l.position.stop_name}`);
      const tight = legs.filter(l => l.connection_margin_sec != null && l.connection_margin_sec < 120).map(l => `tight connection at ${l.from_name}: ${Math.round(l.connection_margin_sec / 60)} min`);
      const lastLeg = legs[legs.length - 1];
      options.push({ depart_ts: legs[0].board_ts, arrive_ts: t, total_sec: t - now, routes: legs.map(l => l.route), legs, warnings: warnings.concat(tight),
        ...(lastLeg && lastLeg.arrive_lo_ts != null ? { total_lo_sec: Math.max(0, lastLeg.arrive_lo_ts - now), total_hi_sec: Math.max(t - now, lastLeg.arrive_hi_ts - now) } : {}) });
    }
    options.sort((a, b) => a.arrive_ts - b.arrive_ts);
    journeys.push({ id: j.id, label: j.label, options, best: options[0] || null });
  }
  return { now, journeys };
}

/** Poll the feeds every intervalMs and hand computed boards to onUpdate(board, schedule, feeds).
 *  feedKeys limits which feeds are polled (default: the feeds the monitored platforms need). */
export function createClientLive({ base, onUpdate, onError, intervalMs = 30000, fetchImpl = (u, o) => fetch(u, o), feedKeys = null, feedPeriodSec = 30 }) {
  let timer = null, schedule = null, model = null, running = false, busy = false, ticks = 0, alerts = null, alertsError = null, lastFeedTs = 0, staleRuns = 0;
  // The MTA republishes each feed about every feedPeriodSec; polling just after the next publication keeps the
  // board as fresh as the source allows. When a poll returns the previous timestamp, look again shortly.
  function nextDelay() {
    if (!lastFeedTs || (schedule && schedule.demo_now) || Date.now() / 1000 - lastFeedTs > 120) return intervalMs;
    if (staleRuns > 0 && staleRuns <= 4) return 5000;
    return Math.max(4000, Math.min(intervalMs, (lastFeedTs + feedPeriodSec + 1.5) * 1000 - Date.now()));
  }
  async function tick() {
    if (busy) return; busy = true;
    try {
      if (!schedule) { const r = await fetchImpl(base + "client_schedule.json", { cache: "no-store" }); if (!r.ok) throw new Error(`client_schedule.json: HTTP ${r.status}`); schedule = await r.json();
        try { const rm = await fetchImpl(base + "client_model.json", { cache: "no-store" }); if (rm && rm.ok) model = await rm.json(); } catch (e) { model = null; }   // the prediction engine's tables (optional)
      }
      const now = schedule.demo_now || Date.now() / 1000, feeds = {}, info = [];
      const wanted = (typeof feedKeys === "function" ? feedKeys(schedule) : feedKeys) || schedule.target_feeds || Object.keys(schedule.feeds);
      const keys = wanted.filter(k => schedule.feeds[k]);
      if (!keys.length) throw new Error("no feed available for this page in data/client_schedule.json");
      await Promise.all(keys.map(async key => {
        const url = schedule.feeds[key], t0 = Date.now();
        const r = await fetchImpl(/^https?:/.test(url) ? url : base + url, { cache: "no-store" }); if (!r.ok) throw new Error(`${key}: HTTP ${r.status}`);
        const fd = parseFeed(new Uint8Array(await r.arrayBuffer())); feeds[key] = fd;
        info.push({ key, feed_ts: fd.timestamp, trips: fd.trips.length, vehicles: fd.vehicles.length, ms: Date.now() - t0 });
      }));
      const board = computeBoard(schedule, feeds, now, model); board.feeds = info.sort((a, b) => a.key.localeCompare(b.key)); board.schedule_generated_at = schedule.generated_at; board.demo = !!schedule.demo_now; board.model = model;
      const maxTs = Math.max(0, ...info.map(x => x.feed_ts || 0)); board.fresh = !(lastFeedTs && maxTs <= lastFeedTs); staleRuns = board.fresh ? 0 : staleRuns + 1; lastFeedTs = Math.max(lastFeedTs, maxTs);
      board.feed_ts = maxTs || null; board.next_poll_ms = nextDelay();
      if (schedule.alerts_url && !schedule.demo_now && (ticks % 4 === 0 || alerts == null)) {   // the alerts document is large: every 2 minutes
        try { const r = await fetchImpl(schedule.alerts_url, { cache: "no-store" }); if (r.ok) { alerts = parseAlerts(await r.json(), now); alertsError = null; } else { alertsError = `HTTP ${r.status}`; alerts = alerts || []; } }
        catch (e) { alertsError = String(e.message || e); alerts = alerts || []; }   // retry on the regular cadence, not every tick
      }
      ticks++;
      board.alerts = alerts; board.alerts_error = alertsError;
      await onUpdate(board, schedule, feeds);
    } catch (e) { if (onError) onError(e); }
    finally { busy = false; }
  }
  function arm() { if (!running) return; timer = setTimeout(async () => { await tick(); arm(); }, nextDelay()); }
  return {
    start() { if (running) return; running = true; tick().then(arm); },
    stop() { running = false; if (timer) clearTimeout(timer); timer = null; },
    refresh: tick, get running() { return running; }, get nextDelayMs() { return nextDelay(); },
  };
}

// ---------------------------------------------------------------- client prediction engine
// Port of mta_delay_insights/realtime/client_model.py (predict_train / predict_line); tested against it.
export const HORIZON_EDGES = [0, 120, 300, 600, 1200, 2400, 3600];
export const MIN_STOP_GAP_SEC = 30;
export const PREDICT_SCENARIOS = ["baseline", "hold_persists", "clears_now"];
const PRIOR_HOLD = { expected: 300, p50: 180, p90: 720, clears_2min: 0.35 };
export const priorSpread = h => [-45 - 0.05 * h, 60 + 0.15 * h];
export function horizonIndex(h) { for (let i = 0; i < HORIZON_EDGES.length - 1; i++) if (HORIZON_EDGES[i] <= h && h < HORIZON_EDGES[i + 1]) return i; return h < 0 ? 0 : HORIZON_EDGES.length - 2; }
/** The feed is only playing the timetable for a trip (client_model.is_timetable_trip): its next stop times all sit
 *  on the timetable's half-minute grid, three of them (or every one, two at least, when fewer remain). */
export const TIMETABLE_GRID_SEC = 30, TIMETABLE_MIN_STOPS = 3;
export function isTimetableTrip(times) {
  const ts = (times || []).filter(t => t != null).slice(0, TIMETABLE_MIN_STOPS);
  return ts.length >= 2 && ts.every(t => Number(t) % TIMETABLE_GRID_SEC === 0);
}
export function calibrationAt(model, route, h, timetable = false) {
  let cal = (model && model.eta_calibration) || {}; const i = horizonIndex(h);
  if (timetable && cal.timetable && cal.timetable.all) cal = cal.timetable;
  const table = (cal.by_route && cal.by_route[route]) || cal.all;
  if (table && i < table.length) return table[i];
  const [p10, p90] = priorSpread(Math.max(0, h)); return { n: 0, bias: 0, p10, p90 };
}
export const BAND_NAMES = ["night", "am_peak", "midday", "pm_peak", "evening", "weekend_day", "weekend_night"];
/** Time band index for a New York local hour and weekday (Monday = 0); mirrors client_model.band_of_hour. */
export function bandOfHour(hour, weekday) {
  if (weekday >= 5) return (hour >= 7 && hour <= 21) ? 5 : 6;
  if (hour < 6) return 0; if (hour <= 9) return 1; if (hour <= 15) return 2; if (hour <= 19) return 3; return 4;
}
const NY_PARTS = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "numeric", hour12: false, weekday: "short" });
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
export function bandAt(ts) {
  let hour = 0, wd = 0;
  for (const p of NY_PARTS.formatToParts(new Date(ts * 1000))) { if (p.type === "hour") hour = Number(p.value) % 24; else if (p.type === "weekday") wd = Math.max(0, WEEKDAYS.indexOf(p.value)); }
  return BAND_NAMES[bandOfHour(hour, wd)];
}
export const DEFAULT_BLEND_RHO = 0.85;
/** Lateness-carry coefficients for k stops ahead: route × band, else route, else band, else all routes. */
export function carryAt(model, route, k, band = null) {
  const lc = (model && model.lateness_carry) || {};
  let t = band && lc.by_route_band && lc.by_route_band[route] ? lc.by_route_band[route][band] : null;
  if (!t) t = lc.by_route && lc.by_route[route];
  if (!t && band && lc.by_band) t = lc.by_band[band];
  if (!t) t = lc.all;
  if (!t || k < 1 || k > (t.slope || []).length) return null;
  const rstd = Number(t.resid_std[k - 1]);
  const p10Off = (t.p10_off && t.p10_off[k - 1] != null) ? Number(t.p10_off[k - 1]) : -1.28 * rstd;
  const p90Off = (t.p90_off && t.p90_off[k - 1] != null) ? Number(t.p90_off[k - 1]) : 1.28 * rstd;
  return { slope: t.slope[k - 1], intercept: t.intercept[k - 1], resid_std: rstd, p10_off: p10Off, p90_off: p90Off };
}
/** Centered k=1 segment excess offset (seconds) for ``fromStop -> toStop`` on ``route`` in ``band``, or 0. */
export function segmentExcessAt(model, route, fromStop, toStop, band = null) {
  const seg = (model && model.segment_excess) || null;
  if (!seg) return 0;
  const sk = `${fromStop}>${toStop}`;
  if (band && seg.by_route_band && seg.by_route_band[route] && seg.by_route_band[route][band] && seg.by_route_band[route][band][sk] != null) {
    return Number(seg.by_route_band[route][band][sk]);
  }
  if (seg.by_route && seg.by_route[route] && seg.by_route[route][sk] != null) return Number(seg.by_route[route][sk]);
  return 0;
}
/** Empirical error correlation rho between feed and state estimates at horizon k (default 0.85). */
export function blendRhoAt(model, k) {
  const raw = (model && model.blend_rho != null) ? model.blend_rho : (model && model.constants && model.constants.blend_rho != null ? model.constants.blend_rho : null);
  if (Array.isArray(raw)) return (k >= 1 && k <= raw.length && raw[k - 1] != null) ? Math.min(Math.max(Number(raw[k - 1]), 0), 0.99) : DEFAULT_BLEND_RHO;
  if (typeof raw === "number" && Number.isFinite(raw)) return Math.min(Math.max(raw, 0), 0.99);
  return DEFAULT_BLEND_RHO;
}
/** Expected / p50 / p90 remaining hold for a train held `elapsed` seconds (linear between the grid points). */
export function remainingHold(sv, elapsed) {
  const keys = ["expected", "p50", "p90", "clears_2min"];
  if (!sv || !sv.elapsed || !sv.elapsed.length) return { ...PRIOR_HOLD };
  const g = sv.elapsed; const pick = i => Object.fromEntries(keys.map(k => [k, sv[k][i]]));
  if (elapsed <= g[0]) return pick(0);
  if (elapsed >= g[g.length - 1]) return pick(g.length - 1);
  for (let i = 0; i < g.length - 1; i++) if (g[i] <= elapsed && elapsed < g[i + 1]) { const f = (elapsed - g[i]) / (g[i + 1] - g[i]); return Object.fromEntries(keys.map(k => [k, sv[k][i] + f * (sv[k][i + 1] - sv[k][i])])); }
  return pick(g.length - 1);
}
/** Unconstrained projection of one train over its remaining stops (see client_model.predict_train for the fields). */
export function predictTrain(train, line, model, now, scenario = "baseline") {
  const route = String(train.route || "");
  const pts = (train.points || []).filter(p => p[1] != null).map(p => [Number(p[0]), Number(p[1])]).sort((a, b) => a[0] - b[0]);
  const out = { trip_id: train.trip_id, points: [], hold_extra_sec: 0, knock_on_sec: 0, scenario };
  if (!pts.length) return out;
  const nextIdx = train.next_idx != null ? Number(train.next_idx) : pts[0][0];
  const timetable = !!train.timetable;   // the feed is only playing the timetable: its calibration, no carry, no hold
  const lat = train.lateness_sec, eff = train.effective_lateness_sec != null ? train.effective_lateness_sec : lat;
  const optimistic = (eff != null && lat != null && !timetable) ? Math.max(0, eff - lat) : 0;
  const band = bandAt(now);
  const run = (line && line.run_sec_by_band && line.run_sec_by_band[band] && line.run_sec_by_band[band].length) ? line.run_sec_by_band[band] : ((line && line.run_sec) || []);
  const stops = (line && line.stops) || [];
  const pos = train.position || {}; const held = !!(pos.holding || pos.stalled) && !timetable;
  let extra = 0;
  if (held) {
    let elapsed = Math.max(0, Number(pos.since_sec || 0));
    if (pos.stalled && !pos.holding) {
      const expRun = pos.expected_run_sec != null ? Number(pos.expected_run_sec) : (nextIdx > 0 && nextIdx - 1 < run.length && run[nextIdx - 1] != null ? Number(run[nextIdx - 1]) : 0);
      elapsed = Math.max(0, elapsed - expRun);
    }
    const rem = remainingHold(model && model.hold_survival, elapsed);
    extra = ({ baseline: rem.expected, hold_persists: rem.p90, clears_now: 0 })[scenario] ?? rem.expected;
  }
  out.hold_extra_sec = extra;
  const schedNext = train.sched_ts;
  let prevT = null, prevLo = null, prevHi = null;
  for (const [idx, feed] of pts) {
    const h = feed - now; const cal = calibrationAt(model, route, h, timetable);
    const biasF = Number(cal.bias), p10F = Number(cal.p10), p90F = Number(cal.p90);
    const etaF = feed + biasF + optimistic;
    const loOffF = p10F - biasF, hiOffF = p90F - biasF;
    const widthF = Math.max(hiOffF - loOffF, 1);
    const sdF = Math.max(widthF / 2.56, 1), varF = sdF * sdF;
    let eta = etaF, lo = feed + p10F + optimistic, hi = feed + p90F + optimistic, source = "feed";
    const k = idx - nextIdx;
    if (schedNext != null && eff != null && k >= 1 && !timetable) {
      let runSum = 0, ok = true;
      for (let s = nextIdx; s < idx; s++) { const r = s < run.length ? run[s] : null; if (r == null) { ok = false; break; } runSum += Number(r); }
      const carry = carryAt(model, route, k, band);
      if (ok && carry) {
        let segSum = 0;
        for (let s = nextIdx; s < idx; s++) if (s + 1 < stops.length) segSum += segmentExcessAt(model, route, stops[s], stops[s + 1], band);
        const schedD = Number(schedNext) + runSum;
        const etaS = schedD + Number(carry.intercept) + Number(carry.slope) * Number(eff) + segSum;
        const sdS = Math.max(Number(carry.resid_std), 1), varS = sdS * sdS;
        const w = varF / (varF + varS);
        eta = w * etaS + (1 - w) * etaF;
        const rho = blendRhoAt(model, k);
        const varB = w * w * varS + (1 - w) * (1 - w) * varF + 2 * w * (1 - w) * rho * sdS * sdF;
        const sdB = Math.sqrt(Math.max(varB, 1));
        const widthB = 2.56 * sdB;
        const loShareF = Math.max(0, -loOffF) / Math.max(hiOffF - loOffF, 1e-6);
        const loShareS = Math.max(0, -Number(carry.p10_off)) / Math.max(Number(carry.p90_off) - Number(carry.p10_off), 1e-6);
        const loShare = Math.min(Math.max(w * loShareS + (1 - w) * loShareF, 0.05), 0.95);
        lo = eta - loShare * widthB;
        hi = eta + (1 - loShare) * widthB;
        source = "blend";
      }
    }
    eta += extra; lo += extra; hi += extra;
    let t = Math.max(eta, now);
    if (prevT != null && t < prevT + MIN_STOP_GAP_SEC) t = prevT + MIN_STOP_GAP_SEC;
    const shift = t - eta;
    let loT = Math.max(now, Math.min(t, lo + shift));
    let hiT = Math.max(t, hi + shift);
    if (prevLo != null) loT = Math.max(loT, Math.min(t, prevLo));
    if (prevHi != null) hiT = Math.max(hiT, prevHi);
    out.points.push({ idx, feed_ts: feed, eta_ts: t, lo_ts: loT, hi_ts: hiT, source });
    prevT = t; prevLo = loT; prevHi = hiT;
  }
  return out;
}
/** All trains of one line direction, furthest along first, with the headway cascade applied. */
export function predictLine(trains, line, model, now, scenario = "baseline", minHeadwaySec = 90, horizonSec = 3600) {
  const firstTs = t => { const ts = (t.points || []).filter(p => p[1] != null).map(p => Number(p[1])); return ts.length ? Math.min(...ts) : now; };
  const order = [...trains].sort((a, b) => ((b.next_idx ?? 0) - (a.next_idx ?? 0)) || (firstTs(a) - firstTs(b)));
  const projs = []; const lastAt = new Map();
  for (const t of order) {
    const p = predictTrain(t, line, model, now, scenario); let shift = 0, knock = 0;
    for (const pt of p.points) {
      let want = pt.eta_ts + shift; const ahead = lastAt.get(pt.idx);
      if (ahead != null && want < ahead + minHeadwaySec) { const delta = ahead + minHeadwaySec - want; shift += delta; knock += delta; want = ahead + minHeadwaySec; }
      pt.eta_ts = want; pt.lo_ts += shift; pt.hi_ts += shift; lastAt.set(pt.idx, want);
    }
    p.knock_on_sec = knock; p.points = p.points.filter(pt => pt.eta_ts <= now + horizonSec + 900); projs.push(p);
  }
  const stops = line.stops || []; const perStop = []; let worst = null;
  for (let i = 0; i < stops.length; i++) {
    const arr = projs.flatMap(p => p.points.filter(pt => pt.idx === i && pt.eta_ts <= now + horizonSec).map(pt => pt.eta_ts)).sort((a, b) => a - b);
    const hws = arr.slice(1).map((b, j) => b - arr[j]); const gap = hws.length ? Math.max(...hws) : null;
    if (gap && (!worst || gap > worst.gap_sec)) worst = { gap_sec: gap, idx: i, at_ts: arr[hws.indexOf(gap) + 1] };
    perStop.push({ idx: i, n_arrivals: arr.length, next_ts: arr.length ? arr[0] : null, max_headway_sec: gap });
  }
  return { scenario, now, trains: projs, per_stop: perStop, worst_gap: worst, n_knock_on: projs.filter(p => p.knock_on_sec >= 60).length, knock_on_total_sec: projs.reduce((a, p) => a + p.knock_on_sec, 0) };
}
/** A lineBoard() train in the predictor's input form. */
export const predictorInput = lb => (lb.trains || []).map(t => ({ trip_id: t.trip_id, route: t.route, next_idx: t.next_idx, points: t.points.map(p => Array.isArray(p) ? [p[0], p[1]] : [p.idx, p.ts]),
  lateness_sec: t.lateness_sec, effective_lateness_sec: t.effective_lateness_sec, sched_ts: t.sched_ts, timetable: !!t.timetable,
  position: t.position ? { status: t.position.status, since_sec: t.position.since_sec, holding: !!t.position.holding, stalled: !!t.position.stalled, expected_run_sec: t.position.expected_run_sec ?? null } : null }));
/** Predictions for a board under every scenario that matters: baseline always, the hold scenarios when a train is held. */
export function predictBoard(lb, line, model, now) {
  const input = predictorInput(lb); const out = { baseline: predictLine(input, line, model, now, "baseline") };
  if (input.some(t => t.position && (t.position.holding || t.position.stalled))) { out.hold_persists = predictLine(input, line, model, now, "hold_persists"); out.clears_now = predictLine(input, line, model, now, "clears_now"); }
  return out;
}

/** Portable Tier 2 compact multi-quantile GBDT evaluator (format: vector_leaf_gbdt_q16).
 *  Mirrors mta_delay_insights/models/arrival.py:eval_compact_gbdt and Swift CompactGBDT.evaluate bit-for-bit.
 *  ``features`` may be a plain object ({name: value | null}) or an array ordered to match ``model.features``. */
export function evalCompactGBDT(model, features) {
  const featNames = model.features || [];
  const base = model.base_score || [0, 0, 0];
  const leafScale = Number(model.leaf_scale);
  const trees = model.trees || [];
  const cqrByK = model.cqr_by_k || {};
  const cqrGlobal = model.cqr_global || [0, 0];
  const kIdx = featNames.indexOf("k");
  const isArr = Array.isArray(features);
  const vals = new Float64Array(featNames.length);
  for (let i = 0; i < featNames.length; i++) {
    const raw = isArr ? features[i] : (features ? features[featNames[i]] : null);
    vals[i] = (raw == null || Number.isNaN(Number(raw))) ? NaN : Math.fround(Number(raw));
  }
  let s0 = Number(base[0]), s1 = Number(base[1]), s2 = Number(base[2]);
  for (let ti = 0; ti < trees.length; ti++) {
    const tr = trees[ti];
    const f = tr.f, t = tr.t, l = tr.l, r = tr.r, d = tr.d, w = tr.w;
    let node = 0;
    while (f[node] >= 0) {
      const v = vals[f[node]];
      if (v !== v) node = d[node] ? l[node] : r[node];
      else if (v < t[node]) node = l[node];
      else node = r[node];
    }
    const li = l[node] * 3;
    s0 += w[li] * leafScale;
    s1 += w[li + 1] * leafScale;
    s2 += w[li + 2] * leafScale;
  }
  let p10 = s0 <= s1 ? s0 : s1, p50 = s1, p90 = s2 >= s1 ? s2 : s1;
  let adj = cqrGlobal;
  if (kIdx >= 0 && vals[kIdx] === vals[kIdx]) {
    const hit = cqrByK[String(Math.trunc(vals[kIdx]))];
    if (hit && hit.length >= 2) adj = hit;
  }
  p10 = Math.min(p10 - Number(adj[0]), p50);
  p90 = Math.max(p90 + Number(adj[1]), p50);
  return { p10, p50, p90 };
}
