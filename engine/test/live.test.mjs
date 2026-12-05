// live.json from the feeds: the port against the Python build_live on the synthetic corridor (engine/test/fixtures/live/,
// pipeline/record_live_fixture.py regenerates it), the keys the site reads, and the pieces on hand-made trains.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { performance } from "node:perf_hooks";
import { buildLive, routeStatus, annotatePractical, activeAlerts, recentHolds, makeContext, schedHeadway, pyMedian, pyQuantile, pyRound, fmt0, pct0, isoNewYork, hhmmNY, hmNY, h12NY,
  GAP_DISRUPTED, LATE_DISRUPTED_SEC } from "../src/live.js";
import { alertsFrame } from "../src/alerts.js";

const DIR = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "live");
const have = existsSync(join(DIR, "expected.json"));
const load = name => JSON.parse(readFileSync(join(DIR, name), "utf8"));

function fixture() {
  const schedule = load("schedule.json"), lineSched = load("lines.json"), clientModel = load("client_model.json"), alertsDoc = load("alerts.json");
  const polls = load("polls.json"), expected = load("expected.json");
  return { schedule, lineSched, clientModel, alertsDoc, polls, expected };
}

const feedsOf = poll => Object.fromEntries(Object.entries(poll.feeds).map(([k, b64]) => [k, new Uint8Array(Buffer.from(b64, "base64"))]));

const near = (a, b, tol, path) => {
  if (a == null || b == null) assert.equal(a ?? null, b ?? null, path);
  else assert.ok(Math.abs(a - b) <= tol, `${path}: ${a} vs ${b} (tol ${tol})`);
};

test("live fixture is present (run `python -m pipeline.record_live_fixture`)", () => { assert.ok(have); });

test("numerics and formatting as Python has them", () => {
  assert.equal(pyMedian([3, 1, 2]), 2); assert.equal(pyMedian([4, 1, 3, 2]), 2.5); assert.equal(pyMedian([]), null);
  assert.equal(pyQuantile([1, 2, 3, 4, 5], 0.9), 4.6); assert.equal(pyQuantile([7], 0.9), 7);
  assert.equal(pyRound(2.5), 2); assert.equal(pyRound(3.5), 4); assert.equal(pyRound(0.0625, 3), 0.062); assert.equal(pyRound(1.23456, 3), 1.235); assert.equal(pyRound(-2.5), -2);
  assert.equal(fmt0(2.5), "2"); assert.equal(fmt0(3.5), "4"); assert.equal(fmt0(2.51), "3"); assert.equal(fmt0(0.4), "0"); assert.equal(fmt0(-1.5), "-2"); assert.equal(pct0(0.345), "34%"); assert.equal(pct0(0.5), "50%");
  assert.equal(isoNewYork(1793451947.815226), "2026-10-31T09:05:47.815226-04:00");
  assert.equal(isoNewYork(1788949200), "2026-09-09T06:20:00-04:00");
  assert.equal(isoNewYork(1791495854.9999996), "2026-10-08T17:44:15-04:00");
  assert.equal(isoNewYork(1791431999.9999996), "2026-10-08T00:00:00-04:00");
  assert.equal(isoNewYork(1791495854.9999994), "2026-10-08T17:44:14.999999-04:00");
  assert.equal(isoNewYork(Date.UTC(2026, 10, 1, 7) / 1000), "2026-11-01T02:00:00-05:00", "after the DST end the offset is -05:00");
  assert.equal(hhmmNY(1793451947), "09:05"); assert.equal(hmNY(1793451947), "9:05"); assert.equal(h12NY(1793451947), "9:05 AM"); assert.equal(h12NY(1793451947 + 12 * 3600), "9:05 PM");
});

test("the scheduled headway at a stop comes from client_lines.json: within 45 min of now, else the whole day", () => {
  const line = { stops: ["A", "B", "C"], names: ["a", "b", "c"], run_sec: [100, 200] };
  const sched = { "X_N": [["t1", 2, 10000], ["t2", 2, 10600], ["t3", 1, 11000], ["t4", 2, 12400], ["t5", 0, 9000]] };
  const ctx = makeContext({ lines: { X_N: line } }, sched, 10300);
  // at B (idx 1): t1 9800, t2 10400, t3 11000, t4 12200; t5 ends before B. Window ±2700 around 10300: all four → diffs 600, 600, 1200 → median 600
  assert.equal(schedHeadway(ctx, "X", "N", "B"), 600);
  assert.equal(schedHeadway(ctx, "X", "N", "A", 50000), 650, "outside the window the whole day's median stands in (A: 9000, 9700, 10300, 10900, 12100 → 700, 600, 600, 1200)");
  assert.equal(schedHeadway(ctx, "X", "N", "Q"), null); assert.equal(schedHeadway(ctx, "Y", "N", "A"), null);
});

const mkTrain = (trip, route, dir, stops, extra = {}) => ({ trip_id: trip, route_id: route, direction: dir, start_date: "20260909", feed: "f", stops, next_stop_id: stops[0][0], next_eta_ts: stops[0][1],
  lateness_sec: null, sched_matched: false, sched_method: null, started: true, track_changed: false, train_id: null, pos_status: null, pos_stop_id: null, pos_ts: null, since_update_sec: null,
  expected_run_sec: null, holding: false, stalled: false, at_origin: false, position_lateness_sec: null, corroboration: null, practical_lateness_sec: null, ...extra });

test("practical lateness: the gap behind the train before, less the scheduled headway, at the first stop where one is due", () => {
  const line = { stops: ["A", "B", "C"], names: ["a", "b", "c"], run_sec: [100, 100] };
  const sched = { "X_N": Array.from({ length: 10 }, (_, i) => [`t${i}`, 2, 1000 + i * 300]) };   // every 300 s at every stop
  const ctx = makeContext({ lines: { X_N: line } }, sched, 1000);
  const lead = mkTrain("lead", "X", "N", [["B", 1100], ["C", 1200]]);
  const follow = mkTrain("follow", "X", "N", [["A", 1050], ["B", 1700], ["C", 1800]]);
  const yard = mkTrain("yard", "X", "N", [["A", 1900], ["B", 2000]], { started: false });
  const far = mkTrain("far", "X", "N", [["A", 1000 + 1300], ["B", 1000 + 1400]]);
  annotatePractical([lead, follow, yard, far], ctx);
  assert.equal(lead.practical_lateness_sec, null, "nothing ahead of the leader");
  assert.equal(follow.practical_lateness_sec, 1700 - 1100 - 300, "at B the lead is due 600 s before: 300 s over the headway");
  assert.equal(yard.practical_lateness_sec, null, "a train not started gets none (but its stops count for the others)");
  const yard2 = mkTrain("yard2", "X", "N", [["A", 1300], ["B", 1400]], { started: false });
  const follow2 = mkTrain("follow2", "X", "N", [["A", 1050], ["B", 1700], ["C", 1800]]);
  annotatePractical([lead, follow2, yard2], ctx);
  assert.equal(follow2.practical_lateness_sec, 0, "a trip the feed lists before departure is the train before when it is due first");
  assert.equal(far.practical_lateness_sec, null, "ETAs past the 20 min horizon do not count");
});

test("route status: the labels from a disruptive alert, the gap ratio, lateness and stalls; the Python's ordering and keys", () => {
  const line = { stops: ["A", "B", "C"], names: ["a", "b", "c"], run_sec: [100, 100] };
  const sched = { "X_N": Array.from({ length: 10 }, (_, i) => [`t${i}`, 2, 1000 + i * 300]), "X_S": [], "W_N": [] };
  const ctx = makeContext({ lines: { X_N: line, X_S: { stops: ["CS", "BS", "AS"], names: ["c", "b", "a"], run_sec: [100, 100] } } }, sched, 1000);
  const trains = [
    mkTrain("1", "X", "N", [["A", 1050], ["B", 1150], ["C", 1250]], { lateness_sec: 30, sched_matched: true, pos_status: "STOPPED_AT", pos_stop_id: "A", since_update_sec: 10 }),
    mkTrain("2", "X", "N", [["A", 1050 + 900], ["B", 1150 + 900]], { lateness_sec: 500, sched_matched: true }),     // 900 s behind train 1 at A: 3× the headway
    mkTrain("3", "W", "N", [["A", 1100]], { lateness_sec: 600, sched_matched: true }),
    mkTrain("4", "W", "N", [["A", 1300]], { lateness_sec: 500, pos_status: "IN_TRANSIT_TO", pos_stop_id: "A", stalled: true, since_update_sec: 400, expected_run_sec: 100 }),
    mkTrain("5", "X", "S", [["CS", 1100]], { started: false }),
    mkTrain("6", "X", null, [["Z", 1100]]),
  ];
  const alerts = [{ alert_id: "a1", alert_type: "Delays", routes: ["W"], header: "W trains are running with delays", kind: "delay" }, { alert_id: "a2", alert_type: "Planned - Part Suspended", routes: ["X"], header: "planned", kind: "planned" }];
  const out = routeStatus(trains, alerts, ctx);
  assert.deepEqual(out.map(r => `${r.route_id}_${r.direction}`), ["W_N", "X_N", "X_S"], "sorted by (route, direction); no row without a direction");
  const xn = out[1], wn = out[0], xs = out[2];
  assert.equal(xn.status, "disrupted", "a 900 s gap over a 300 s headway");
  assert.equal(xn.sched_headway_sec, 300); assert.equal(xn.max_gap_sec, 900); assert.equal(xn.max_gap_ratio, 3); assert.equal(xn.max_gap_stop, "A"); assert.equal(xn.max_gap_stop_name, "a"); assert.equal(xn.max_gap_at_ts, 1950);
  assert.equal(xn.trains, 2); assert.equal(xn.matched, 2); assert.equal(xn.median_lateness_sec, 265); assert.equal(xn.p90_lateness_sec, 30 + 0.9 * 470);
  assert.equal(xn.n_practical, 1); assert.equal(xn.worst_practical_sec, 600); assert.equal(xn.bunching_share, 0); assert.equal(xn.positions.n, 1); assert.equal(xn.unplanned_alerts, 0);
  assert.equal(wn.status, "disrupted", "a Delays alert on the W"); assert.equal(wn.unplanned_alerts, 1); assert.deepEqual(wn.alert_headers, ["W trains are running with delays"]);
  assert.equal(wn.sched_headway_sec, null, "no schedule for the W: no headway, no ratio, no practical"); assert.equal(wn.max_gap_ratio, null); assert.equal(wn.n_practical, 0);
  assert.equal(wn.median_lateness_sec, 550); assert.equal(wn.positions.stalled, 1); assert.equal(wn.positions.stalled_trains[0].toward, "a"); assert.equal(wn.positions.stalled_trains[0].expected_run_sec, 100);
  assert.equal(xs.trains, 0); assert.equal(xs.scheduled_not_started, 1); assert.equal(xs.status, "good"); assert.equal(xs.max_gap_sec, null); assert.equal(xs.median_lateness_sec, null);
  assert.deepEqual(Object.keys(xn), ["route_id", "direction", "trains", "scheduled_not_started", "matched", "median_lateness_sec", "p90_lateness_sec", "worst_practical_sec", "median_practical_sec", "n_practical",
    "positions", "sched_headway_sec", "max_gap_sec", "max_gap_ratio", "max_gap_stop", "max_gap_stop_name", "max_gap_at_ts", "bunching_share", "unplanned_alerts", "alert_headers", "status"]);
  // the timetable's median only counts where no gap was measured
  const t = [mkTrain("9", "Q", "N", [["A", 1050]], { lateness_sec: LATE_DISRUPTED_SEC })];
  assert.equal(routeStatus(t, [], ctx)[0].status, "disrupted");
  assert.ok(GAP_DISRUPTED === 2.5);
});

test("active alerts: open-ended ones live until updated_at + 3 h; a stated end or start outside now excludes", () => {
  const rows = [
    { alert_id: "a", alert_type: "Delays", header: "x", active_start: 900, active_end: null, updated_at: 1000, routes: ["6"] },
    { alert_id: "b", alert_type: "Delays", header: "x", active_start: 900, active_end: null, updated_at: null, routes: ["6"] },
    { alert_id: "c", alert_type: "Delays", header: "x", active_start: 2000, active_end: null, updated_at: 1000, routes: ["6"] },
    { alert_id: "d", alert_type: "Planned - Reroute", header: "x", active_start: 900, active_end: 1500, updated_at: 1000, routes: ["6"] },
    { alert_id: "e", alert_type: "Delays", header: "x", active_start: null, active_end: null, updated_at: null, routes: ["6"] },
  ];
  assert.deepEqual(activeAlerts(rows, 1600).map(a => [a.alert_id, a.kind]), [["a", "delay"], ["b", "delay"]]);
  assert.deepEqual(activeAlerts(rows, 1400).map(a => a.alert_id), ["a", "b", "d"]);
  assert.deepEqual(activeAlerts(rows, 1000 + 3 * 3600 + 1).map(a => a.alert_id), []);
});

test("holds in the last hour: holds outside the terminals, by stop and by route, the Python's shape; null without the store", () => {
  const ctx = makeContext({ lines: { "6_N": { stops: ["640N", "635N", "631N"], names: ["BB", "USQ", "GC"], run_sec: [300, 300] }, "6_S": { stops: ["631S", "635S", "640S"], names: ["GC", "USQ", "BB"], run_sec: [300, 300] } } }, {}, 5000);
  const rows = [
    { stop_id: "635N", route_id: "6", direction: "N", dwell_sec: 200, stopped_from_ts: 4000 }, { stop_id: "635N", route_id: "4", direction: "N", dwell_sec: 400, stopped_from_ts: 4100 },
    { stop_id: "640N", route_id: "6", direction: "N", dwell_sec: 900, stopped_from_ts: 4200 },     // a terminal: waiting by design
    { stop_id: "631S", route_id: "6", direction: "S", dwell_sec: 160, stopped_from_ts: 4300 },     // the other direction's terminal too
    { stop_id: "635S", route_id: "6", direction: "S", dwell_sec: 100, stopped_from_ts: 4300 },     // not a hold
    { stop_id: "999N", route_id: "Q", direction: "N", dwell_sec: 300, stopped_from_ts: 4400 },
  ];
  const h = recentHolds(rows, ctx);
  assert.equal(h.n, 3); assert.equal(h.minutes, 15); assert.deepEqual(h.by_route, { "6": 1, "4": 1, Q: 1 });
  assert.deepEqual(h.top_stops[0], { stop_id: "635N", name: "USQ", n: 2, max_sec: 400, routes: ["4", "6"] });
  assert.deepEqual(h.top_stops[1], { stop_id: "999N", name: "999N", n: 1, max_sec: 300, routes: ["Q"] });
  assert.equal(recentHolds(null, ctx), null);
  assert.deepEqual(recentHolds([], ctx), { n: 0, window_sec: 3600, minutes: 0, by_route: {}, top_stops: [] });
});

const ROUTE_EXACT = ["route_id", "direction", "trains", "scheduled_not_started", "matched", "n_practical", "max_gap_stop", "max_gap_stop_name", "unplanned_alerts", "alert_headers", "status"];
const ROUTE_CLOSE = ["sched_headway_sec", "max_gap_sec", "max_gap_ratio", "max_gap_at_ts", "bunching_share"];
const ROUTE_LATENESS = ["median_lateness_sec", "p90_lateness_sec", "worst_practical_sec", "median_practical_sec"];

if (have) {
  const F = fixture();
  for (const [i, poll] of F.polls.polls.entries()) {
    const want = F.expected.moments[i];
    test(`parity: ${poll.name} — routes, alerts, positions and incidents as the Python build_live had them`, () => {
      const live = buildLive({ feedsRaw: feedsOf(poll), alertsDoc: F.alertsDoc, schedule: F.schedule, lineSched: F.lineSched, clientModel: F.clientModel, now: poll.now, holdsLastHour: null, source: "fixture" });
      const w = want.live;
      assert.equal(live.generated_at, w.generated_at); assert.equal(live.generated_ts, w.generated_ts); assert.deepEqual(live.feeds, w.feeds);
      assert.equal(live.trains_total, w.trains_total); assert.equal(live.trains_scheduled_not_started, w.trains_scheduled_not_started); assert.equal(live.trains_matched, w.trains_matched);
      assert.deepEqual(live.summary, w.summary); assert.deepEqual(live.positions, w.positions);
      assert.equal(live.routes.length, w.routes.length);
      w.routes.forEach((wr, k) => {
        const r = live.routes[k], path = `${poll.name}/routes[${wr.route_id}_${wr.direction}]`;
        for (const key of ROUTE_EXACT) assert.deepEqual(r[key], wr[key], `${path}.${key}`);
        for (const key of ROUTE_CLOSE) near(r[key], wr[key], 1e-6, `${path}.${key}`);
        for (const key of ROUTE_LATENESS) near(r[key], wr[key], 60, `${path}.${key}`);
        for (const key of ["n", "holding", "stalled", "feed_optimistic"]) assert.equal(r.positions[key], wr.positions[key], `${path}.positions.${key}`);
        for (const list of ["stalled_trains", "holding_trains"]) {
          assert.equal(r.positions[list].length, wr.positions[list].length, `${path}.positions.${list}`);
          wr.positions[list].forEach((wt, j) => { const g = r.positions[list][j]; for (const key of Object.keys(wt)) (typeof wt[key] === "number" ? near(g[key], wt[key], 1e-6, `${path}.${list}[${j}].${key}`) : assert.deepEqual(g[key], wt[key], `${path}.${list}[${j}].${key}`)); });
        }
      });
      assert.equal(live.alerts.length, w.alerts.length);
      w.alerts.forEach((wa, k) => { for (const key of Object.keys(wa)) assert.deepEqual(live.alerts[k][key], wa[key], `${poll.name}/alerts[${k}].${key}`); });
      assert.equal(live.track_changes.length, w.track_changes.length);
      assert.equal(live.incidents_developing.length, w.incidents_developing.length, `${poll.name}/incidents`);
      w.incidents_developing.forEach((wi, k) => { const g = live.incidents_developing[k]; for (const key of Object.keys(wi)) (typeof wi[key] === "number" ? near(g[key], wi[key], 1e-6, `incidents[${k}].${key}`) : assert.deepEqual(g[key], wi[key], `incidents[${k}].${key}`)); });
    });
  }

  test("buildLive returns every key the site reads, with the shapes of the Python snapshot (and the model-only ones merged from liveModel)", t => {
    const poll = F.polls.polls[3];
    const holds = [{ stop_id: "633N", route_id: "6", direction: "N", dwell_sec: 200, stopped_from_ts: poll.now - 1000 }];
    const live = buildLive({ feedsRaw: feedsOf(poll), alertsDoc: F.alertsDoc, schedule: F.schedule, lineSched: F.lineSched, clientModel: F.clientModel, now: poll.now, holdsLastHour: () => holds });
    assert.equal(live.source, "engine");
    const keys = ["generated_at", "generated_ts", "source", "feeds", "trains_total", "trains_scheduled_not_started", "trains_matched", "summary", "routes", "alerts", "stations", "journeys", "learned_model",
      "track_changes", "incidents_developing", "route_choice", "leave_by", "simulation", "simulation_error", "holds_last_hour", "positions"];
    assert.deepEqual(Object.keys(live), keys);
    assert.deepEqual(live.learned_model, { ready: false }); assert.deepEqual(live.leave_by, []); assert.equal(live.simulation_error, null);
    assert.equal(live.holds_last_hour.n, 1); assert.equal(live.holds_last_hour.top_stops[0].name, "28 St");
    // stations: the monitored platform from computeBoard in forecast_station's shape
    assert.equal(live.stations.length, 1);
    const s = live.stations[0];
    assert.deepEqual(Object.keys(s), ["id", "label", "stop_id", "station_name", "direction", "routes", "status", "arrivals", "per_route", "effects", "model", "upstream_now", "scenarios"]);
    assert.equal(s.stop_id, "631N"); assert.equal(s.direction, "N"); assert.deepEqual(s.routes, ["6", "4"]); assert.ok(["normal", "degraded", "disrupted"].includes(s.status));
    assert.ok(s.arrivals.length >= 2);
    for (const a of s.arrivals) {
      for (const key of ["trip_id", "route_id", "feed_eta_ts", "model_eta_ts", "eta_lo_ts", "eta_hi_ts", "model_source", "track_changed", "position", "sched_ts", "model_lateness_sec", "now_at_stop_name", "now_lateness_sec", "started", "headway_sec", "gap"]) assert.ok(key in a, `arrival.${key}`);
      assert.ok(a.eta_lo_ts <= a.model_eta_ts && a.model_eta_ts <= a.eta_hi_ts + 1e-6);
      assert.equal(typeof a.model_lateness_sec, "number", "the synthetic trips match the schedule");
    }
    for (const r of s.routes) { const pr = s.per_route[r]; assert.ok(pr); for (const key of ["next_eta_ts", "wait_sec", "sched_headway_sec", "n_upcoming", "max_headway_sec", "gap_now"]) assert.ok(key in pr, `per_route.${key}`); assert.ok(pr.sched_headway_sec > 0); }
    assert.ok(Array.isArray(s.effects)); assert.ok(s.effects.some(e => e.kind === "alert" && e.route_id === "6"), "the 6's delay alert is an effect");
    assert.deepEqual(Object.keys(s.model), ["fitted_at", "n_arrivals", "n_days", "calibrated_routes", "carry_routes"]);
    assert.ok(s.scenarios && typeof s.scenarios.disturbed === "boolean" && Array.isArray(s.scenarios.routes));
    assert.ok(s.scenarios.disturbed, "a train of the 6 is holding upstream"); assert.ok(typeof s.scenarios.headline === "string" && s.scenarios.headline.startsWith("If the hold on the 6 "));
    const sr = s.scenarios.routes.find(r => r.route === "6"); assert.ok(sr.hold_persists && sr.clears_now && sr.baseline && sr.hold_effect);
    // simulation: the pairs the platform and the journeys need, in simulate.py's shape
    assert.deepEqual(live.simulation.map(e => `${e.route}_${e.direction}`), ["4_N", "6_N"]);
    const sim = live.simulation.find(e => e.route === "6");
    assert.ok(sim.disturbed); assert.deepEqual(Object.keys(sim.scenarios), ["baseline", "hold_persists", "clears_now"]);
    const b = sim.scenarios.baseline;
    assert.deepEqual(Object.keys(b), ["route", "direction", "scenario", "hold_extra_sec", "hold_model", "now", "stops", "trains", "per_stop", "worst_gap", "n_knock_on", "knock_on_total_sec"]);
    assert.equal(b.now, poll.now); assert.equal(b.stops.length, 14); assert.deepEqual(b.stops[9], { stop_id: "631N", name: "Grand Central-42 St" });
    assert.ok(b.worst_gap && b.worst_gap.stop_id && b.worst_gap.gap_sec > 0 && b.worst_gap.at_ts > poll.now);
    assert.ok(b.trains.every(x => Array.isArray(x.points) && x.points.every(p => p.length === 2 && Number.isInteger(p[1]))));
    assert.ok(sim.scenarios.hold_persists.hold_extra_sec > 0); assert.ok(typeof sim.scenarios.hold_persists.n_knock_on === "number");
    // journeys from planJourneys in plan_journey's shape; the typical time only comes from a model snapshot
    assert.equal(live.journeys.length, 2);
    const j = live.journeys.find(x => x.id === "usq-59");
    assert.deepEqual(Object.keys(j), ["id", "label", "legs", "options", "best", "typical_total_sec", "model", "stringline"]);
    assert.equal(j.typical_total_sec, null); assert.deepEqual(j.stringline, []); assert.deepEqual(j.model, { fitted_at: null, n_samples: 0, coef: {} });
    assert.ok(j.options.length >= 1 && j.best === j.options[0]);
    for (const key of ["depart_ts", "arrive_ts", "total_sec", "total_lo_sec", "total_hi_sec", "wait_sec", "routes", "legs", "warnings", "tight_connection"]) assert.ok(key in j.best, `best.${key}`);
    assert.ok(j.best.total_lo_sec <= j.best.total_sec && j.best.total_sec <= j.best.total_hi_sec);
    assert.deepEqual(j.best.routes, ["6", "4"]); assert.equal(j.best.legs.length, 2);
    for (const l of j.best.legs) for (const key of ["route_id", "trip_id", "from", "to", "wait_sec", "transfer_sec", "ride_sec", "ride_source", "train_lateness_sec", "train_now_at", "connection_risk", "from_name", "connection_margin_sec", "next_if_missed_sec", "board_ts", "arrive_ts"]) assert.ok(key in l, `leg.${key}`);
    assert.equal(j.best.legs[1].transfer_sec, 60); assert.ok(["tight", "ok"].includes(j.best.legs[1].connection_risk));
    // two journeys between the same stations: a route choice
    assert.equal(live.route_choice.length, 1);
    const rc = live.route_choice[0];
    assert.equal(rc.origin, "14 St-Union Sq"); assert.equal(rc.destination, "59 St"); assert.equal(rc.alternatives.length, 2);
    assert.ok(rc.recommendation.startsWith(`Take the ${rc.best_label}: arrives `)); assert.equal(rc.alternatives[0].vs_best_sec, 0); assert.ok(rc.alternatives[1].vs_best_sec >= 0);
    for (const key of ["id", "label", "routes", "depart_ts", "arrive_ts", "total_sec", "range_sec", "vs_best_sec", "tight_connection"]) assert.ok(key in rc.alternatives[0], `alternative.${key}`);
    // incidents and alerts as the Live page reads them
    assert.ok(live.incidents_developing.length === 1 && live.incidents_developing[0].kind === "holding" && typeof live.incidents_developing[0].first_seen_ts === "number");
    for (const a of live.alerts) { for (const key of ["alert_id", "alert_type", "cause_category", "routes", "header", "active_start", "planned"]) assert.ok(key in a); assert.equal(a.planned, false); }
    // the model-only fields merge from a model-backed snapshot
    const liveModel = { learned_model: { ready: true, n_train: 5, mae_model: 40, mae_feed: 50, trained_at: "x" }, leave_by: [{ id: "usq-59", hours: [] }],
      journeys: [{ id: "usq-59", typical_total_sec: 1234, model: { fitted_at: "y", n_samples: 9, coef: { 0: { a: 1 } } } }], stations: [{ id: "gc", model: { fitted_at: "z", n_arrivals: 100, n_days: 3, calibrated_routes: ["6"], carry_routes: [] } }] };
    const merged = buildLive({ feedsRaw: feedsOf(poll), alertsDoc: F.alertsDoc, schedule: F.schedule, lineSched: F.lineSched, clientModel: F.clientModel, now: poll.now, liveModel });
    assert.deepEqual(merged.learned_model, liveModel.learned_model); assert.deepEqual(merged.leave_by, liveModel.leave_by);
    assert.equal(merged.journeys.find(x => x.id === "usq-59").typical_total_sec, 1234); assert.equal(merged.journeys.find(x => x.id === "usq-59-express").typical_total_sec, null);
    assert.equal(merged.stations[0].model.n_arrivals, 100); assert.equal(merged.holds_last_hour, null, "no hold rows: null, as the Python without a store");
    assert.ok(merged.route_choice[0].recommendation.includes("usually the") || merged.route_choice[0].typical_best_id === merged.route_choice[0].best_id);
    // JSON-safe: no NaN or undefined anywhere
    const text = JSON.stringify(live);
    assert.ok(!/NaN|Infinity/.test(text));
    // CPU time on the corridor fixture (one feed, 4 lines): the Worker runs this every poll
    const times = [];
    for (let k = 0; k < 15; k++) { const t0 = performance.now(); buildLive({ feedsRaw: feedsOf(poll), alertsDoc: F.alertsDoc, schedule: F.schedule, lineSched: F.lineSched, clientModel: F.clientModel, now: poll.now }); times.push(performance.now() - t0); }
    times.sort((a, b) => a - b);
    t.diagnostic(`buildLive on the synthetic fixture: median ${times[7].toFixed(2)} ms, min ${times[0].toFixed(2)} ms, max ${times[14].toFixed(2)} ms over 15 runs`);
    console.log(`buildLive CPU on the synthetic fixture: median ${times[7].toFixed(2)} ms (min ${times[0].toFixed(2)}, max ${times[14].toFixed(2)})`);
  });

  test("buildLive degrades: no feeds, no schedule, an unparsable feed, no alerts document", () => {
    const empty = buildLive({ feedsRaw: {}, alertsDoc: null, schedule: null, lineSched: null, clientModel: null, now: 1788949200 });
    assert.deepEqual(empty.routes, []); assert.deepEqual(empty.stations, []); assert.deepEqual(empty.journeys, []); assert.equal(empty.trains_total, 0); assert.deepEqual(empty.summary, { good: 0, degraded: 0, disrupted: 0 });
    assert.equal(empty.generated_at, "2026-09-09T06:20:00-04:00"); assert.equal(empty.holds_last_hour, null);
    const poll = F.polls.polls[0];
    const junk = buildLive({ feedsRaw: { ...feedsOf(poll), ace: new Uint8Array([0xff, 0xff, 0xff]) }, alertsDoc: F.alertsDoc, schedule: F.schedule, lineSched: F.lineSched.lines, clientModel: F.clientModel, now: poll.now });
    assert.deepEqual(junk.feeds, ["1234567S", "ace"]); assert.equal(junk.routes.length, 4, "the readable feed still makes the board; lines map or whole file both work");
    const noSched = buildLive({ feedsRaw: feedsOf(poll), alertsDoc: F.alertsDoc, schedule: { lines: {}, targets: {} }, lineSched: {}, now: poll.now });
    assert.equal(noSched.routes.length, 4); assert.ok(noSched.routes.every(r => r.sched_headway_sec === null && r.median_lateness_sec === null && r.max_gap_sec > 0), "without a schedule the gaps still read, nothing else does");
    assert.ok(noSched.positions.n_with_position > 0 && noSched.positions.holding === 0, "positions are kept, holds not judged without the line");
  });
}
