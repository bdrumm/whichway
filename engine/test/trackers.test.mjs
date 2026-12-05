// The Python collector's own unit scenarios (tests/test_realtime_collector.py, test_holds.py, test_segments.py,
// test_collect_extras.py), re-expressed against the ports with the same numbers.
import { test } from "node:test";
import assert from "node:assert/strict";
import { ArrivalTracker } from "../src/trackers/arrivals.js";
import { DwellTracker, SegmentTracker } from "../src/trackers/dwells.js";

const row = (ts, tripId, stopId, arr, extra = {}) => ({
  snapshot_ts: ts, feed_ts: ts, feed: "f", trip_id: tripId, route_id: "6", start_date: "20260909", direction: "N",
  stop_id: stopId, stop_sequence: null, arrival_ts: arr, departure_ts: arr, schedule_relationship: "SCHEDULED",
  train_id: null, is_assigned: null, sched_track: null, actual_track: null, ...extra,
});
const frame = (ts, stops, tripId = "t1") => stops.map(([s, a, extra]) => row(ts, tripId, s, a, extra));

test("a stop that drops off the trip's list is an arrival at its last prediction", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30 });
  assert.deepEqual(t.update(frame(1000, [["633N", 1050], ["632N", 1150]]), 1000), []);
  assert.deepEqual(t.update(frame(1030, [["633N", 1055], ["632N", 1150]]), 1030), []);
  const out = t.update(frame(1060, [["632N", 1152]]), 1060);
  assert.equal(out.length, 1);
  assert.equal(out[0].stop_id, "633N"); assert.equal(out[0].arrival_ts, 1055); assert.equal(out[0].source, "rt_dropoff");
  assert.equal(out[0].n_predictions, 2); assert.equal(out[0].pred_drift_sec, 5); assert.equal(out[0].confidence, 1);
  assert.equal(out[0].trip_key, "20260909|t1"); assert.equal(out[0].departure_ts, 1055);
  // the trip vanishes: one missed poll tolerated, then the remaining stop with a past prediction at lower confidence
  assert.deepEqual(t.update([], 1090), []);
  const out2 = t.update([], 1200);
  assert.equal(out2.length, 1); assert.equal(out2[0].source, "trip_vanished"); assert.ok(out2[0].confidence < 1);
  assert.equal(out2[0].confidence, 0.4, "0.6 vanished, −0.2 stale (unseen > 60 s)");
  assert.equal(t.pending(), 0);
});

test("confidence: a single prediction and a far-off one cost 0.2 and 0.3; never below 0", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30 });
  t.update(frame(1000, [["633N", 1300], ["632N", 1400]]), 1000);
  const out = t.update(frame(1030, [["632N", 1400]]), 1030);
  // one prediction (−0.2), predicted 300 s after its last sighting (> 120 s: −0.3)
  assert.equal(out[0].confidence, 0.5);
  const v = new ArrivalTracker({ pollIntervalSec: 30 });
  v.update(frame(1000, [["633N", 1300]]), 1000);
  const gone = v.update([], 1180);       // vanished within poll-gap limit: 0.6 − 0.2 stale − 0.2 single − 0.3 far = −0.1 → 0
  assert.equal(gone.length, 1); assert.equal(gone[0].confidence, 0);
});

test("a stop still predicted after the vanish slack is dropped silently", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30 });
  t.update(frame(1000, [["633N", 1050], ["632N", 5000]]), 1000);
  const out = t.update([], 1100);
  assert.deepEqual(out.map(r => r.stop_id), ["633N"], "632N's prediction (5000) is beyond now + 120");
});

test("the remaining order includes timeless stops; only timed stops are tracked; ETA samples use the previous poll", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30, sampleStops: new Set(["631N", "630N", "626N"]) });
  const stops = [["633N", 1050], ["632N", 1150], ["631N", null], ["630N", 1350], ["629N", 1450], ["628N", 1550], ["627N", 1650], ["626N", 1750]];
  t.update(frame(1000, stops), 1000);
  const next = stops.slice(1).map(([s, a]) => [s, a == null ? null : a + 10]);
  const out = t.update(frame(1030, next), 1030);
  assert.equal(out[0].stop_id, "633N");
  const samples = t.takeSamples();
  // stops 1,2,3,5,8 ahead of 633N: 632N (untracked by the keep set), 631N (timeless → not tracked → no sample), 630N (3 ahead), 628N(5: not kept)…
  // at_ts is clamped to <= snapshotTs (1030, not future 1050)
  assert.deepEqual(samples.map(s => [s.stop_id, s.stops_ahead, s.eta_ts, s.at_ts]), [["630N", 3, 1350, 1030]]);
  assert.equal(samples[0].at_stop, "633N"); assert.equal(samples[0].route_id, "6");
  assert.deepEqual(t.takeSamples(), []);
});

test("an untracked served stop still samples at the snapshot time with the next tracked route", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30 });
  t.update(frame(1000, [["633N", null], ["632N", 1150], ["631N", 1250]]), 1000);
  t.update(frame(1030, [["632N", 1150], ["631N", 1250]]), 1030);
  const s = t.takeSamples();
  assert.deepEqual(s.map(x => [x.stop_id, x.stops_ahead, x.at_ts]), [["632N", 1, 1030], ["631N", 2, 1030]]);
});

test("train id and scheduled track keep the first value, the actual track the last", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30 });
  t.update(frame(1000, [["633N", 1050, { train_id: "06 1300", sched_track: "4", actual_track: "4" }], ["632N", 1150]]), 1000);
  t.update(frame(1030, [["633N", 1055, { train_id: "06 1301", sched_track: "3", actual_track: "3" }], ["632N", 1150]]), 1030);
  const out = t.update(frame(1060, [["632N", 1150]]), 1060);
  assert.equal(out[0].train_id, "06 1300"); assert.equal(out[0].sched_track, "4"); assert.equal(out[0].actual_track, "3");
});

test("flush emits the tracked stops whose time has passed at confidence ≤ 0.7 and keeps the rest", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30 });
  t.update(frame(1000, [["633N", 1050], ["632N", 2000]]), 1000);
  t.update(frame(1030, [["633N", 1050], ["632N", 2000]]), 1030);
  const out = t.flush(1100);
  assert.deepEqual(out.map(r => [r.stop_id, r.source, r.confidence]), [["633N", "flush", 0.7]]);
  assert.equal(t.pending(), 1);
});

test("state round trip: restoring mid-sequence emits exactly what an uninterrupted run emits", () => {
  const polls = [
    [1000, [["633N", 1050], ["632N", 1150], ["631N", 1250]]],
    [1030, [["633N", 1052], ["632N", 1150], ["631N", 1250]]],
    [1060, [["632N", 1151], ["631N", 1250]]],
    [1090, [["631N", 1252]]],
    [1120, []], [1150, []], [1200, []],
  ];
  const run = (tracker, from, to) => { const out = []; for (const [ts, stops] of polls.slice(from, to)) out.push(...tracker.update(frame(ts, stops), ts), ...tracker.takeSamples().map(s => ({ sample: s }))); return out; };
  const a = new ArrivalTracker({ pollIntervalSec: 30 });
  const whole = run(a, 0, polls.length);
  const b = new ArrivalTracker({ pollIntervalSec: 30 });
  const first = run(b, 0, 3);
  const c = ArrivalTracker.fromState(JSON.parse(JSON.stringify(b.toState())), { pollIntervalSec: 30 });
  const rest = run(c, 3, polls.length);
  assert.deepEqual([...first, ...rest], whole);
  assert.equal(whole.filter(r => !r.sample).length, 3);
});

const veh = (ts, tripId, stopId, status, vts) => ({ snapshot_ts: ts, feed: "f", trip_id: tripId, route_id: "6", start_date: "20260909", direction: "N", stop_id: stopId, current_stop_sequence: null, current_status: status, vehicle_ts: vts });

test("dwells: STOPPED_AT polls at one stop make one dwell; a hold is any dwell of 150 s or more", () => {
  const d = new DwellTracker({ stopsOfInterest: new Set(["631N"]) });
  assert.deepEqual(d.update([veh(1000, "t1", "633N", "STOPPED_AT", 995)], 1000), []);
  assert.deepEqual(d.update([veh(1030, "t1", "633N", "STOPPED_AT", 995)], 1030), []);
  const out = d.update([veh(1060, "t1", "632N", "IN_TRANSIT_TO", 1040)], 1060);
  assert.deepEqual(out, [], "633N is not a stop of interest and 35 s is no hold");
  d.update([veh(1090, "t1", "631N", "STOPPED_AT", 1085)], 1090);
  for (let ts = 1120; ts <= 1300; ts += 30) d.update([veh(ts, "t1", "631N", "STOPPED_AT", 1085)], ts);
  // 2-poll missed-VP grace: 1st and 2nd missing polls stay open; 3rd closes at last seen ts (1300)
  assert.deepEqual(d.update([], 1330), []);
  assert.deepEqual(d.update([], 1360), []);
  const held = d.update([], 1390);
  assert.equal(held.length, 1);
  assert.deepEqual([held[0].stop_id, held[0].stopped_from_ts, held[0].stopped_to_ts, held[0].dwell_sec, held[0].polls], ["631N", 1085, 1300, 215, 8]);
  // a 160 s stop anywhere is a hold even off the stops of interest
  const h = new DwellTracker({ stopsOfInterest: new Set(["631N"]) });
  h.update([veh(2000, "t2", "640N", "STOPPED_AT", 2000)], 2000);
  h.update([veh(2170, "t2", "640N", "STOPPED_AT", 2000)], 2170);
  const hold = h.update([veh(2200, "t2", "639N", "IN_TRANSIT_TO", 2180)], 2200);
  assert.equal(hold.length, 1); assert.equal(hold[0].dwell_sec, 170);
  // a vehicle timestamp from the future or 1970 is rejected and falls back to snapshotTs
  const c = new DwellTracker();
  c.update([veh(3000, "t3", "631N", "STOPPED_AT", 3100)], 3000);
  assert.equal(c.flush()[0].stopped_from_ts, 3000);
  c.update([veh(4000, "t4", "631N", "STOPPED_AT", 8519706)], 4000);
  const bad = c.flush();
  assert.equal(bad[0].stopped_from_ts, 4000); assert.equal(bad[0].dwell_sec, 0);
  // poll gap > 180 s splits/closes holds at pre-sleep last_ts
  const g = new DwellTracker();
  g.update([veh(5000, "t5", "631N", "STOPPED_AT", 5000)], 5000);
  g.update([veh(5060, "t5", "631N", "STOPPED_AT", 5000)], 5060);
  const split = g.update([veh(7000, "t5", "631N", "STOPPED_AT", 7000)], 7000);
  assert.equal(split.length, 1); assert.equal(split[0].stopped_to_ts, 5060); assert.equal(split[0].dwell_sec, 60);
});

test("skipped middle stops do not emit rt_dropoff and poll gaps > 180 s reset stale trips", () => {
  const t = new ArrivalTracker({ pollIntervalSec: 30 });
  t.update(frame(1000, [["633N", 1060], ["632N", 1160], ["631N", 1260], ["630N", 1360]]), 1000);
  const mid = t.update(frame(1030, [["633N", 1065], ["630N", 1300]]), 1030);
  assert.deepEqual(mid, []);
  assert.deepEqual([...t.state.get("20260909|t1").keys()].sort(), ["630N", "633N"]);
  const burst = t.update(frame(1500, [["629N", 1600]], "t2"), 1500);
  assert.deepEqual(burst, []);
  assert.equal(t.state.has("20260909|t1"), false);
});

test("segment runs preserve IN_TRANSIT_TO depart_ts across INCOMING_AT and reject out-of-range runs", () => {
  const s = new SegmentTracker();
  assert.deepEqual(s.update([veh(1000, "t1", "633N", "STOPPED_AT", 990)], 1000), []);
  assert.deepEqual(s.update([veh(1030, "t1", "632N", "IN_TRANSIT_TO", 1020)], 1030), []);
  assert.deepEqual(s.update([veh(1070, "t1", "632N", "INCOMING_AT", 1075)], 1070), []);
  const out = s.update([veh(1100, "t1", "632N", "STOPPED_AT", 1095)], 1100);
  assert.deepEqual(out, [{ trip_key: "20260909|t1", route_id: "6", direction: "N", from_stop: "633N", to_stop: "632N", depart_ts: 1020, arrive_ts: 1095, run_sec: 75 }]);
  // INCOMING_AT without prior IN_TRANSIT_TO emits nothing
  assert.deepEqual(s.update([veh(1150, "t1", "631N", "INCOMING_AT", 1145)], 1150), []);
  assert.deepEqual(s.update([veh(1170, "t1", "631N", "STOPPED_AT", 1168)], 1170), []);
  // run_sec < 10 rejected
  s.update([veh(1200, "t1", "630N", "IN_TRANSIT_TO", 1195)], 1200);
  assert.deepEqual(s.update([veh(1205, "t1", "630N", "STOPPED_AT", 1202)], 1205), []);
});

test("segment runs come from IN_TRANSIT_TO X then STOPPED_AT X with a known previous stop", () => {
  const s = new SegmentTracker();
  assert.deepEqual(s.update([veh(1000, "t1", "633N", "STOPPED_AT", 990)], 1000), []);
  assert.deepEqual(s.update([veh(1030, "t1", "632N", "IN_TRANSIT_TO", 1020)], 1030), []);
  assert.deepEqual(s.update([veh(1060, "t1", "632N", "IN_TRANSIT_TO", 1020)], 1060), [], "the same state again adds nothing");
  const out = s.update([veh(1100, "t1", "632N", "STOPPED_AT", 1095)], 1100);
  assert.deepEqual(out, [{ trip_key: "20260909|t1", route_id: "6", direction: "N", from_stop: "633N", to_stop: "632N", depart_ts: 1020, arrive_ts: 1095, run_sec: 75 }]);
  // a vehicle stamped more than 60 s in the future is ignored; a missing status reads IN_TRANSIT_TO
  assert.deepEqual(s.update([veh(1130, "t1", "631N", "STOPPED_AT", 1300)], 1130), []);
  s.update([veh(1130, "t1", "631N", null, 1125)], 1130);
  const out2 = s.update([veh(1200, "t1", "631N", "STOPPED_AT", 1190)], 1200);
  assert.equal(out2[0].from_stop, "632N"); assert.equal(out2[0].run_sec, 65);
  // a trip unseen for an hour is forgotten (the one deviation from the Python)
  s.update([], 1200 + 3601);
  assert.equal(s.state.size, 0);
});
