// The Worker's routes with the fakes: CORS and HEAD everywhere, the documents from the object, the feeds, the
// D1-backed station and line reads, the R2 passthrough with ETags, the admin gate, the cron.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import worker, { handle } from "../src/index.js";
import { Poller } from "../src/poller.js";
import { ensureGlobal, RowBatch, batchStatements } from "../src/d1.js";
import { gzipText } from "../src/csv.js";
import { FakeD1, FakeR2, FakeState, fakeNamespace, fakeFetch, fakeExecutionContext } from "./fakes.mjs";
import { feedUrl, alertsUrl, FEED_KEYS } from "../src/config.js";
import { localDate } from "../src/nydate.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const doc = JSON.parse(readFileSync(join(HERE, "fixtures", "parity", "handmade", "polls.json"), "utf8"));
const FEED = doc.polls[0].feed;
const LIVE = join(HERE, "fixtures", "live");
const site = f => JSON.parse(readFileSync(join(LIVE, f), "utf8"));
const SITE_BASE = "https://site.test/data";

async function setup() {
  const db = new FakeD1(); await ensureGlobal(db);
  const lake = new FakeR2();
  let k = 0;
  const routes = {
    [alertsUrl()]: { body: site("alerts.json") },
    [`${SITE_BASE}/client_schedule.json`]: { body: site("schedule.json") }, [`${SITE_BASE}/client_lines.json`]: { body: site("lines.json") },
    [`${SITE_BASE}/client_model.json`]: { body: site("client_model.json") }, [`${SITE_BASE}/delay_model.json`]: { body: site("delay_model.json") },
    default: { status: 503, body: "no" },
  };
  routes[feedUrl(FEED)] = () => { const p = doc.polls[Math.min(k++, doc.polls.length - 1)]; return { body: new Uint8Array(Buffer.from(p.pb, "base64")) }; };
  const env = { DB: db, LAKE: lake, SITE_BASE, FETCH_IMPL: fakeFetch(routes), ADMIN_KEY: "s3cret", RETENTION_DAYS: "45" };
  const poller = new Poller(new FakeState(), env);
  env.POLLER = fakeNamespace(poller);
  return { env, poller, db, lake };
}

const get = (env, path, init = {}) => handle(new Request(`https://engine.test${path}`, init), env, fakeExecutionContext());

test("CORS, index, health before and after a tick, the documents", async () => {
  const { env, poller } = await setup();
  const o = await get(env, "/data/live.json", { method: "OPTIONS" });
  assert.equal(o.status, 204); assert.equal(o.headers.get("access-control-allow-origin"), "*");
  const idx = await get(env, "/");
  assert.equal(idx.status, 200); assert.equal(idx.headers.get("access-control-allow-origin"), "*"); assert.equal(idx.headers.get("x-engine"), "whichway");
  let h = await get(env, "/v1/health");
  assert.equal(h.status, 503);
  let body = await h.json();
  assert.equal(body.ok, false); assert.equal(body.compaction.last, null); assert.equal(body.compaction.dirty.n, 0);
  assert.equal((await get(env, "/data/live.json")).status, 503);
  assert.equal((await get(env, "/data/alerts.json")).status, 503);
  for (const p of doc.polls.slice(0, 4)) await poller.runTick(p.ts);
  // health is "ok" only when the last tick is recent: the fixture is in the past, so wall-clock says stale
  h = await get(env, "/v1/health"); body = await h.json();
  assert.equal(body.tick.n, 4); assert.equal(body.feeds[FEED].ok, true); assert.ok(body.compaction.dirty.n > 0); assert.equal(typeof body.today, "string");
  const live = await get(env, "/data/live.json");
  assert.equal(live.status, 200); assert.equal(live.headers.get("cache-control"), "public, max-age=5"); assert.equal(live.headers.get("access-control-allow-origin"), "*");
  const etag = live.headers.get("etag"); assert.ok(etag);
  const l = await live.json(); assert.equal(l.source, "engine");
  assert.equal((await get(env, "/data/live.json", { headers: { "if-none-match": etag } })).status, 304);
  const al = await get(env, "/data/alerts.json");
  assert.equal(al.status, 200); assert.equal(al.headers.get("cache-control"), "public, max-age=30");
  assert.ok(Array.isArray((await al.json()).alerts));
});

test("feeds: the object's bytes with the feed timestamp, HEAD without a body, unknown keys", async () => {
  const { env, poller } = await setup();
  await poller.runTick(doc.polls[0].ts);
  const r = await get(env, `/feeds/${FEED}`);
  assert.equal(r.status, 200); assert.equal(r.headers.get("content-type"), "application/x-protobuf"); assert.equal(r.headers.get("x-engine-source"), "poller");
  assert.ok(Number(r.headers.get("x-feed-ts")) > 0); assert.equal(r.headers.get("cache-control"), "public, max-age=5");
  assert.equal((await r.arrayBuffer()).byteLength, poller.raw.get(FEED).bytes.length);
  const hd = await get(env, `/feeds/${FEED}`, { method: "HEAD" });
  assert.equal(hd.status, 200); assert.equal(await hd.text(), "");
  assert.equal((await get(env, "/feeds/nope")).status, 404);
  const aj = await get(env, "/feeds/alerts.json");
  assert.equal(aj.status, 200); assert.ok((await aj.json()).entity);
  assert.equal((await get(env, "/nothing/here")).status, 404);
  assert.equal((await get(env, "/data/live.json", { method: "PUT" })).status, 405);
});

test("station and line reads come from D1 for any stop; bad ids are refused", async () => {
  const { env, poller, db } = await setup();
  for (const p of doc.polls) await poller.runTick(p.ts);
  const some = (await db.prepare(`SELECT stop_id, route_id, direction, arrival_ts FROM arrivals_${localDate(doc.polls[0].ts).replace(/-/g, "_")} LIMIT 1`).first());
  assert.ok(some);
  const r = await get(env, `/api/station/${some.stop_id}?hours=48`);
  assert.equal(r.status, 200); assert.equal(r.headers.get("cache-control"), "public, max-age=30");
  const s = await r.json();
  // the fixture is in the past: the window ends at wall-clock now, so a 48 h window may or may not reach it
  assert.equal(s.stop_id, some.stop_id); assert.equal(s.source, "engine"); assert.ok(Array.isArray(s.arrivals) && Array.isArray(s.holds_24h));
  assert.equal(typeof s.headways, "object");
  const ln = await get(env, `/api/line/${some.route_id}_${some.direction}?minutes=1440`);
  assert.equal(ln.status, 200); const lb = await ln.json(); assert.equal(lb.route, some.route_id); assert.ok(Array.isArray(lb.trips));
  assert.equal((await get(env, "/api/station/lower1n")).status, 404);
  assert.equal((await get(env, "/api/line/A_X")).status, 404);
});

test("R2 passthrough: reports, day files, manifest; ETag and 304; HEAD; cache-control by day", async () => {
  const { env, lake } = await setup();
  assert.equal((await get(env, "/data/reports/A31N.json")).status, 404);
  await lake.put("reports/A31N.json", JSON.stringify({ id: "A31N", status: "ok" }), { httpMetadata: { contentType: "application/json" } });
  const r = await get(env, "/data/reports/A31N.json");
  assert.equal(r.status, 200); assert.equal(r.headers.get("cache-control"), "public, max-age=300"); assert.equal(r.headers.get("content-type"), "application/json");
  assert.equal((await r.json()).id, "A31N");
  const etag = r.headers.get("etag"); assert.match(etag, /^".+"$/);
  assert.equal((await get(env, "/data/reports/A31N.json", { headers: { "if-none-match": etag } })).status, 304);
  const hd = await get(env, "/data/reports/A31N.json", { method: "HEAD" });
  assert.equal(hd.status, 200); assert.equal(await hd.text(), ""); assert.equal(hd.headers.get("etag"), etag);
  const gz = await gzipText("a,b\n1,2\n");
  await lake.put("arrivals_all/2026-10-08.csv.gz", gz, { httpMetadata: { contentType: "application/gzip" }, customMetadata: { rows: "1", final: "1" } });
  const d = await get(env, "/data/day/arrivals_all/2026-10-08.csv.gz");
  assert.equal(d.status, 200); assert.equal(d.headers.get("content-type"), "application/gzip"); assert.equal(d.headers.get("cache-control"), "public, max-age=3600");
  assert.equal(d.headers.get("x-meta-rows"), "1"); assert.equal(new Uint8Array(await d.arrayBuffer())[0], 0x1f);
  const today = localDate(Date.now() / 1000);
  await lake.put(`arrivals_all/${today}.csv.gz`, gz);
  assert.equal((await get(env, `/data/day/arrivals_all/${today}.csv.gz`)).headers.get("cache-control"), "no-store");
  assert.equal((await get(env, "/data/day/secrets/2026-10-08.csv.gz")).status, 404);
  assert.equal((await get(env, "/data/manifest.json")).status, 404);
  await lake.put("manifest.json", "{}"); await lake.put("config/stops_of_interest.json", "{}"); await lake.put("stations.json", "[]");
  assert.equal((await get(env, "/data/manifest.json")).headers.get("cache-control"), "no-store");
  assert.equal((await get(env, "/data/config/stops_of_interest.json")).status, 200);
  assert.equal((await get(env, "/data/stations.json")).status, 200);
});

test("admin: the key gates everything; compact runs the compactor; the object's actions pass through", async () => {
  const { env, poller, lake, db } = await setup();
  for (const p of doc.polls.slice(0, 5)) await poller.runTick(p.ts);
  assert.equal((await get(env, "/admin/compact", { method: "POST" })).status, 401);
  assert.equal((await get(env, "/admin/compact", { method: "POST", headers: { "x-admin-key": "wrong" } })).status, 401);
  assert.equal((await get(env, "/admin/compact", { headers: { "x-admin-key": "s3cret" } })).status, 405);
  const compactNow = Math.round(doc.polls[4].ts + 60);
  const c = await get(env, `/admin/compact?now=${compactNow}`, { method: "POST", headers: { authorization: "Bearer s3cret" } });
  assert.equal(c.status, 200);
  const s = await c.json();
  assert.ok(s.pairs.length >= 4, JSON.stringify(s));
  assert.ok(lake.objects.has(`arrivals_all/${localDate(doc.polls[0].ts)}.csv.gz`)); assert.ok(lake.objects.has("manifest.json"));
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM dirty_days").first()).n, 0);
  const st = await get(env, "/admin/state", { headers: { "x-admin-key": "s3cret" } });
  assert.equal(st.status, 200); const body = await st.json(); assert.ok(body.tables.length >= 3); assert.ok(!body.tables.some(t => t.startsWith("eta_samples_")), "no eta_samples without stops_of_interest"); assert.deepEqual(body.outbox, []);
  const start = await get(env, "/admin/start", { method: "POST", headers: { "x-admin-key": "s3cret" } });
  assert.equal((await start.json()).started, true);
  assert.equal((await get(env, "/admin/bogus", { method: "POST", headers: { "x-admin-key": "s3cret" } })).status, 404);
  delete env.ADMIN_KEY;
  assert.equal((await get(env, "/admin/compact", { method: "POST", headers: { "x-admin-key": "s3cret" } })).status, 401, "no secret: nobody is admin");
});

test("the cron starts the alarm and compacts; the default export catches handler errors", async () => {
  const { env, poller, lake } = await setup();
  for (const p of doc.polls.slice(0, 3)) await poller.runTick(p.ts);
  const ctx = fakeExecutionContext();
  const logs = []; const orig = console.log; console.log = (...a) => logs.push(a.join(" "));
  try { await worker.scheduled({ cron: "7 * * * *", scheduledTime: Date.now() }, env, ctx); await ctx.settle(); } finally { console.log = orig; }
  assert.ok(lake.objects.has("manifest.json")); assert.ok(poller.state.storage.alarm != null);
  assert.ok(logs.some(l => l.includes('"cron":"7 * * * *"')));
  const bad = await worker.fetch(new Request("https://engine.test/v1/health"), { ...env, DB: null, POLLER: { get() { throw new Error("boom"); }, idFromName() {} } }, ctx);
  assert.equal(bad.status, 500); assert.equal(bad.headers.get("access-control-allow-origin"), "*");
});

test("public GET /v1/health does not restart an admin-stopped poller", async () => {
  const { env, poller } = await setup();
  await get(env, "/admin/start", { method: "POST", headers: { "x-admin-key": "s3cret" } });
  assert.ok(poller.state.storage.alarm != null);
  const stop = await get(env, "/admin/stop", { method: "POST", headers: { "x-admin-key": "s3cret" } });
  assert.equal(stop.status, 200);
  assert.equal(poller.state.storage.alarm, null);
  const h = await get(env, "/v1/health");
  assert.equal(h.status, 503);
  assert.equal(poller.state.storage.alarm, null, "public health check must never re-arm a stopped alarm");
});

test("edge cache keys are normalized on /data/live.json, /data/alerts.json, /api/line/* and /api/station/*", async () => {
  const { env, poller, db } = await setup();
  for (const p of doc.polls.slice(0, 4)) await poller.runTick(p.ts);
  const store = new Map();
  const seenKeys = [];
  const prevCaches = globalThis.caches;
  globalThis.caches = {
    default: {
      async match(req) { seenKeys.push(req.url); const v = store.get(req.url); return v ? v.clone() : undefined; },
      async put(req, resp) { store.set(req.url, resp.clone()); },
    },
  };
  try {
    const ctx1 = fakeExecutionContext();
    assert.equal((await handle(new Request("https://engine.test/data/live.json?cb=1&junk=a"), env, ctx1)).status, 200);
    await ctx1.settle();
    const ctx2 = fakeExecutionContext();
    assert.equal((await handle(new Request("https://engine.test/data/live.json?cb=2&other=b"), env, ctx2)).status, 200);
    await ctx2.settle();
    assert.deepEqual([...store.keys()], ["https://engine.test/data/live.json"]);

    const ctx3 = fakeExecutionContext();
    assert.equal((await handle(new Request("https://engine.test/data/alerts.json?evil=1"), env, ctx3)).status, 200);
    await ctx3.settle();
    assert.ok(store.has("https://engine.test/data/alerts.json"));

    const queriesBefore = db.log.length;
    const ctx4 = fakeExecutionContext();
    assert.equal((await handle(new Request("https://engine.test/api/line/A_N?minutes=60&bust=1"), env, ctx4)).status, 200);
    await ctx4.settle();
    const queriesAfterFirst = db.log.length;
    assert.ok(queriesAfterFirst > queriesBefore);
    const ctx5 = fakeExecutionContext();
    assert.equal((await handle(new Request("https://engine.test/api/line/A_N?bust=2&foo=bar"), env, ctx5)).status, 200);
    await ctx5.settle();
    assert.equal(db.log.length, queriesAfterFirst, "cache hit with stripped junk params avoids a second D1 scan");
    assert.ok(store.has("https://engine.test/api/line/A_N?minutes=60"));

    const ctx6 = fakeExecutionContext();
    assert.equal((await handle(new Request("https://engine.test/api/station/A31N?hours=2&bust=xyz"), env, ctx6)).status, 200);
    await ctx6.settle();
    const queriesAfterStation = db.log.length;
    const ctx7 = fakeExecutionContext();
    assert.equal((await handle(new Request("https://engine.test/api/station/A31N?other=999"), env, ctx7)).status, 200);
    await ctx7.settle();
    assert.equal(db.log.length, queriesAfterStation, "station API cache key strips unknown query params");
    assert.ok(store.has("https://engine.test/api/station/A31N?hours=2"));
  } finally {
    if (prevCaches === undefined) delete globalThis.caches;
    else globalThis.caches = prevCaches;
  }
});
