// A port of mta_delay_insights/collect/arrivals.py: observed arrivals from successive trip updates. A stop that
// was predicted for a trip at the last poll and is gone now has been served; the last prediction seen is the
// arrival. Every rule here mirrors the Python line for line (the parity fixtures hold it to that): served stops are
// emitted and ETA-sampled before the poll's own predictions update the tracked entries; the remaining stop order
// includes stops with no time while only timed stops are tracked; a trip unseen for two polls vanishes.

import { POLL_SEC, VANISH_SLACK_SEC, SAMPLE_STOPS_AHEAD } from "../config.js";
import { tripKey } from "../nyct.js";

const round2 = x => Math.round(x * 100) / 100;
export const MAX_POLL_GAP_SEC = 180;

export class ArrivalTracker {
  constructor({ stopsOfInterest = null, pollIntervalSec = POLL_SEC, vanishSlackSec = VANISH_SLACK_SEC, sampleStops = undefined, maxGapSec = MAX_POLL_GAP_SEC } = {}) {
    this.stopsOfInterest = stopsOfInterest ? new Set(stopsOfInterest) : null;
    this.pollIntervalSec = pollIntervalSec;
    this.vanishSlackSec = vanishSlackSec;
    this.maxGapSec = maxGapSec;
    // Python: sample_stops=None means "the stops of interest"; a set (even empty) means that set
    this.sampleStops = sampleStops === undefined || sampleStops === null ? null : new Set(sampleStops);
    this.state = new Map();          // trip_key -> Map(stop_id -> TrackedStop)
    this.tripLastSeen = new Map();   // trip_key -> ts
    this.tripOrder = new Map();      // trip_key -> remaining stop order at the last poll
    this.samples = [];
    this.lastPollTs = null;
  }

  /** Ingest one poll's trip-update rows; returns the arrivals observed since the last one. */
  update(predictions, snapshotTs) {
    if (this.lastPollTs !== null && snapshotTs - this.lastPollTs > this.maxGapSec) {
      this.state.clear();
      this.tripLastSeen.clear();
      this.tripOrder.clear();
    }
    this.lastPollTs = snapshotTs;
    const emitted = [];
    const seen = new Set();
    // groupby (trip_id, start_date) in order of first appearance, rows in feed order
    const groups = new Map();
    for (const row of predictions) {
      const sd = row.start_date == null ? null : row.start_date;
      const key = tripKey(row.trip_id, sd);
      let g = groups.get(key);
      if (!g) { g = { trip_id: row.trip_id, start_date: sd, rows: [] }; groups.set(key, g); }
      g.rows.push(row);
    }
    for (const [key, g] of groups) {
      seen.add(key);
      this.tripLastSeen.set(key, snapshotTs);
      let tracked = this.state.get(key);
      if (!tracked) { tracked = new Map(); this.state.set(key, tracked); }
      const orderNow = g.rows.map(r => r.stop_id);
      const current = new Set(orderNow);
      const prevOrder = this.tripOrder.get(key) || [];
      let served = [];
      if (prevOrder.length > 0) {
        const firstKeep = prevOrder.findIndex(sid => current.has(sid));
        if (firstKeep >= 0) {
          served = prevOrder.slice(0, firstKeep);
          for (let k = firstKeep; k < prevOrder.length; k++) {
            const sid = prevOrder[k];
            if (!current.has(sid)) tracked.delete(sid);
          }
        } else {
          for (const sid of prevOrder) {
            const tOld = tracked.get(sid);
            if (tOld !== undefined && tOld.last_pred_ts <= snapshotTs + this.vanishSlackSec) served.push(sid);
            else tracked.delete(sid);
          }
        }
      }
      const servedSet = new Set(served);
      for (const sid of [...tracked.keys()]) {
        if (!current.has(sid) && !servedSet.has(sid)) tracked.delete(sid);
      }
      for (const stopId of served) {
        const ts = tracked.get(stopId);
        if (ts !== undefined) {
          tracked.delete(stopId);
          emitted.push(this._emit(ts, snapshotTs, "rt_dropoff"));
          this._sample(key, stopId, ts, prevOrder, tracked, snapshotTs);
        } else {
          this._sample(key, stopId, null, prevOrder, tracked, snapshotTs);
        }
      }
      this.tripOrder.set(key, orderNow);
      const rows = this.stopsOfInterest ? g.rows.filter(r => this.stopsOfInterest.has(r.stop_id)) : g.rows;
      for (const row of rows) {
        if (row.arrival_ts == null || Number.isNaN(row.arrival_ts)) continue;
        const t = tracked.get(row.stop_id);
        const dep = row.departure_ts == null || Number.isNaN(row.departure_ts) ? null : Number(row.departure_ts);
        if (t === undefined) {
          tracked.set(row.stop_id, {
            trip_key: key, trip_id: g.trip_id, route_id: row.route_id, start_date: g.start_date,
            direction: row.direction ?? null, stop_id: row.stop_id, first_seen_ts: snapshotTs,
            last_seen_ts: snapshotTs, first_pred_ts: Number(row.arrival_ts), last_pred_ts: Number(row.arrival_ts),
            last_dep_ts: dep, n_predictions: 1,
            train_id: typeof row.train_id === "string" ? row.train_id : null,
            sched_track: typeof row.sched_track === "string" ? row.sched_track : null,
            actual_track: typeof row.actual_track === "string" ? row.actual_track : null,
          });
        } else {
          t.last_seen_ts = snapshotTs;
          t.last_pred_ts = Number(row.arrival_ts);
          t.last_dep_ts = dep;
          t.n_predictions += 1;
          if (typeof row.actual_track === "string") t.actual_track = row.actual_track;
          if (typeof row.sched_track === "string" && !t.sched_track) t.sched_track = row.sched_track;
          if (typeof row.train_id === "string" && !t.train_id) t.train_id = row.train_id;
        }
      }
    }
    // trips that vanished: their remaining stops were probably served (trip ended) if their predicted time has
    // passed; otherwise treated as cancelled
    for (const key of [...this.state.keys()]) {
      if (seen.has(key)) continue;
      const lastSeen = this.tripLastSeen.has(key) ? this.tripLastSeen.get(key) : snapshotTs;
      if (snapshotTs - lastSeen < this.pollIntervalSec * 2) continue;   // one missed poll tolerated
      for (const ts of this.state.get(key).values()) {
        if (ts.last_pred_ts <= snapshotTs + this.vanishSlackSec) emitted.push(this._emit(ts, snapshotTs, "trip_vanished"));
      }
      this.state.delete(key);
      this.tripLastSeen.delete(key);
      this.tripOrder.delete(key);
    }
    return emitted;
  }

  /** When the train serves ``atStop``, the ETA it was showing for the stops ahead (the previous poll's). */
  _sample(key, atStop, served, prevOrder, tracked, now) {
    const i = prevOrder.indexOf(atStop);
    if (i < 0) return;
    const atTs = served !== null ? (now != null ? Math.min(served.last_pred_ts, Number(now)) : served.last_pred_ts) : Number(now);
    let route = served !== null ? served.route_id : null;
    if (served === null) { for (const t of tracked.values()) { route = t.route_id; break; } }
    const keep = this.sampleStops !== null ? this.sampleStops : this.stopsOfInterest;
    for (const k of SAMPLE_STOPS_AHEAD) {
      const j = i + k;
      if (j >= prevOrder.length) break;
      const sid = prevOrder[j];
      if (keep !== null && !keep.has(sid)) continue;
      const t = tracked.get(sid);
      if (t === undefined || t.last_pred_ts < atTs) continue;
      this.samples.push({ trip_key: key, route_id: route, stop_id: sid, at_stop: atStop, at_ts: atTs, stops_ahead: k, eta_ts: t.last_pred_ts });
    }
  }

  takeSamples() { const out = this.samples; this.samples = []; return out; }

  _emit(ts, snapshotTs, source) {
    const arrival = Math.min(ts.last_pred_ts, snapshotTs);
    const staleness = snapshotTs - ts.last_seen_ts;
    let conf = 1.0;
    if (source === "trip_vanished") conf = 0.6;
    if (staleness > 2 * this.pollIntervalSec) conf -= 0.2;
    if (ts.n_predictions < 2) conf -= 0.2;
    if (ts.last_pred_ts - ts.last_seen_ts > 4 * this.pollIntervalSec) conf -= 0.3;
    return {
      trip_key: ts.trip_key, trip_id: ts.trip_id, route_id: ts.route_id, start_date: ts.start_date,
      direction: ts.direction, stop_id: ts.stop_id, arrival_ts: arrival, departure_ts: ts.last_dep_ts, source,
      first_seen_ts: ts.first_seen_ts, last_seen_ts: ts.last_seen_ts, first_pred_ts: ts.first_pred_ts,
      n_predictions: ts.n_predictions, pred_drift_sec: ts.last_pred_ts - ts.first_pred_ts,
      confidence: Math.max(0, round2(conf)), train_id: ts.train_id, sched_track: ts.sched_track, actual_track: ts.actual_track,
    };
  }

  pending() { let n = 0; for (const m of this.state.values()) n += m.size; return n; }

  /** Tracked stops whose predicted time has passed, at the end of a bounded run: source "flush", confidence ≤ 0.7. */
  flush(now) {
    const emitted = [];
    for (const key of [...this.state.keys()]) {
      const tracked = this.state.get(key);
      for (const [stopId, ts] of [...tracked]) {
        if (ts.last_pred_ts <= now) {
          const row = this._emit(ts, now, "flush");
          row.confidence = Math.max(0, Math.min(row.confidence, 0.7));
          emitted.push(row);
          tracked.delete(stopId);
        }
      }
      if (tracked.size === 0) this.state.delete(key);
    }
    return emitted;
  }

  // ---- persistence (plain JSON) so a Durable Object restart loses nothing
  toState() {
    return {
      state: [...this.state].map(([k, m]) => [k, [...m.values()]]),
      tripLastSeen: [...this.tripLastSeen],
      tripOrder: [...this.tripOrder],
      samples: this.samples,
      lastPollTs: this.lastPollTs,
    };
  }

  static fromState(s, opts = {}) {
    const t = new ArrivalTracker(opts);
    if (!s) return t;
    for (const [k, list] of s.state || []) t.state.set(k, new Map(list.map(x => [x.stop_id, x])));
    for (const [k, v] of s.tripLastSeen || []) t.tripLastSeen.set(k, v);
    for (const [k, v] of s.tripOrder || []) t.tripOrder.set(k, v);
    t.samples = s.samples || [];
    t.lastPollTs = s.lastPollTs ?? null;
    return t;
  }
}
