// The engine Worker: the routes clients and the batch read, the Durable Object binding, and the cron that runs
// the compactor. Everything public answers with CORS *; live.json is cached at the edge for 5 s so client polling
// does not multiply calls into the Durable Object.
//
//   GET  /feeds/<key>                 the feed bytes the engine ingested last (MTA proxy when the object has none)
//   GET  /feeds/alerts.json           the alerts document as fetched
//   GET  /data/live.json              boards for every featured line, rebuilt every poll
//   GET  /data/alerts.json            current alerts with the delay-model assessment
//   GET  /api/station/<stop_id>       arrivals, dwells, holds and headways at any platform (D1)
//   GET  /api/line/<route>_<N|S>      a line's recent trips stop by stop (D1)
//   GET  /data/reports/<stop_id>.json the nightly all-stations report (R2)
//   GET  /data/day/<table>/<day>.csv.gz, /data/alerts/<day>.json.gz, /data/runs.json, /data/manifest.json,
//        /data/stations.json, /data/config/<file>, /data/context/<file>     R2 passthrough
//   GET  /v1/health                   poller, D1 and compaction status
//   POST /admin/{compact,tick,flush,reload-config,start,stop,state}  with X-Admin-Key

import { Poller } from "./poller.js";
import { compact } from "./compactor.js";
import { stationApi, lineApi, isStopId } from "./api.js";
import { withCors, json, preflight, headOf, r2Response, isAdmin, notModified } from "./http.js";
import { FEEDS, feedUrl, alertsUrl } from "./config.js";
import { localDate } from "./nydate.js";

export { Poller };

const DAY_FILE_RE = /^\/data\/day\/(arrivals_all|arrivals|dwells_all|dwells|holds|eta_samples|segment_runs|snapshots|forecast_eval)\/(\d{4}-\d{2}-\d{2})\.csv\.gz$/;
const ALERTS_FILE_RE = /^\/data\/alerts\/(\d{4}-\d{2}-\d{2})\.json\.gz$/;
const REPORT_RE = /^\/data\/(reports|models)\/([A-Z0-9]{1,8}[NS])\.json$/;
const PASSTHROUGH_RE = /^\/data\/((?:config|context|gtfs|site)\/[A-Za-z0-9_.-]{1,80}|runs\.json|manifest\.json|stations\.json)$/;
const STATION_RE = /^\/api\/station\/([A-Z0-9]{1,8}[NS])$/;
const LINE_RE = /^\/api\/line\/([A-Z0-9]{1,3})_([NS])$/;

export const poller = env => env.POLLER.get(env.POLLER.idFromName("main"));

export function canonicalCacheUrl(request, normalizedPath, query = "") {
  const url = new URL(request.url);
  return `${url.origin}${normalizedPath}${query ? `?${query}` : ""}`;
}

async function cached(cacheUrl, ctx, ttlSec, produce) {
  const cache = globalThis.caches && globalThis.caches.default;
  const key = new Request(cacheUrl, { method: "GET" });
  if (cache) { const hit = await cache.match(key); if (hit) return hit; }
  const resp = await produce();
  if (cache && resp.status === 200 && ctx) {
    const copy = new Response(resp.clone().body, resp);
    copy.headers.set("cache-control", `public, max-age=${ttlSec}`);
    ctx.waitUntil(cache.put(key, copy));
  }
  return resp;
}

/** The document the object holds, with the edge cache and conditional GET. */
async function docFromPoller(request, env, ctx, normalizedPath, path, ttlSec) {
  const cacheUrl = canonicalCacheUrl(request, normalizedPath);
  const resp = await cached(cacheUrl, ctx, ttlSec, async () => {
    const r = await poller(env).fetch(new Request(`https://poller${path}`));
    if (r.status !== 200) { const body = await r.text(); return new Response(body, { status: r.status === 503 ? 503 : 502, headers: { "content-type": "application/json; charset=utf-8", "retry-after": "30", "cache-control": "no-store" } }); }
    const h = new Headers(r.headers); h.set("cache-control", `public, max-age=${ttlSec}`);
    return new Response(r.body, { status: 200, headers: h });
  });
  if (notModified(request, resp.headers.get("etag"))) return new Response(null, { status: 304, headers: { etag: resp.headers.get("etag"), "cache-control": resp.headers.get("cache-control") } });
  return resp;
}

export async function handle(request, env, ctx) {
  const url = new URL(request.url);
  const p = url.pathname.replace(/\/+$/, "") || "/";
  const method = request.method;
  if (method === "OPTIONS") return preflight();
  if (method !== "GET" && method !== "HEAD" && method !== "POST") return withCors(json(405, { error: "method not allowed" }));
  let m;
  if (p === "/" || p === "/v1" || p === "/data") return withCors(json(200, { service: "whichway-engine", routes: ["/data/live.json", "/data/alerts.json", "/feeds/<key>", "/api/station/<stop_id>", "/api/line/<route>_<N|S>", "/data/reports/<stop_id>.json", "/data/day/<table>/<day>.csv.gz", "/data/manifest.json", "/v1/health"] }));
  if (p === "/v1/health" || p === "/health") {
    const r = await poller(env).fetch(new Request("https://poller/health"));
    const h = await r.json();
    let compaction = null;
    try {
      const last = await env.DB.prepare("SELECT ts, tbl, day, rows, bytes, ms, final FROM compactions ORDER BY ts DESC LIMIT 1").first();
      const dirty = await env.DB.prepare("SELECT COUNT(*) AS n, MIN(since_ts) AS oldest FROM dirty_days").first();
      compaction = { last, dirty: dirty ? { n: dirty.n, oldest_since_ts: dirty.oldest } : null };
    } catch (e) { compaction = { error: String(e && e.message || e) }; }
    const body = { ...h, compaction, today: localDate(Date.now() / 1000) };
    return withCors(json(h.ok ? 200 : 503, body, { "cache-control": "no-store" }));
  }
  if (p === "/data/live.json") return withCors(await docFromPoller(request, env, ctx, p, "/live.json", 5));
  if (p === "/data/alerts.json") return withCors(await docFromPoller(request, env, ctx, p, "/alerts.json", 30));
  if (p === "/feeds/alerts.json") {
    const r = await poller(env).fetch(new Request("https://poller/feeds/alerts.json"));
    if (r.status === 200) return withCors(new Response(r.body, { status: 200, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "public, max-age=30" } }));
    const up = await fetch(alertsUrl(), { cf: { cacheTtl: 30 } });
    return withCors(new Response(up.body, { status: up.status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "public, max-age=30", "x-engine-source": "mta" } }));
  }
  if (p.startsWith("/feeds/")) {
    const key = p.slice("/feeds/".length);
    if (!FEEDS[key]) return withCors(json(404, { error: "unknown feed", feeds: Object.keys(FEEDS) }));
    const r = await poller(env).fetch(new Request(`https://poller/feeds/${key}`));
    if (r.status === 200) { const h = new Headers(r.headers); h.set("cache-control", "public, max-age=5"); h.set("x-engine-source", "poller"); const resp = new Response(r.body, { status: 200, headers: h }); return withCors(method === "HEAD" ? headOf(resp) : resp); }
    const up = await fetch(feedUrl(key), { cf: { cacheTtl: 5 } });
    const resp = new Response(up.body, { status: up.status, headers: { "content-type": "application/x-protobuf", "cache-control": "public, max-age=5", "x-engine-source": "mta" } });
    return withCors(method === "HEAD" ? headOf(resp) : resp);
  }
  if ((m = STATION_RE.exec(p))) {
    const hours = Math.min(48, Math.max(0.25, Number(url.searchParams.get("hours")) || 2));
    const cacheUrl = canonicalCacheUrl(request, p, `hours=${hours}`);
    const resp = await cached(cacheUrl, ctx, 30, async () => json(200, await stationApi(env.DB, m[1], { hours }), { "cache-control": "public, max-age=30" }));
    return withCors(resp);
  }
  if ((m = LINE_RE.exec(p))) {
    const minutes = Math.min(24 * 60, Math.max(5, Number(url.searchParams.get("minutes")) || 60));
    const cacheUrl = canonicalCacheUrl(request, p, `minutes=${minutes}`);
    const resp = await cached(cacheUrl, ctx, 30, async () => json(200, await lineApi(env.DB, m[1], m[2], { minutes }), { "cache-control": "public, max-age=30" }));
    return withCors(resp);
  }
  if ((m = REPORT_RE.exec(p))) return withCors(await r2Response(env.LAKE, `${m[1]}/${m[2]}.json`, request, { cacheControl: "public, max-age=300" }));
  if ((m = DAY_FILE_RE.exec(p))) {
    const today = localDate(Date.now() / 1000);
    return withCors(await r2Response(env.LAKE, `${m[1]}/${m[2]}.csv.gz`, request, { cacheControl: m[2] < today ? "public, max-age=3600" : "no-store" }));
  }
  if ((m = ALERTS_FILE_RE.exec(p))) {
    const today = localDate(Date.now() / 1000);
    return withCors(await r2Response(env.LAKE, `alerts/${m[1]}.json.gz`, request, { cacheControl: m[1] < today ? "public, max-age=3600" : "no-store" }));
  }
  if ((m = PASSTHROUGH_RE.exec(p))) return withCors(await r2Response(env.LAKE, m[1], request, { cacheControl: m[1] === "manifest.json" || m[1] === "runs.json" ? "no-store" : "public, max-age=300" }));
  if (p.startsWith("/admin/")) {
    if (!isAdmin(request, env)) return withCors(json(401, { error: "admin key" }));
    if (method !== "POST" && p !== "/admin/state") return withCors(json(405, { error: "POST" }));
    const action = p.slice("/admin/".length);
    if (action === "compact") {
      const only = url.searchParams.get("kind") && url.searchParams.get("day") ? [url.searchParams.get("kind"), url.searchParams.get("day")] : null;
      const nowParam = url.searchParams.get("now");
      const now = nowParam != null && Number.isFinite(Number(nowParam)) ? Number(nowParam) : Date.now() / 1000;
      const s = await compact(env, { only, now, maxPairs: Number(url.searchParams.get("max") || 16), retentionDays: Number(env.RETENTION_DAYS || 45) });
      return withCors(json(200, s));
    }
    const r = await poller(env).fetch(new Request(`https://poller/admin/${action}`, { method: "POST" }));
    return withCors(new Response(r.body, { status: r.status, headers: { "content-type": "application/json; charset=utf-8" } }));
  }
  return withCors(json(404, { error: "not found", path: p }));
}

export default {
  async fetch(request, env, ctx) {
    try { return await handle(request, env, ctx); }
    catch (e) { return withCors(json(500, { error: String(e && e.message || e) })); }
  },
  async scheduled(controller, env, ctx) {
    ctx.waitUntil((async () => {
      try { await poller(env).fetch(new Request("https://poller/admin/start", { method: "POST" })); } catch (e) { console.log("start failed", e); }
      try {
        const s = await compact(env, { retentionDays: Number(env.RETENTION_DAYS || 45) });
        console.log(JSON.stringify({ cron: controller.cron, pairs: s.pairs.length, dropped: s.dropped, errors: s.errors, duration_sec: s.duration_sec }));
      } catch (e) { console.log("compaction failed", e); }
    })());
  },
};
