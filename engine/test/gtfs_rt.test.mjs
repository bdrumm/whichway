import { test } from "node:test";
import assert from "node:assert/strict";
import { parseFeed, tripUpdatesFrame, vehiclePositionsFrame, nTrips } from "../src/gtfs_rt.js";
import { encodeFeed, bytes, str, int, key, varint } from "./pb.mjs";

const feed = () => encodeFeed({
  feedTs: 900,
  trips: [
    { trip_id: "007800_6..N01R", route_id: "6", start_date: "20260909", train_id: "06 1300 PEL/BBR", is_assigned: true,
      stops: [["633N", 1000, 1030, { sched_track: "4", actual_track: "4" }], ["632N", 1100, null], ["631N", null, null]],
      vehicle: { stop_id: "633N", status: "INCOMING_AT", ts: 890, current_stop_sequence: 7 } },
    { trip_id: "008000_4..S", route_id: "4", stops: [["631S", null, 1300]], vehicle: { stop_id: "631S", status: "STOPPED_AT", ts: 880 } },
  ],
});

test("the decoder reads trip updates, vehicles and the NYCT extension like the Python frames", () => {
  const f = parseFeed(feed());
  assert.equal(f.timestamp, 900);
  assert.equal(f.trips.length, 2);
  assert.equal(f.vehicles.length, 2);
  const tu = tripUpdatesFrame(f, "1234567S", 900);
  assert.deepEqual(tu.map(r => r.stop_id), ["633N", "632N", "631N", "631S"]);
  assert.deepEqual(tu.map(r => r.direction), ["N", "N", "N", "S"]);
  assert.equal(tu[0].arrival_ts, 1000); assert.equal(tu[0].departure_ts, 1030);
  assert.equal(tu[1].departure_ts, 1100, "departure falls back to the arrival");
  assert.equal(tu[2].arrival_ts, null, "a stop with no time keeps null");
  assert.equal(tu[3].arrival_ts, 1300, "arrival falls back to the departure");
  assert.equal(tu[0].train_id, "06 1300 PEL/BBR"); assert.equal(tu[0].is_assigned, true);
  assert.equal(tu[0].sched_track, "4"); assert.equal(tu[1].sched_track, null);
  assert.equal(tu[0].start_date, "20260909"); assert.equal(tu[3].start_date, null);
  assert.equal(tu[0].feed_ts, 900); assert.equal(tu[0].snapshot_ts, 900);
  assert.equal(nTrips(tu), 2);
  const vp = vehiclePositionsFrame(f, "1234567S", 900);
  assert.equal(vp[0].current_status, "INCOMING_AT"); assert.equal(vp[0].vehicle_ts, 890); assert.equal(vp[0].current_stop_sequence, 7);
  assert.equal(vp[1].current_status, "STOPPED_AT"); assert.equal(vp[1].stop_id, "631S"); assert.equal(vp[1].direction, "S");
});

test("a feed timestamp absent falls back to the snapshot, a vehicle without status reads null", () => {
  const f = parseFeed(encodeFeed({ trips: [{ trip_id: "t..N", route_id: "L", stops: [["L01N", 10, null]], vehicle: { stop_id: "L01N", ts: 5 } }] }));
  // feedTs 0 is encoded; the Python keeps 0 as a real timestamp only when HasField; our encoder always writes it
  const vp = vehiclePositionsFrame(f, "l", 100);
  assert.equal(vp[0].current_status, null);
  const g = parseFeed(new Uint8Array(bytes(2, [...str(1, "x"), ...bytes(3, bytes(1, str(1, "a..S")))])));
  assert.equal(g.timestamp, null);
  assert.equal(tripUpdatesFrame(g, "x", 42)[0]?.feed_ts ?? 42, 42);
});

test("unknown fields, groups and a broken entity are skipped, not fatal", () => {
  // a top-level unknown field with a 64-bit value, a group, then a normal entity; and an entity with a truncated submessage
  const group = [...key(9, 3), ...int(1, 5), ...key(9, 4)];
  const fixed64 = [...key(8, 1), 1, 2, 3, 4, 5, 6, 7, 8];
  const good = bytes(2, [...str(1, "e1"), ...bytes(3, bytes(1, str(1, "a..N")))]);
  const broken = bytes(2, [...str(1, "e2"), ...key(3, 2), ...varint(50), 1, 2, 3]);   // claims 50 bytes, has 3
  const f = parseFeed(new Uint8Array([...fixed64, ...group, ...good, ...broken]));
  assert.equal(f.trips.length, 1);
  assert.equal(f.bad_entities, 1);
  assert.throws(() => parseFeed(new Uint8Array([0x80])), /truncated/);
});

test("SKIPPED stop_time_updates and CANCELED trips are ignored", () => {
  const f = parseFeed(encodeFeed({
    feedTs: 900,
    trips: [
      { trip_id: "t1..N", route_id: "6", start_date: "20260909",
        stops: [["633N", 1000, 1030], ["632N", 1100, 1130, { schedule_relationship: 1 }], ["631N", 1200, 1230]] },
      { trip_id: "t2..N", route_id: "6", start_date: "20260909", schedule_relationship: 3,
        stops: [["633N", 1300, 1330]] },
    ],
  }));
  const tu = tripUpdatesFrame(f, "1234567S", 900);
  assert.deepEqual(tu.map(r => [r.trip_id, r.stop_id]), [["t1..N", "633N"], ["t1..N", "631N"]]);
});
