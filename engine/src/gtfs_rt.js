// GTFS-Realtime decoding: a hardened copy of the hand decoder in site/rt-client.js (no dependency; trip updates,
// vehicle positions, the feed timestamp, and the NYCT extension fields: train id, assignment, scheduled and actual
// track), plus the two frames the Python collector works from (mta_delay_insights/sources/gtfs_realtime.py
// trip_updates_frame / vehicle_positions_frame), as arrays of row objects with the same keys and values.

import { direction } from "./nyct.js";

const TD = new TextDecoder();

function readVarint(buf, pos) {
  // accumulated with multiplication so timestamps (> 2^31) stay exact; values below 2^53 are representable
  let value = 0, mul = 1, b;
  do {
    if (pos >= buf.length) throw new Error("truncated varint");
    b = buf[pos++]; value += (b & 0x7f) * mul; mul *= 128;
  } while (b & 0x80);
  return [value, pos];
}

/** One message body as [field, value] pairs: varints as numbers, length-delimited as [start, end] ranges into the
 *  same buffer, 32-bit as float, 64-bit as null; groups (wire types 3/4) and anything unknown are skipped. */
function decodeFields(buf, start, end) {
  const out = []; let pos = start;
  while (pos < end) {
    let key; [key, pos] = readVarint(buf, pos);
    const field = Math.floor(key / 8), wt = key & 7;
    if (wt === 0) { let v; [v, pos] = readVarint(buf, pos); out.push([field, v]); }
    else if (wt === 1) { out.push([field, null]); pos += 8; }
    else if (wt === 2) { let len; [len, pos] = readVarint(buf, pos); if (pos + len > end) throw new Error("truncated field"); out.push([field, [pos, pos + len]]); pos += len; }
    else if (wt === 5) { out.push([field, new DataView(buf.buffer, buf.byteOffset + pos, 4).getFloat32(0, true)]); pos += 4; }
    else if (wt === 3) { pos = skipGroup(buf, pos, end, field); }
    else if (wt === 4) { /* stray end-group: ignore */ }
    else throw new Error(`unsupported protobuf wire type ${wt}`);
  }
  return out;
}

function skipGroup(buf, pos, end, field) {
  while (pos < end) {
    let key; [key, pos] = readVarint(buf, pos);
    const f = Math.floor(key / 8), wt = key & 7;
    if (wt === 4 && f === field) return pos;
    if (wt === 0) [, pos] = readVarint(buf, pos);
    else if (wt === 1) pos += 8;
    else if (wt === 2) { let len; [len, pos] = readVarint(buf, pos); pos += len; }
    else if (wt === 5) pos += 4;
    else if (wt === 3) pos = skipGroup(buf, pos, end, f);
  }
  return pos;
}

const str = (buf, r) => (Array.isArray(r) ? TD.decode(buf.subarray(r[0], r[1])) : null);
const STATUS = ["INCOMING_AT", "STOPPED_AT", "IN_TRANSIT_TO"];
const REL = { 0: "SCHEDULED", 1: "ADDED", 2: "UNSCHEDULED", 3: "CANCELED", 5: "REPLACEMENT", 6: "DUPLICATED", 7: "DELETED", 8: "NEW" };
const STU_REL = ["SCHEDULED", "SKIPPED", "NO_DATA", "UNSCHEDULED"];

function parseTrip(buf, r) {
  const t = { trip_id: "", start_date: "", route_id: "", train_id: null, is_assigned: null, schedule_relationship: null };
  for (const [f, v] of decodeFields(buf, r[0], r[1])) {
    if (f === 1) t.trip_id = str(buf, v) ?? "";
    else if (f === 3) t.start_date = str(buf, v) ?? "";
    else if (f === 5) t.route_id = str(buf, v) ?? "";
    else if (f === 4 && typeof v === "number") t.schedule_relationship = REL[v] || String(v);
    else if (f === 1001 && Array.isArray(v)) {
      for (const [ef, ev] of decodeFields(buf, v[0], v[1])) { if (ef === 1) t.train_id = str(buf, ev); else if (ef === 2) t.is_assigned = !!ev; }
    }
  }
  return t;
}

function parseTripUpdate(buf, r) {
  const tu = { trip: null, stops: [], timestamp: null };
  for (const [f, v] of decodeFields(buf, r[0], r[1])) {
    if (f === 1 && Array.isArray(v)) tu.trip = parseTrip(buf, v);
    else if (f === 4) tu.timestamp = v;
    else if (f === 2 && Array.isArray(v)) {
      const s = { stop_id: "", stop_sequence: null, arrival: null, departure: null, sched_track: null, actual_track: null, schedule_relationship: null };
      for (const [sf, sv] of decodeFields(buf, v[0], v[1])) {
        if (sf === 4) s.stop_id = str(buf, sv) ?? "";
        else if (sf === 1 && typeof sv === "number") s.stop_sequence = sv;
        else if (sf === 5 && typeof sv === "number") s.schedule_relationship = STU_REL[sv] || String(sv);
        else if ((sf === 2 || sf === 3) && Array.isArray(sv)) {
          for (const [ef, ev] of decodeFields(buf, sv[0], sv[1])) if (ef === 2 && typeof ev === "number") { if (sf === 2) s.arrival = ev; else s.departure = ev; }
        } else if (sf === 1001 && Array.isArray(sv)) {
          for (const [ef, ev] of decodeFields(buf, sv[0], sv[1])) { if (ef === 1) s.sched_track = str(buf, ev); else if (ef === 2) s.actual_track = str(buf, ev); }
        }
      }
      tu.stops.push(s);
    }
  }
  return tu;
}

function parseVehicle(buf, r) {
  const v = { trip: null, status: null, stop_id: null, timestamp: null, current_stop_sequence: null };
  for (const [f, val] of decodeFields(buf, r[0], r[1])) {
    if (f === 1 && Array.isArray(val)) v.trip = parseTrip(buf, val);
    else if (f === 3 && typeof val === "number") v.current_stop_sequence = val;
    else if (f === 4 && typeof val === "number") v.status = STATUS[val] || String(val);
    else if (f === 5) v.timestamp = val;
    else if (f === 7) v.stop_id = str(buf, val);
  }
  return v;
}

/** A FeedMessage (bytes) → {timestamp, trips: [{trip, stops, timestamp}], vehicles: [...], bad_entities}.
 *  A malformed entity is counted and skipped; the rest of the feed is still read. */
export function parseFeed(bytes) {
  const buf = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const feed = { timestamp: null, trips: [], vehicles: [], bad_entities: 0 };
  for (const [f, v] of decodeFields(buf, 0, buf.length)) {
    if (f === 1 && Array.isArray(v)) { for (const [hf, hv] of decodeFields(buf, v[0], v[1])) if (hf === 3) feed.timestamp = hv; }
    else if (f === 2 && Array.isArray(v)) {
      try {
        for (const [ef, ev] of decodeFields(buf, v[0], v[1])) {
          if (ef === 3 && Array.isArray(ev)) feed.trips.push(parseTripUpdate(buf, ev));
          else if (ef === 4 && Array.isArray(ev)) feed.vehicles.push(parseVehicle(buf, ev));
        }
      } catch { feed.bad_entities += 1; }
    }
  }
  return feed;
}

const num = v => (typeof v === "number" && Number.isFinite(v) ? v : null);

/** One row per (trip, stop) prediction, as trip_updates_frame: arrival_ts falls back to the departure and the
 *  departure to the arrival; direction from the stop id, else the trip id; empty strings for a missing id. */
export function tripUpdatesFrame(feed, feedName = "", snapshotTs = null) {
  const snap = snapshotTs ?? Date.now() / 1000;
  const feedTs = feed.timestamp != null ? feed.timestamp : snap;
  const rows = [];
  for (const tu of feed.trips) {
    const trip = tu.trip || { trip_id: "", start_date: "", route_id: "", train_id: null, is_assigned: null, schedule_relationship: null };
    const rel = trip.schedule_relationship || "SCHEDULED";
    if (rel === "CANCELED" || rel === "DELETED") continue;
    for (const stu of tu.stops) {
      if (stu.schedule_relationship === "SKIPPED") continue;
      const arr = stu.arrival ? num(stu.arrival) : null;
      const dep = stu.departure ? num(stu.departure) : null;
      rows.push({
        train_id: trip.train_id || null, is_assigned: trip.is_assigned,
        sched_track: stu.sched_track || null, actual_track: stu.actual_track || null,
        snapshot_ts: snap, feed_ts: feedTs, feed: feedName,
        trip_id: trip.trip_id, route_id: trip.route_id, start_date: trip.start_date || null,
        direction: direction(trip.trip_id, stu.stop_id), stop_id: stu.stop_id,
        stop_sequence: stu.stop_sequence, arrival_ts: arr != null ? arr : dep, departure_ts: dep != null ? dep : arr,
        schedule_relationship: trip.schedule_relationship || "SCHEDULED",
      });
    }
  }
  return rows;
}

/** One row per vehicle, as vehicle_positions_frame. */
export function vehiclePositionsFrame(feed, feedName = "", snapshotTs = null) {
  const snap = snapshotTs ?? Date.now() / 1000;
  const rows = [];
  for (const v of feed.vehicles) {
    const trip = v.trip || { trip_id: "", route_id: "", start_date: "" };
    rows.push({
      snapshot_ts: snap, feed: feedName,
      trip_id: trip.trip_id, route_id: trip.route_id, start_date: trip.start_date || null,
      direction: direction(trip.trip_id, v.stop_id), stop_id: v.stop_id || null,
      current_stop_sequence: v.current_stop_sequence, current_status: v.status, vehicle_ts: num(v.timestamp),
    });
  }
  return rows;
}

/** Distinct trips in a trip-update frame (``tu["trip_id"].nunique()``). */
export const nTrips = rows => new Set(rows.map(r => r.trip_id)).size;
