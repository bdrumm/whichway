// A small protobuf encoder for test feeds: FeedMessage with trip updates (and the NYCT extension fields) and
// vehicle positions, the subset the decoder reads. Mirrors mta_delay_insights/sources/gtfs_realtime.py
// encode_trip_updates so Python-made fixtures and these agree.

function varint(n) {
  const out = [];
  let v = n;
  while (v >= 128) { out.push((v % 128) | 0x80); v = Math.floor(v / 128); }
  out.push(v);
  return out;
}
const key = (field, wt) => varint(field * 8 + wt);
const bytes = (field, arr) => [...key(field, 2), ...varint(arr.length), ...arr];
const str = (field, s) => bytes(field, [...new TextEncoder().encode(s)]);
const int = (field, n) => [...key(field, 0), ...varint(n)];

function trip(t) {
  let out = [...str(1, t.trip_id)];
  if (t.start_date) out = out.concat(str(3, t.start_date));
  if (t.route_id != null) out = out.concat(str(5, t.route_id));
  if (t.schedule_relationship != null) out = out.concat(int(4, t.schedule_relationship));
  if (t.train_id != null || t.is_assigned != null) {
    let ext = [];
    if (t.train_id != null) ext = ext.concat(str(1, t.train_id));
    if (t.is_assigned != null) ext = ext.concat(int(2, t.is_assigned ? 1 : 0));
    out = out.concat(bytes(1001, ext));
  }
  return out;
}

/** trips: [{trip_id, route_id, start_date, stops: [[stop_id, arrival, departure, {sched_track, actual_track}?]], vehicle: {stop_id, status, ts}?}] */
export function encodeFeed({ trips = [], feedTs = 0, extraEntities = [] } = {}) {
  let out = bytes(1, [...str(1, "2.0"), ...int(3, feedTs)]);
  let n = 0;
  for (const t of trips) {
    n += 1;
    let tu = bytes(1, trip(t));
    for (const s of t.stops || []) {
      const [stopId, arr, dep, ext] = s;
      let stu = [];
      if (arr != null) stu = stu.concat(bytes(2, int(2, arr)));
      if (dep != null) stu = stu.concat(bytes(3, int(2, dep)));
      if (stopId != null) stu = stu.concat(str(4, stopId));
      if (ext && ext.schedule_relationship != null) stu = stu.concat(int(5, ext.schedule_relationship));
      if (ext && (ext.sched_track || ext.actual_track)) {
        let e = [];
        if (ext.sched_track) e = e.concat(str(1, ext.sched_track));
        if (ext.actual_track) e = e.concat(str(2, ext.actual_track));
        stu = stu.concat(bytes(1001, e));
      }
      tu = tu.concat(bytes(2, stu));
    }
    out = out.concat(bytes(2, [...str(1, `tu${n}`), ...bytes(3, tu)]));
    if (t.vehicle) {
      const v = t.vehicle;
      const STATUS = { INCOMING_AT: 0, STOPPED_AT: 1, IN_TRANSIT_TO: 2 };
      let vp = bytes(1, trip(t));
      if (v.status != null) vp = vp.concat(int(4, STATUS[v.status]));
      if (v.ts != null) vp = vp.concat(int(5, v.ts));
      if (v.stop_id != null) vp = vp.concat(str(7, v.stop_id));
      if (v.current_stop_sequence != null) vp = vp.concat(int(3, v.current_stop_sequence));
      out = out.concat(bytes(2, [...str(1, `vp${n}`), ...bytes(4, vp)]));
    }
  }
  for (const e of extraEntities) out = out.concat(e);
  return new Uint8Array(out);
}

export { varint, key, bytes, str, int };
