// alerts.json: the port against the Python current_alerts / assess_alerts on the live fixture's moments and on the
// hand-made assess_alert cases (engine/test/fixtures/live/expected.json), plus the rules on their own.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { assessAlerts, assessAlert, assessDelayAlerts, currentAlerts, feedFromRoutes, phaseNow, extractStation, extractDirection, clearProbabilities, interpret, PRIORITY } from "../src/assess.js";
import { buildLive } from "../src/live.js";
import { alertsFrame } from "../src/alerts.js";

const DIR = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "live");
const have = existsSync(join(DIR, "expected.json"));
const load = name => JSON.parse(readFileSync(join(DIR, name), "utf8"));

/** Deep equality with a tolerance on numbers (both sides already rounded as the Python rounds). */
function same(got, want, path, tol = 1e-6) {
  if (typeof want === "number" && typeof got === "number") { assert.ok(Math.abs(got - want) <= tol, `${path}: ${got} vs ${want}`); return; }
  if (Array.isArray(want)) { assert.ok(Array.isArray(got), `${path}: not an array`); assert.equal(got.length, want.length, `${path}: length ${got.length} vs ${want.length}`); want.forEach((w, i) => same(got[i], w, `${path}[${i}]`, tol)); return; }
  if (want && typeof want === "object") { assert.ok(got && typeof got === "object", `${path}: not an object (${got})`); for (const k of Object.keys(want)) same(got[k], want[k], `${path}.${k}`, tol); return; }
  assert.equal(got ?? null, want ?? null, path);
}

test("phase_now: the rules on what is knowable now", () => {
  assert.equal(phaseNow(5, 300, true, 300, null), "in effect");
  assert.equal(phaseNow(30, 130, true, 400, null), "waning", "under half the peak: receding");
  assert.equal(phaseNow(30, 60, true, 400, null), "waning", "back under the margin with no recovery clock yet");
  assert.equal(phaseNow(30, 60, true, 400, 4), "waning"); assert.equal(phaseNow(30, 60, true, 400, 10), "stale"); assert.equal(phaseNow(30, null, true, 400, 12), "stale");
  assert.equal(phaseNow(5, null, false, 0, null), "starting"); assert.equal(phaseNow(29, 10, false, 0, null), "starting"); assert.equal(phaseNow(30, null, false, 0, null), "unconfirmed");
  assert.equal(phaseNow(25, null, false, 0, null, 10, 20), "unconfirmed", "the calibrated never_min");
  assert.deepEqual(PRIORITY, { "in effect": 0, starting: 1, waning: 2, unconfirmed: 3, stale: 4 });
});

test("the station and direction a header names", () => {
  assert.equal(extractStation("[6] trains are running with delays in both directions while we address a switch problem at Pelham Bay Park."), "Pelham Bay Park");
  assert.equal(extractStation("[A][C] trains are running with delays after we moved a train that had its brakes activated near Utica Av."), "Utica Av");
  assert.equal(extractStation("Southbound [F] trains are delayed because of signal problems at W 4 St-Wash Sq and 2 Av."), "W 4 St-Wash Sq", "a lowercase word ends the name");
  assert.equal(extractStation("Delays in Brooklyn after a sick customer at the station."), null, "a borough and 'the station' are not stations");
  assert.equal(extractStation("Trains are running slowly."), null);
  assert.equal(extractStation("Service change between Jay St-MetroTech and Hoyt St"), "Jay St-MetroTech", "a no-break space reads as a space");
  assert.equal(extractStation("Delays at 14 St and"), "14 St", "a trailing conjunction is trimmed");
  assert.equal(extractDirection("Uptown [6] trains are delayed"), "N"); assert.equal(extractDirection("Manhattan-bound [F] trains skip"), "N"); assert.equal(extractDirection("Brooklyn-bound [A] trains are delayed"), "S");
  assert.equal(extractDirection("[6] trains are running with delays in both directions"), "both"); assert.equal(extractDirection("Downtown and uptown"), "N", "the first rule in order wins"); assert.equal(extractDirection("Delays"), "unknown");
});

test("clear probabilities: conditional on still being posted, held at the ends, the expected remaining minutes by the trapezoid", () => {
  const curve = [1, 0.5, 0.25];   // every 10 min
  const [p, e] = clearProbabilities(curve, 0, 10, 0);
  assert.ok(Math.abs(p[15] - (1 - 0.375)) < 1e-12); assert.ok(Math.abs(p[30] - 0.75) < 1e-12); assert.equal(p[60], 0.75, "held at the last point");
  assert.ok(e > 0 && e < 20, `expected ${e}`);
  const [p2, e2] = clearProbabilities([], 0, 10, 5);
  assert.deepEqual(p2, { 15: 0, 30: 0, 60: 0 }); assert.equal(e2, 0, "no curve: nothing clears, nothing to integrate");
  const [p3] = clearProbabilities([0.01, 0.005], 0, 10, 0);
  assert.ok(p3[15] <= 1 && p3[15] >= 0, "a floor of 0.02 on S(t) keeps the ratio sane");
  assert.equal(interpret("starting", 7, null, 0, null, false, 0.4, 20, "on the 6"), "starting · posted 7 min ago, nothing in the feed on the 6 yet; alerts that register do so within 20 min");
  assert.equal(interpret("in effect", 12.4, 150, 150, null, true, 0.3, 20, "on the 6", 31.6), "in effect · trains 2 min late on the 6, 12 min in · typically 32 min to go");
});

test("feed_from_routes: both directions pooled, the practical median weighted by trains, held and stalled together", () => {
  const routes = [
    { route_id: "6", trains: 4, median_practical_sec: 100, median_lateness_sec: 500, positions: { holding: 1, stalled: 0 } },
    { route_id: "6", trains: 2, median_practical_sec: null, median_lateness_sec: 400, positions: { holding: 0, stalled: 1 } },
    { route_id: "4", trains: 0, median_practical_sec: null, median_lateness_sec: null, positions: {} },
  ];
  assert.deepEqual(feedFromRoutes(routes), { "6": { lateness_sec: (100 * 4 + 400 * 2) / 6, n_trains: 6, n_held: 2 }, "4": { lateness_sec: 0, n_trains: 0, n_held: 0 } });
});

test("current alerts: within the 24 h look-back, active first, delays before planned before notices, newest first, at most 400", () => {
  const now = 100000;
  const rows = [
    { alert_id: "n", alert_type: "Station Notice", header: "x", active_start: now - 100, active_end: null, updated_at: now - 100, routes: ["6"], planned: false, cause_category: "unknown" },
    { alert_id: "p", alert_type: "Planned - Reroute", header: "x", active_start: now - 50, active_end: now + 50, updated_at: null, routes: ["6"], planned: true, cause_category: "planned_work" },
    { alert_id: "d-old", alert_type: "Delays", header: "x", active_start: now - 30 * 3600, active_end: now - 23 * 3600, updated_at: null, routes: ["6"], planned: false, cause_category: "signal" },
    { alert_id: "d-gone", alert_type: "Delays", header: "x", active_start: now - 30 * 3600, active_end: now - 25 * 3600, updated_at: null, routes: ["6"], planned: false, cause_category: "signal" },
    { alert_id: "d", alert_type: "Delays", header: "x", active_start: now - 10, active_end: null, updated_at: now - 10, routes: ["6"], planned: false, cause_category: "signal" },
    { alert_id: "d2", alert_type: "Delays", header: "x", active_start: now - 5, active_end: null, updated_at: now - 5, routes: ["6"], planned: false, cause_category: "signal" },
    { alert_id: "d-nostart", alert_type: "Delays", header: "x", active_start: null, active_end: null, updated_at: now - 5, routes: ["6"], planned: false, cause_category: "signal" },
    { alert_id: "nothing", alert_type: "Delays", header: "x", active_start: null, active_end: null, updated_at: null, routes: ["6"], planned: false, cause_category: "signal" },
  ];
  const cur = currentAlerts(rows, now);
  assert.deepEqual(cur.map(a => a.alert_id), ["d2", "d", "d-nostart", "p", "n", "d-old"]);
  assert.deepEqual(cur.map(a => a.active_now), [true, true, true, true, true, false]);
  assert.deepEqual(Object.keys(cur[0]), ["alert_id", "alert_type", "planned", "kind", "cause_category", "active_start", "active_end", "created_at", "updated_at", "routes", "header", "active_now"]);
  assert.equal(cur[3].kind, "planned"); assert.equal(cur[3].planned, true); assert.equal(cur[4].kind, "notice");
  const many = Array.from({ length: 450 }, (_, i) => ({ ...rows[4], alert_id: `m${i}` }));
  assert.equal(currentAlerts(many, now).length, 400);
});

test("assess_alerts: only unplanned delay alerts, never SI alone; the order a rider reads them", () => {
  const model = { grid_min: 10, lifetime: { all: { n: 50, survival: [1, 0.8, 0.6, 0.4, 0.2] } } };
  const now = 1788958353;
  const rows = [
    { alert_id: "si", alert_type: "Delays", header: "[SIR] delays", routes: ["SI"], created_at: now - 600 },
    { alert_id: "planned", alert_type: "Planned - Delays", header: "planned work", routes: ["6"], created_at: now - 600 },
    { alert_id: "suspended", alert_type: "Part Suspended", header: "no service", routes: ["6"], created_at: now - 600 },
    { alert_id: "young", alert_type: "Delays", header: "[6] delays", routes: ["6"], created_at: now - 300 },
    { alert_id: "late", alert_type: "Delays", header: "[4] delays", routes: ["4"], created_at: now - 1500 },
    { alert_id: "old", alert_type: "Delays", header: "[A] delays", routes: ["A"], created_at: now - 3000 },
    { alert_id: "none", alert_type: "Delays", header: "delays", routes: [], created_at: now - 300 },
  ];
  const feed = { "4": { lateness_sec: 400, n_trains: 5, n_held: 0 } };
  const out = assessDelayAlerts(rows, model, now, feed);
  assert.deepEqual(out.map(a => [a.alert_id, a.phase]), [["late", "in effect"], ["young", "starting"], ["old", "unconfirmed"]]);
  assert.equal(out[0].active, true); assert.equal(out[2].active, false); assert.equal(out[0].status, "active"); assert.equal(out[1].status, "fresh");
  assert.equal(out[0].trajectory.excess_now_sec, 400); assert.equal(out[0].trajectory.peak_excess_sec, 400); assert.deepEqual(out[0].trajectory.bins, []);
  assert.equal(out[0].basis, "all alerts"); assert.ok(out[0].interpretation.startsWith("in effect · trains 7 min late on the 4, 25 min in · typically "));
  // a history (from a caller that has one) sets the phase; the boards override a quiet history when trains are late now
  const h = assessAlert(rows[5], model, now, null, { phase: "stale", excess_now_sec: 0, peak_excess_sec: 300, recovered_min: 15, seen: true, local: true, bins: [{ age_min: 0, excess_sec: 300, n: 4 }] });
  assert.equal(h.phase, "stale"); assert.equal(h.trajectory.bins.length, 1); assert.equal(h.trajectory.local, true);
  const h2 = assessAlert(rows[4], model, now, feed, { phase: "stale", excess_now_sec: 0, peak_excess_sec: 300, recovered_min: 15, seen: true, local: false });
  assert.equal(h2.phase, "in effect"); assert.equal(h2.trajectory.excess_now_sec, 400);
});

test("assessAlerts bundles alerts.json: the current rows, an assessment on each active delay, no prewarnings, New York times", () => {
  const model = { grid_min: 10, lifetime: { all: { n: 50, survival: [1, 0.8, 0.6, 0.4, 0.2] } } };
  const now = 1788958353.5;
  const rows = [{ alert_id: "d", alert_type: "Delays", header: "[6] delays at 28 St", routes: ["6"], created_at: now - 900, active_start: now - 900, active_end: null, updated_at: now - 900, planned: false, cause_category: "signal", last_seen_ts: now }];
  const out = assessAlerts(rows, { delayModel: model, live: { routes: [{ route_id: "6", direction: "N", trains: 3, median_practical_sec: 200, positions: { holding: 0, stalled: 0 } }] }, now });
  assert.deepEqual(Object.keys(out), ["generated_at", "generated_ts", "alerts", "prewarnings"]);
  assert.equal(out.generated_at, "2026-09-09T08:52:33.500000-04:00"); assert.equal(out.generated_ts, now); assert.deepEqual(out.prewarnings, []);
  assert.equal(out.alerts.length, 1); assert.equal(out.alerts[0].assessment.phase, "in effect"); assert.equal(out.alerts[0].assessment.station, "28 St");
  assert.ok(out.alerts[0].assessment.text.includes("posted 8:37 (15 min ago)"), out.alerts[0].assessment.text);
  const bare = assessAlerts(rows, { now });
  assert.equal(bare.alerts[0].assessment, undefined, "no model: the rows alone");
});

if (have) {
  const schedule = load("schedule.json"), lineSched = load("lines.json"), clientModel = load("client_model.json"), alertsDoc = load("alerts.json"), delayModel = load("delay_model.json");
  const polls = load("polls.json"), expected = load("expected.json");
  const rows = alertsFrame(alertsDoc).map(r => ({ ...r, last_seen_ts: 0 }));

  for (const [i, poll] of polls.polls.entries()) {
    const want = expected.moments[i];
    test(`parity: ${poll.name} — current alerts and their assessments as the Python had them (from the Python routes, and from the port's)`, () => {
      const cur = currentAlerts(rows, poll.now);
      assert.deepEqual(cur.map(a => a.alert_id), want.current.map(a => a.alert_id), "current_alerts order");
      want.current.forEach((w, k) => same(cur[k], w, `${poll.name}/current[${k}]`));
      const feed = feedFromRoutes(want.live.routes);
      assert.deepEqual(feed, want.feed);
      const assessed = assessDelayAlerts(cur.filter(a => a.active_now), delayModel, poll.now, feed);
      assert.deepEqual(assessed.map(a => a.alert_id), want.assessed.map(a => a.alert_id), "assess_alerts order and selection");
      want.assessed.forEach((w, k) => same(assessed[k], w, `${poll.name}/assessed[${w.alert_id}]`));
      // the bundle attaches each assessment to its row
      const fromPython = assessAlerts(rows, { delayModel, live: { routes: want.live.routes }, now: poll.now });
      assert.deepEqual(fromPython.alerts.map(a => a.alert_id), cur.map(a => a.alert_id));
      for (const w of want.assessed) same(fromPython.alerts.find(a => a.alert_id === w.alert_id).assessment, w, `${poll.name}/bundle[${w.alert_id}]`);
      assert.ok(fromPython.alerts.filter(a => a.assessment).length === want.assessed.length);
      // the same from the port's own live snapshot: phases and statuses hold (the feed figures may differ by the lateness tolerance)
      const feedsRaw = Object.fromEntries(Object.entries(poll.feeds).map(([k, b64]) => [k, new Uint8Array(Buffer.from(b64, "base64"))]));
      const live = buildLive({ feedsRaw, alertsDoc, schedule, lineSched, clientModel, now: poll.now });
      const mine = assessDelayAlerts(cur.filter(a => a.active_now), delayModel, poll.now, feedFromRoutes(live.routes));
      assert.deepEqual(mine.map(a => [a.alert_id, a.phase, a.status, a.active]), want.assessed.map(a => [a.alert_id, a.phase, a.status, a.active]));
      mine.forEach((a, k) => { assert.ok(Math.abs(a.feed.lateness_sec - want.assessed[k].feed.lateness_sec) <= 60); assert.equal(a.feed.n_held, want.assessed[k].feed.n_held); });
    });
  }

  test("parity: assess_alert on hand-made alerts and feed readings at several ages (every phase and status)", () => {
    const seen = new Set();
    for (const u of expected.units) {
      const feed = u.feed === "none" ? null : u.feed === "late" ? { "6": { lateness_sec: 300, n_trains: 6, n_held: 1 } } : u.feed === "normal" ? { "6": { lateness_sec: 60, n_trains: 5, n_held: 0 }, "4": { lateness_sec: 0, n_trains: 4, n_held: 0 } }
        : u.feed === "thin" ? { "6": { lateness_sec: 60, n_trains: 1, n_held: 0 } } : u.feed === "held-only" ? { "6": { lateness_sec: 0, n_trains: 4, n_held: 2 } } : { "6": { lateness_sec: 150, n_trains: 4, n_held: 0 } };
      const got = assessAlert(u.alert, delayModel, expected.moments[2].now, feed);
      same(got, u.assessment, `unit[${u.alert.alert_id} age ${u.age_min} feed ${u.feed}]`);
      seen.add(`${got.phase}|${got.status}`);
    }
    assert.ok(expected.units.length >= 60);
    for (const p of ["in effect", "waning", "starting", "unconfirmed", "stale"]) assert.ok([...seen].some(s => s.startsWith(p + "|")), `phase ${p} covered`);
    for (const s of ["fresh", "active", "standing", "likely stale", "aging"]) assert.ok([...seen].some(x => x.endsWith("|" + s)), `status ${s} covered`);
  });
}
