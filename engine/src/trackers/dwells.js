// Ports of mta_delay_insights/collect/dwells.py: dwells (runs of STOPPED_AT polls at a stop), holds (dwells of
// HOLD_SEC or more anywhere), and realized segment run times from the vehicle state transitions.

import { HOLD_SEC, SEGMENT_FORGET_SEC } from "../config.js";
import { tripKey } from "../nyct.js";

const isStr = v => typeof v === "string";
const numOrNull = v => (typeof v === "number" && !Number.isNaN(v) ? v : null);

export class DwellTracker {
  constructor({ stopsOfInterest = null, holdSec = HOLD_SEC } = {}) {
    this.stopsOfInterest = stopsOfInterest ? new Set(stopsOfInterest) : null;
    this.holdSec = holdSec;
    this.state = new Map();   // trip_key -> {route_id, direction, stop_id, first_ts, last_ts, polls}
  }

  update(vehicles, snapshotTs) {
    const out = [];
    const seen = new Set();
    for (const r of vehicles || []) {
      const key = tripKey(r.trip_id, r.start_date == null ? null : r.start_date);
      seen.add(key);
      const stopped = r.current_status === "STOPPED_AT" && isStr(r.stop_id) && r.stop_id !== "";
      const vts = numOrNull(r.vehicle_ts);
      let ts = vts !== null ? vts : snapshotTs;
      ts = Math.min(ts, snapshotTs);
      const cur = this.state.get(key);
      if (stopped) {
        if (cur !== undefined && cur.stop_id === r.stop_id) {
          cur.last_ts = Math.max(cur.last_ts, snapshotTs);
          cur.polls += 1;
          continue;
        }
        if (cur !== undefined) out.push(DwellTracker._emit(key, cur));
        this.state.set(key, { route_id: r.route_id ?? null, direction: r.direction ?? null, stop_id: r.stop_id, first_ts: ts, last_ts: snapshotTs, polls: 1 });
      } else if (cur !== undefined) {
        out.push(DwellTracker._emit(key, cur));
        this.state.delete(key);
      }
    }
    for (const key of [...this.state.keys()]) {
      if (!seen.has(key)) { out.push(DwellTracker._emit(key, this.state.get(key))); this.state.delete(key); }
    }
    return out.filter(d => this.stopsOfInterest === null || this.stopsOfInterest.has(d.stop_id) || (this.holdSec !== null && d.dwell_sec >= this.holdSec));
  }

  static _emit(key, s) {
    return { trip_key: key, route_id: s.route_id, direction: s.direction, stop_id: s.stop_id,
             stopped_from_ts: s.first_ts, stopped_to_ts: s.last_ts, dwell_sec: Math.max(0, s.last_ts - s.first_ts), polls: s.polls };
  }

  toState() { return { state: [...this.state] }; }
  static fromState(s, opts = {}) {
    const t = new DwellTracker(opts);
    for (const [k, v] of (s && s.state) || []) t.state.set(k, v);
    return t;
  }
}

/** Realized inter-station running times: ``IN_TRANSIT_TO X`` (stamped at departure from the previous stop) then
 *  ``STOPPED_AT X`` (stamped at arrival) gives the segment's run time at feed precision. */
export class SegmentTracker {
  constructor({ forgetSec = SEGMENT_FORGET_SEC } = {}) {
    this.forgetSec = forgetSec;
    this.state = new Map();   // trip_key -> {status, stop_id, ts, last_stopped, seen_ts}
  }

  update(vehicles, snapshotTs) {
    const rows = [];
    for (const r of vehicles || []) {
      const stop = isStr(r.stop_id) ? r.stop_id : null;
      const ts = numOrNull(r.vehicle_ts);
      if (!stop || ts === null || ts > snapshotTs + 60) continue;
      const status = isStr(r.current_status) ? r.current_status : "IN_TRANSIT_TO";
      const key = tripKey(r.trip_id, r.start_date == null ? null : r.start_date);
      const prev = this.state.get(key);
      if (prev !== undefined && status === "STOPPED_AT" && (prev.status === "IN_TRANSIT_TO" || prev.status === "INCOMING_AT")
          && prev.stop_id === stop && prev.last_stopped && prev.last_stopped !== stop && ts > prev.ts) {
        rows.push({ trip_key: key, route_id: r.route_id ?? null, direction: r.direction ?? null, from_stop: prev.last_stopped, to_stop: stop,
                    depart_ts: prev.ts, arrive_ts: ts, run_sec: ts - prev.ts });
      }
      let lastStopped = prev !== undefined ? prev.last_stopped : null;
      if (status === "STOPPED_AT") lastStopped = stop;
      else if (prev !== undefined && prev.status === "STOPPED_AT" && prev.stop_id !== stop) lastStopped = prev.stop_id;
      this.state.set(key, { status, stop_id: stop, ts, last_stopped: lastStopped, seen_ts: snapshotTs });
    }
    // not in the Python (which never forgets a trip): entries unseen for an hour leave, so the state stays bounded;
    // a trip gone that long has ended, so no run could still be emitted from it
    if (this.forgetSec) {
      for (const [key, s] of this.state) if (snapshotTs - (s.seen_ts ?? snapshotTs) > this.forgetSec) this.state.delete(key);
    }
    return rows;
  }

  toState() { return { state: [...this.state] }; }
  static fromState(s, opts = {}) {
    const t = new SegmentTracker(opts);
    for (const [k, v] of (s && s.state) || []) t.state.set(k, v);
    return t;
  }
}
