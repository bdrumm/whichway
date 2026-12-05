// The Durable Object tick with fakes: the handmade parity polls go through the whole path (fetch → trackers → D1 →
// state → documents) and D1 ends up with exactly what the Python trackers emitted; a restart mid-run changes
// nothing; a D1 outage parks the tick in the outbox and the next tick drains it; alerts go every fourth tick.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { FakeD1, FakeR2, FakeStorage, FakeState, fakeFetch } from "./fakes.mjs";
import { replay, dedupeLast } from "./replay.mjs";
import { Poller, putChunked, getChunked, SITE_REFRESH_SEC, SITE_RETRY_BASE_SEC, CHUNK_BYTES, OUTBOX_MAX_ATTEMPTS } from "../src/poller.js";
import { ensureGlobal, dayRows, listDayTables, DAY_TABLES, RowBatch } from "../src/d1.js";
import { FEED_KEYS, feedUrl, alertsUrl } from "../src/config.js";
import { localDate } from "../src/nydate.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const doc = JSON.parse(readFileSync(join(HERE, "fixtures", "parity", "handmade", "polls.json"), "utf8"));
const FEED = doc.polls[0].feed;                     // "ace"
const LIVE = join(HERE, "fixtures", "live");
const site = f => JSON.parse(readFileSync(join(LIVE, f), "utf8"));
const SITE_BASE = "https://site.test/data";

/** A fetch that serves poll k of the fixture for its feed on the k-th call, errors for two feeds, 500 for the rest. */
function feedsFetch() {
  const counts = new Map();
  const routes = {
    [alertsUrl()]: { body: site("alerts.json"), headers: { "content-type": "application/json" } },
    [`${SITE_BASE}/client_schedule.json`]: { body: site("schedule.json") },
    [`${SITE_BASE}/client_lines.json`]: { body: site("lines.json") },
    [`${SITE_BASE}/client_model.json`]: { body: site("client_model.json") },
    [`${SITE_BASE}/delay_model.json`]: { body: site("delay_model.json") },
  };
  for (const key of FEED_KEYS) {
    routes[feedUrl(key)] = () => {
      const k = counts.get(key) || 0; counts.set(key, k + 1);
      if (key === FEED) { const p = doc.polls[Math.min(k, doc.polls.length - 1)]; return { body: new Uint8Array(Buffer.from(p.pb, "base64")), headers: { "content-type": "application/x-protobuf" } }; }
      if (key === "si") return new Error("connect timeout");
      return { status: 503, body: "upstream" };
    };
  }
  return fakeFetch(routes);
}

async function freshEnv() {
  const db = new FakeD1(); await ensureGlobal(db);
  const lake = new FakeR2();
  await lake.put("config/stops_of_interest.json", JSON.stringify({ stops: ["A31N", "A34S"], sample_stops: ["A31N", "A34S"] }));
  return { DB: db, LAKE: lake, SITE_BASE, FETCH_IMPL: feedsFetch() };
}

const tableRows = async (db, kind) => { const out = []; for (const t of await listDayTables(db)) if (t.kind === kind) out.push(...await dayRows(db, kind, t.day)); return out; };

function sameAsReplay(got, want, key, label) {
  const w = dedupeLast(want, key);
  assert.equal(got.length, w.length, `${label}: ${got.length} rows in D1, ${w.length} emitted`);
  const g = new Map(got.map(r => [key.map(k => r[k]).join("|"), r]));
  for (const r of w) {
    const x = g.get(key.map(k => r[k]).join("|"));
    assert.ok(x, `${label}: missing ${key.map(k => r[k]).join("|")}`);
    for (const c of Object.keys(x)) if (c in r) { const a = x[c], b = r[c]; if (typeof b === "number") assert.ok(Math.abs(a - b) < 1e-6, `${label}.${c}`); else assert.equal(a, b ?? null, `${label}.${c}`); }
  }
}

test("ticks over the handmade polls write what the Python trackers emitted; health and state follow", async () => {
  const env = await freshEnv();
  const state = new FakeState();
  const p = new Poller(state, env);
  for (const poll of doc.polls) await p.runTick(poll.ts);
  const want = replay({ ...doc, options: { ...doc.options, sample_stops: ["A31N", "A34S"] } });   // the lake's config samples these
  const db = env.DB;
  sameAsReplay(await tableRows(db, "arrivals"), want.arrivals, ["trip_key", "stop_id"], "arrivals");
  sameAsReplay(await tableRows(db, "eta_samples"), want.eta_samples, ["trip_key", "stop_id", "at_stop"], "eta_samples");
  sameAsReplay(await tableRows(db, "dwells"), want.dwells, ["trip_key", "stop_id"], "dwells");
  sameAsReplay(await tableRows(db, "segment_runs"), want.segment_runs, ["trip_key", "to_stop"], "segment_runs");
  const snaps = await tableRows(db, "snapshots");
  assert.equal(snaps.length, doc.polls.length, "one snapshot per poll of the one feed that answered");
  assert.ok(snaps.every(s => s.feed === FEED));
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM polls").first()).n, doc.polls.length);
  const feedCol = await db.prepare(`SELECT DISTINCT feed FROM arrivals_${localDate(doc.polls[0].ts).replace(/-/g, "_")}`).all();
  assert.deepEqual(feedCol.results.map(r => r.feed), [FEED]);
  // health
  const h = p.health(doc.polls.at(-1).ts + 10);
  assert.equal(h.ok, true); assert.equal(h.tick.n, doc.polls.length); assert.equal(h.tick.age_sec, 10);
  assert.equal(h.feeds[FEED].ok, true); assert.equal(h.feeds[FEED].status, "ok");
  assert.equal(h.feeds.si.status, "error"); assert.match(h.feeds.si.error, /connect timeout/); assert.equal(h.feeds.si.fails, doc.polls.length);
  assert.equal(h.feeds.g.status, "error"); assert.match(h.feeds.g.error, /HTTP 503/);
  assert.equal(h.d1.last_error, null); assert.equal(h.d1.outbox, 0); assert.ok(h.d1.rows_written_today > 0); assert.equal(h.d1.writes_today, doc.polls.length);
  assert.equal(h.config.stops_of_interest, 2); assert.equal(h.site.loaded_ts, doc.polls[0].ts);
  assert.deepEqual(h.site.errors, {}); assert.equal(h.trackers[FEED].trips >= 0, true);
  assert.equal(h.errors.length, 0, JSON.stringify(h.errors));
  // alerts every 4th tick (and the first): the book has the fixture's alerts, D1 the rows, the dirty mark for alerts
  assert.equal(env.FETCH_IMPL.calls.filter(c => c.url === alertsUrl()).length, 1 + Math.floor(doc.polls.length / 4), "once at the first tick, then every fourth");
  assert.ok(p.book.entries.size > 0);
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM alerts").first()).n, p.book.entries.size);
  assert.ok((await db.prepare("SELECT COUNT(*) n FROM dirty_days WHERE tbl='alerts'").first()).n >= 1);
  // the site was loaded once (hourly refresh), the lake config read, the raw bytes kept, the documents built
  assert.equal(env.FETCH_IMPL.calls.filter(c => c.url === `${SITE_BASE}/client_schedule.json`).length, 1);
  assert.ok(p.raw.get(FEED).bytes.length > 0);
  assert.ok(p.docs.live && p.docs.alerts, "live.json and alerts.json built");
  const live = JSON.parse(p.docs.live.body);
  assert.equal(live.source, "engine"); assert.equal(typeof live.generated_at, "string");
  const alerts = JSON.parse(p.docs.alerts.body);
  assert.ok(Array.isArray(alerts.alerts)); assert.deepEqual(alerts.prewarnings, []);
  // the object's own fetch surface
  const r = await p.fetch(new Request("https://poller/live.json"));
  assert.equal(r.status, 200); assert.ok(r.headers.get("etag")); assert.equal(r.headers.get("x-generated-ts"), String(doc.polls.at(-1).ts));
  const f = await p.fetch(new Request(`https://poller/feeds/${FEED}`));
  assert.equal(f.status, 200); assert.equal(f.headers.get("content-type"), "application/x-protobuf"); assert.equal((await f.arrayBuffer()).byteLength, p.raw.get(FEED).bytes.length);
  assert.equal((await p.fetch(new Request("https://poller/feeds/si"))).status, 404);
  assert.equal((await p.fetch(new Request("https://poller/feeds/alerts.json"))).status, 200);
  // storage: the tracker state per feed, the alert book, the tick, the config; no outbox
  const keys = [...state.storage.map.keys()];
  assert.ok(keys.includes(`tr:${FEED}:meta`) && keys.includes(`tr:${FEED}:0`) && keys.includes("ab:meta") && keys.includes("tick") && keys.includes("cfg"));
  assert.ok(!keys.some(k => k.startsWith("outbox:")));
  assert.ok(!keys.includes("tr:si:meta"), "a feed that never answered has no state");
});

test("a restart in the middle of the run leaves D1 identical to an uninterrupted run", async () => {
  const whole = await freshEnv();
  const a = new Poller(new FakeState(), whole);
  for (const poll of doc.polls) await a.runTick(poll.ts);
  const split = await freshEnv();
  const storage = new FakeStorage();
  const b = new Poller(new FakeState(storage), split);
  const k = 7;
  for (const poll of doc.polls.slice(0, k)) await b.runTick(poll.ts);
  const c = new Poller(new FakeState(storage), split);      // a new object over the same storage: eviction or deploy
  await c.restored;
  assert.equal(c.tick.n, k); assert.equal(c.trackers.get(FEED).at.state.size, b.trackers.get(FEED).at.state.size);
  assert.equal(c.book.entries.size, b.book.entries.size);
  for (const poll of doc.polls.slice(k)) await c.runTick(poll.ts);
  for (const kind of Object.keys(DAY_TABLES)) {
    const x = await tableRows(whole.DB, kind), y = await tableRows(split.DB, kind);
    assert.deepEqual(y, x, kind);
  }
  assert.equal(c.tick.n, doc.polls.length);
});

test("a D1 outage parks the tick in the outbox; the next tick drains it in the same transaction", async () => {
  const env = await freshEnv();
  const state = new FakeState();
  const p = new Poller(state, env);
  for (const poll of doc.polls.slice(0, 4)) await p.runTick(poll.ts);
  env.DB.failNext = 1;
  await p.runTick(doc.polls[4].ts);
  assert.match(p.tick.d1.last_error, /unavailable/);
  assert.equal(p.tick.d1.outbox, 1);
  assert.equal([...state.storage.map.keys()].filter(k => k.startsWith("outbox:")).length, 1);
  const before = (await env.DB.prepare("SELECT COUNT(*) n FROM polls").first()).n;
  assert.equal(before, 4);
  await p.runTick(doc.polls[5].ts);
  assert.equal(p.tick.d1.last_error, null); assert.equal(p.tick.d1.outbox, 0);
  assert.equal([...state.storage.map.keys()].filter(k => k.startsWith("outbox:")).length, 0);
  // the rows of the failed tick are there (the snapshot row for poll 4 proves it)
  const snaps = await tableRows(env.DB, "snapshots");
  assert.deepEqual(snaps.map(s => s.fetched_at).sort(), doc.polls.slice(0, 6).map(x => x.ts).sort());
  for (const poll of doc.polls.slice(6)) await p.runTick(poll.ts);
  sameAsReplay(await tableRows(env.DB, "arrivals"), replay(doc).arrivals, ["trip_key", "stop_id"], "arrivals after an outage");
  // an outage that lasts: the outbox is capped, oldest dropped
  env.DB.failNext = 40;
  for (let i = 0; i < 25; i++) await p.runTick(doc.polls.at(-1).ts + 30 * (i + 1));
  assert.ok(p.tick.d1.outbox <= 20);
  assert.ok([...state.storage.map.keys()].filter(k => k.startsWith("outbox:")).length <= 20);
});

test("alarm(): the next alarm is set first, a failing tick is recorded, not thrown; ensureAlarm starts a stopped loop", async () => {
  const env = await freshEnv();
  env.FETCH_IMPL = fakeFetch({ default: new Error("network down") });
  const state = new FakeState();
  const p = new Poller(state, env);
  const t0 = Date.now();
  await p.alarm();
  assert.ok(state.storage.alarm >= t0 + 30000 - 5 && state.storage.alarm <= t0 + 30000 + 5000);
  assert.equal(p.tick.n, 1);
  assert.ok(Object.values(p.tick.feeds).every(f => f.status === "error"));
  assert.ok(p.site && Object.keys(p.site.errors).length >= 4, "site files could not be loaded, recorded per file");
  assert.equal(p.docs.live, null, "no boards without a schedule");
  assert.equal((await p.fetch(new Request("https://poller/live.json"))).status, 503);
  state.storage.alarm = null;
  assert.equal(await p.ensureAlarm(), true); assert.equal(await p.ensureAlarm(), false);
  const h = JSON.parse(await (await p.fetch(new Request("https://poller/health"))).text());
  assert.equal(h.ok, false);
  const st = await p.fetch(new Request("https://poller/admin/stop", { method: "POST" }));
  assert.equal(st.status, 200); assert.equal(state.storage.alarm, null);
});

test("the site is refreshed hourly and a changed stops_of_interest reaches the trackers; flush writes the pending stops", async () => {
  const env = await freshEnv();
  const p = new Poller(new FakeState(), env);
  await p.runTick(doc.polls[0].ts);
  assert.deepEqual([...p.trackers.get(FEED).at.sampleStops].sort(), ["A31N", "A34S"]);
  await env.LAKE.put("config/stops_of_interest.json", JSON.stringify({ stops: ["A31N"], sample_stops: ["A31N"] }));
  await p.runTick(doc.polls[1].ts);
  assert.deepEqual([...p.trackers.get(FEED).at.sampleStops], ["A31N", "A34S"], "not before the hour");
  await p.runTick(doc.polls[1].ts + SITE_REFRESH_SEC + 1);
  assert.deepEqual([...p.trackers.get(FEED).at.sampleStops], ["A31N"]);
  assert.equal(env.FETCH_IMPL.calls.filter(c => c.url === `${SITE_BASE}/client_schedule.json`).length, 2);
  const pending = p.trackers.get(FEED).at.pending();
  const n = await p.flush(doc.polls[1].ts + 2 * SITE_REFRESH_SEC);
  assert.ok(n >= 0 && n <= pending);
  const flushed = await env.DB.prepare("SELECT COUNT(*) n FROM arrivals_" + localDate(doc.polls[0].ts).replace(/-/g, "_") + " WHERE source = 'flush'").first();
  assert.equal(flushed.n, n);
});

test("chunked storage: a value larger than a chunk round-trips and shrinking frees the extra keys", async () => {
  const s = new FakeStorage();
  const big = new Uint8Array(250 * 1024); for (let i = 0; i < big.length; i++) big[i] = i % 251;
  const n = await putChunked(s, "x", big);
  assert.equal(n, 3); assert.equal(s.map.size, 4);
  const back = await getChunked(s, "x");
  assert.equal(back.n, 3); assert.deepEqual(back.bytes, big);
  const n2 = await putChunked(s, "x", new Uint8Array(10), n);
  assert.equal(n2, 1); assert.equal(s.map.size, 2);
  assert.equal(await getChunked(s, "nope"), null);
});

test("sampleStops defaults to an empty Set when config/stops_of_interest.json is absent", async () => {
  const db = new FakeD1(); await ensureGlobal(db);
  const lake = new FakeR2(); // no config/stops_of_interest.json
  const env = { DB: db, LAKE: lake, SITE_BASE, FETCH_IMPL: feedsFetch() };
  const p = new Poller(new FakeState(), env);
  for (const poll of doc.polls) await p.runTick(poll.ts);
  assert.equal(p.trackers.get(FEED).at.sampleStops.size, 0);
  assert.deepEqual(await tableRows(db, "eta_samples"), [], "zero eta_samples emitted without stops_of_interest");
});

test("loadSite failure does not pin loaded_ts for an hour; exponential backoff retries and recovers", async () => {
  const db = new FakeD1(); await ensureGlobal(db);
  const lake = new FakeR2();
  let failSchedule = true;
  const baseFetch = feedsFetch();
  const wrapped = async (url, init) => {
    if (url === `${SITE_BASE}/client_schedule.json` && failSchedule) return new Response("unavailable", { status: 503 });
    return baseFetch(url, init);
  };
  const env = { DB: db, LAKE: lake, SITE_BASE, FETCH_IMPL: wrapped };
  const p = new Poller(new FakeState(), env);
  const t0 = doc.polls[0].ts;
  await p.runTick(t0);
  assert.equal(p.site.loaded_ts, null, "loaded_ts stays null when client_schedule.json fails");
  assert.equal(p.site.fail_count, 1);
  assert.equal(p.site.next_refresh_ts, t0 + SITE_RETRY_BASE_SEC);
  assert.equal(p.docs.live, null);
  // 15s later: backoff has not elapsed yet
  await p.runTick(t0 + 15);
  assert.equal(p.site.fail_count, 1);
  // 30s later: retries and fails -> doubles backoff to 60s
  await p.runTick(t0 + 30);
  assert.equal(p.site.fail_count, 2);
  assert.equal(p.site.next_refresh_ts, t0 + 30 + 2 * SITE_RETRY_BASE_SEC);
  // now schedule comes back at t0 + 90 -> recovers immediately, sets loaded_ts and builds live.json
  failSchedule = false;
  await p.runTick(t0 + 90);
  assert.equal(p.site.loaded_ts, t0 + 90);
  assert.equal(p.site.fail_count, 0);
  assert.equal(p.site.next_refresh_ts, t0 + 90 + SITE_REFRESH_SEC);
  assert.ok(p.docs.live, "live.json recovers without waiting 3600s");
});

test("re-entrancy mutex prevents concurrent runTick and flush from interleaving", async () => {
  const env = await freshEnv();
  let releaseFetch;
  const gate = new Promise(r => { releaseFetch = r; });
  const baseFetch = env.FETCH_IMPL;
  let calls = 0;
  env.FETCH_IMPL = async (url, init) => {
    if (url === feedUrl(FEED)) { calls += 1; if (calls === 1) await gate; }
    return baseFetch(url, init);
  };
  const p = new Poller(new FakeState(), env);
  const t1 = p.runTick(doc.polls[0].ts);
  const t2 = p.runTick(doc.polls[1].ts); // coalesces onto in-flight tick
  let flushStarted = false;
  const origFlush = p._flush.bind(p);
  p._flush = async (now) => { flushStarted = true; return origFlush(now); };
  const f1 = p.flush(doc.polls[0].ts + 60);
  await new Promise(r => setTimeout(r, 10));
  assert.equal(flushStarted, false, "flush must wait while runTick is in flight");
  releaseFetch();
  const [r1, r2] = await Promise.all([t1, t2]);
  await f1;
  assert.equal(r1.n, 1);
  assert.equal(r2.n, 1, "overlapping runTick coalesced cleanly");
  assert.equal(flushStarted, true, "flush ran once tick completed");
  assert.equal(p._tickInFlight, null);
  assert.equal(p._flushInFlight, null);
});

test("oversized outbox payload chunks below CHUNK_BYTES and poison outbox entries are isolated", async () => {
  const env = await freshEnv();
  const state = new FakeState();
  const p = new Poller(state, env);
  await p.restored;
  // 1) Oversized outbox payload (> CHUNK_BYTES even after gzip) chunks safely
  const bigBatch = new RowBatch();
  const rows = [];
  for (let i = 0; i < 1800; i++) {
    rows.push({
      trip_key: `20261008|${i.toString(36)}_${((i * 2654435761) >>> 0).toString(16)}..N`,
      trip_id: `${i}_${Math.sin(i * 12345.6789).toString(36)}`,
      route_id: "A", start_date: "20261008", direction: "N", stop_id: `A${String(i % 90).padStart(2, "0")}N`,
      arrival_ts: doc.polls[0].ts + i, departure_ts: doc.polls[0].ts + i + 20, source: "rt_dropoff",
      first_seen_ts: doc.polls[0].ts - 300, last_seen_ts: doc.polls[0].ts, first_pred_ts: doc.polls[0].ts + i,
      n_predictions: 5, pred_drift_sec: i * 0.12345, confidence: 1,
      train_id: `TR_${i}_${((i * 1103515245 + 12345) >>> 0).toString(36)}_${((i * 2246822519) >>> 0).toString(36)}`,
      sched_track: `T${i % 7}`, actual_track: `T${(i + 1) % 7}`,
    });
  }
  bigBatch.add("arrivals", rows, "ace");
  await p.pushOutbox(bigBatch, doc.polls[0].ts);
  for (const [k, v] of state.storage.map) {
    if (v instanceof Uint8Array) assert.ok(v.length <= CHUNK_BYTES, `${k} exceeds CHUNK_BYTES (${v.length})`);
  }
  const loaded = await p.loadOutbox();
  assert.equal(loaded.length, 1);
  assert.equal(loaded[0].batch.n, rows.length);
  await p.deleteOutboxKeys([loaded[0].key]);
  assert.equal([...state.storage.map.keys()].filter(k => k.startsWith("outbox")).length, 0, "deleting outbox entry cleans chunks too");

  // 2) Poison outbox batch does not block healthy ticks or healthy outbox batches
  const poison = new RowBatch();
  poison.add("arrivals", [{ trip_key: null, stop_id: null, arrival_ts: doc.polls[0].ts }], "ace"); // NOT NULL PK violation
  await p.pushOutbox(poison, doc.polls[0].ts - 10);
  const healthy = new RowBatch();
  healthy.add("snapshots", [{ feed: "ace", fetched_at: doc.polls[0].ts - 5, feed_ts: doc.polls[0].ts - 5, n_trip_updates: 1, n_vehicles: 1, n_arrivals_emitted: 0 }]);
  await p.pushOutbox(healthy, doc.polls[0].ts - 5);
  // First tick: combined fails -> current tick succeeds, healthy outbox drains, poison attempts=1
  await p.runTick(doc.polls[0].ts);
  assert.equal((await env.DB.prepare("SELECT COUNT(*) n FROM polls").first()).n, 1, "healthy current tick persisted despite poison outbox");
  const snaps = await tableRows(env.DB, "snapshots");
  assert.ok(snaps.some(s => s.fetched_at === doc.polls[0].ts - 5), "healthy sibling outbox entry drained");
  assert.equal(p.tick.d1.outbox, 1, "only poison entry remains after attempt 1");
  // Next tick: poison fails attempt 2 (>= OUTBOX_MAX_ATTEMPTS) and is evicted
  await p.runTick(doc.polls[1].ts);
  assert.equal(OUTBOX_MAX_ATTEMPTS, 2);
  assert.equal(p.tick.d1.outbox, 0, "poison entry evicted after max attempts");
  assert.equal((await env.DB.prepare("SELECT COUNT(*) n FROM polls").first()).n, 2);
  assert.ok(p.tick.errors.some(e => e.msg.includes("outbox-poison")));
});
