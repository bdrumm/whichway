// The Poller: one Durable Object whose alarm fires every 30 s. Each tick fetches the eight feeds at once (and the
// alerts JSON every fourth tick), runs the trackers exactly as mta_delay_insights.collect.Collector.poll_once does
// with one ``now`` for all feeds, writes the emitted rows to D1 in one transaction, keeps the tracker state in
// Durable Object storage so an eviction or a deploy loses nothing, and rebuilds live.json and alerts.json in memory
// for the Worker to serve. Nothing here throws out of alarm(): the next alarm is set first and every failure is
// recorded in the health document instead.

import { FEED_KEYS, feedUrl, alertsUrl, POLL_SEC, ALERTS_EVERY_N_POLLS, FETCH_TIMEOUT_MS, HOLD_SEC } from "./config.js";
import { parseFeed, tripUpdatesFrame, vehiclePositionsFrame, nTrips } from "./gtfs_rt.js";
import { ArrivalTracker } from "./trackers/arrivals.js";
import { DwellTracker, SegmentTracker } from "./trackers/dwells.js";
import { alertsFrame, AlertBook } from "./alerts.js";
import { localDate, dayBounds, isoLocal } from "./nydate.js";
import { gzipText, gunzipText } from "./csv.js";
import { RowBatch, batchStatements, pollStatement, alertStatements, dirtyStatement, listDayTables, dayTableName } from "./d1.js";
import { buildLive } from "./live.js";
import { pruneTrainHistory } from "../vendor/rt-client.js";
import { assessAlerts } from "./assess.js";

export const DEFAULT_SITE_BASE = "https://bdrumm.github.io/whichway/data";
export const SITE_REFRESH_SEC = 3600;
export const SITE_RETRY_BASE_SEC = 30;
export const SITE_RETRY_MAX_SEC = 900;
export const OUTBOX_MAX = 20;
export const OUTBOX_RETRY_PER_TICK = 3;
export const OUTBOX_MAX_ATTEMPTS = 2;
export const ALERT_TOUCH_SEC = 900;        // an unchanged alert is re-written to D1 this often (its last_seen_ts)
export const ALERT_KEEP_SEC = 7 * 86400;   // gone alerts leave the book after a week
export const STALE_TICKS = 4;              // a feed timestamp unchanged this many ticks is stale
export const STALE_SEC = 120;              // or older than this
export const CHUNK_BYTES = 100 * 1024;     // Durable Object storage values stay under 128 KiB
export const HOLDS_WINDOW_SEC = 3600;

const nowSec = () => Date.now() / 1000;

// ---- chunked storage: a byte string across several keys -----------------------------------------------------
export async function putChunked(storage, prefix, bytes, prevCount = 0) {
  const n = Math.max(1, Math.ceil(bytes.length / CHUNK_BYTES));
  const obj = { [`${prefix}:meta`]: { n, bytes: bytes.length } };
  for (let i = 0; i < n; i++) obj[`${prefix}:${i}`] = bytes.slice(i * CHUNK_BYTES, (i + 1) * CHUNK_BYTES);
  await storage.put(obj);
  if (prevCount > n) await storage.delete(Array.from({ length: prevCount - n }, (_, i) => `${prefix}:${n + i}`));
  return n;
}

export async function getChunked(storage, prefix) {
  const meta = await storage.get(`${prefix}:meta`);
  if (!meta) return null;
  const keys = Array.from({ length: meta.n }, (_, i) => `${prefix}:${i}`);
  const parts = await storage.get(keys);
  const out = new Uint8Array(meta.bytes);
  let o = 0;
  for (const k of keys) { const p = parts.get(k); if (!p) return null; const u = p instanceof Uint8Array ? p : new Uint8Array(p); out.set(u, o); o += u.length; }
  return { bytes: out, n: meta.n };
}

const putGzJson = async (storage, prefix, obj, prev) => putChunked(storage, prefix, await gzipText(JSON.stringify(obj)), prev);
async function getGzJson(storage, prefix) {
  const r = await getChunked(storage, prefix);
  if (!r) return null;
  try { return { value: JSON.parse(await gunzipText(r.bytes)), n: r.n }; } catch { return null; }
}

export class Poller {
  constructor(state, env) {
    this.state = state; this.env = env; this.storage = state.storage;
    this.fetchImpl = env.FETCH_IMPL || ((u, i) => fetch(u, i));
    this.siteBase = (env.SITE_BASE || DEFAULT_SITE_BASE).replace(/\/+$/, "");
    this.trackers = new Map();      // feed -> {at, dt, st, chunks}
    this.raw = new Map();           // feed -> {bytes, ts, feed_ts}
    this.docs = { live: null, alerts: null };   // {body, ts, etag}
    this.site = null;               // {schedule, lines, model, delayModel, liveModel, loaded_ts, errors}
    this.cfg = { stops: null, sample_stops: null, loaded_ts: null };
    this.known = new Set();         // day tables that exist
    this.book = null; this.bookChunks = 0;
    this.holds = [];                // recent holds for live.json
    this.holdsRestored = false;
    this.tick = { n: 0, ts: null, ms: null, feeds: {}, alerts: { last_ts: null, n_rows: null, error: null }, d1: { last_write_ts: null, last_error: null, outbox: 0, rows_written_today: 0, rows_written_day: null, writes_today: 0 }, errors: [] };
    this.lastAlertsDoc = null;
    this._tickInFlight = null;
    this._flushInFlight = null;
    this.restored = state.blockConcurrencyWhile(() => this.restore());
  }

  // ---- state ------------------------------------------------------------------------------------------------
  async restore() {
    const [cfg, tick] = await Promise.all([this.storage.get("cfg"), this.storage.get("tick")]);
    if (cfg) this.cfg = cfg;
    if (tick) this.tick = { ...this.tick, ...tick };
    for (const key of FEED_KEYS) {
      const s = await getGzJson(this.storage, `tr:${key}`);
      const opts = this.trackerOptions();
      if (s && s.value) {
        this.trackers.set(key, { at: ArrivalTracker.fromState(s.value.at, opts.at), dt: DwellTracker.fromState(s.value.dt, opts.dt), st: SegmentTracker.fromState(s.value.st), chunks: s.n });
      }
    }
    const b = await getGzJson(this.storage, "ab");
    this.book = b && b.value ? AlertBook.fromState(b.value) : new AlertBook();
    this.bookChunks = b ? b.n : 0;
  }

  trackerOptions() {
    return { at: { pollIntervalSec: POLL_SEC, sampleStops: this.cfg.sample_stops ? new Set(this.cfg.sample_stops) : new Set() }, dt: { holdSec: HOLD_SEC } };
  }

  trackersFor(key) {
    let t = this.trackers.get(key);
    if (!t) {
      const o = this.trackerOptions();
      t = { at: new ArrivalTracker(o.at), dt: new DwellTracker(o.dt), st: new SegmentTracker(), chunks: 0 };
      this.trackers.set(key, t);
    }
    return t;
  }

  async persistTrackers(keys) {
    const obj = {};
    await Promise.all(keys.map(async key => {
      const t = this.trackers.get(key);
      if (!t) return;
      t.chunks = await putGzJson(this.storage, `tr:${key}`, { at: t.at.toState(), dt: t.dt.toState(), st: t.st.toState() }, t.chunks);
    }));
    obj.tick = this.tick;
    await this.storage.put(obj);
  }

  // ---- configuration from the site and the lake --------------------------------------------------------------
  async fetchJson(url) {
    const r = await this.fetchImpl(url, { signal: AbortSignal.timeout(FETCH_TIMEOUT_MS), headers: { accept: "application/json" }, cf: { cacheTtl: 300 } });
    if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
    return r.json();
  }

  /** client_schedule/lines/model.json and delay_model.json from the site, stops_of_interest.json and an optional
   *  live_model.json from the lake. Partial failures keep the previous copy of each. */
  async loadSite(now) {
    const site = this.site || { schedule: null, lines: null, model: null, delayModel: null, liveModel: null, loaded_ts: null, next_refresh_ts: null, fail_count: 0, errors: {} };
    const fetches = { schedule: "client_schedule.json", lines: "client_lines.json", model: "client_model.json", delayModel: "delay_model.json" };
    await Promise.all(Object.entries(fetches).map(async ([k, f]) => {
      try { site[k] = await this.fetchJson(`${this.siteBase}/${f}`); delete site.errors[k]; } catch (e) { site.errors[k] = String(e && e.message || e); }
    }));
    if (this.env.LAKE) {
      try {
        const o = await this.env.LAKE.get("config/stops_of_interest.json");
        if (o) {
          const doc = await o.json();
          const stops = Array.isArray(doc.stops) ? doc.stops : null;
          const sample = Array.isArray(doc.sample_stops) ? doc.sample_stops : stops;
          this.cfg = { stops, sample_stops: sample, loaded_ts: now };
          await this.storage.put("cfg", this.cfg);
          const set = sample ? new Set(sample) : new Set();
          for (const t of this.trackers.values()) t.at.sampleStops = set;
          delete site.errors.stops;
        } else site.errors.stops = "config/stops_of_interest.json missing in the lake";
      } catch (e) { site.errors.stops = String(e && e.message || e); }
      try { const o = await this.env.LAKE.get("site/live_model.json"); site.liveModel = o ? await o.json() : null; delete site.errors.liveModel; } catch (e) { site.errors.liveModel = String(e && e.message || e); }
    }
    if (!site.errors.schedule && site.schedule) {
      site.loaded_ts = now;
      site.fail_count = 0;
      site.next_refresh_ts = now + SITE_REFRESH_SEC;
    } else {
      site.fail_count = (site.fail_count || 0) + 1;
      const backoff = Math.min(SITE_RETRY_MAX_SEC, SITE_RETRY_BASE_SEC * (2 ** (site.fail_count - 1)));
      site.next_refresh_ts = now + backoff;
    }
    this.site = site;
    return site;
  }

  // ---- the tick ---------------------------------------------------------------------------------------------
  async alarm() {
    await this.restored;
    const now = Date.now();
    await this.storage.setAlarm(now + POLL_SEC * 1000);
    try { await this.runTick(now / 1000); } catch (e) { this.noteError("tick", e); try { await this.storage.put("tick", this.tick); } catch {} }
  }

  noteError(where, e) {
    const msg = `${where}: ${String(e && e.stack || e).slice(0, 400)}`;
    this.tick.errors = [...(this.tick.errors || []).slice(-9), { ts: nowSec(), msg }];
  }

  async fetchFeed(key) {
    const r = await this.fetchImpl(feedUrl(key), { signal: AbortSignal.timeout(FETCH_TIMEOUT_MS), cf: { cacheTtl: 0 } });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return new Uint8Array(await r.arrayBuffer());
  }

  async fetchAlerts() {
    const r = await this.fetchImpl(alertsUrl(), { signal: AbortSignal.timeout(FETCH_TIMEOUT_MS), headers: { accept: "application/json" }, cf: { cacheTtl: 0 } });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  }

  /** After a restart: the last hour's holds from D1, so live.json does not start without them. */
  async restoreHolds(now) {
    this.holdsRestored = true;
    if (!this.env.DB) return;
    try {
      const rows = [];
      for (const day of new Set([localDate(now - HOLDS_WINDOW_SEC), localDate(now)])) {
        const name = dayTableName("dwells", day);
        try { const r = await this.env.DB.prepare(`SELECT trip_key, route_id, direction, stop_id, stopped_from_ts, stopped_to_ts, dwell_sec, polls FROM ${name} WHERE dwell_sec >= ?1 AND stopped_from_ts >= ?2`).bind(HOLD_SEC, now - HOLDS_WINDOW_SEC).all(); rows.push(...(r.results || [])); } catch {}
      }
      this.holds = rows;
    } catch (e) { this.noteError("holds", e); }
  }

  /** One poll at ``now`` (epoch seconds). Guarded against re-entrancy with alarm(), /admin/tick and /admin/flush. */
  async runTick(now = nowSec()) {
    if (this._tickInFlight) return this._tickInFlight;
    const prevFlush = this._flushInFlight;
    const p = (async () => {
      if (prevFlush) { try { await prevFlush; } catch {} }
      return this._runTick(now);
    })();
    this._tickInFlight = p;
    try { return await p; }
    finally { if (this._tickInFlight === p) this._tickInFlight = null; }
  }

  async _runTick(now = nowSec()) {
    await this.restored;
    const t0 = Date.now();
    const n = (this.tick.n || 0) + 1;
    if (!this.holdsRestored) await this.restoreHolds(now);
    const siteDue = !this.site || (this.site.next_refresh_ts != null ? now >= this.site.next_refresh_ts : now - (this.site.loaded_ts || 0) >= SITE_REFRESH_SEC);
    if (siteDue) {
      try { await this.loadSite(now); } catch (e) { this.noteError("site", e); }
      pruneTrainHistory(now);   // the boards' per-vehicle memory in vendor/rt-client.js would otherwise grow for the isolate's life
    }
    const doAlerts = n % ALERTS_EVERY_N_POLLS === 0 || !this.tick.alerts.last_ts;
    const results = await Promise.allSettled([...FEED_KEYS.map(k => this.fetchFeed(k)), doAlerts ? this.fetchAlerts() : Promise.resolve(null)]);
    const batch = new RowBatch();
    const changed = [];
    const feeds = {};
    FEED_KEYS.forEach((key, i) => {
      const prev = this.tick.feeds[key] || {};
      const r = results[i];
      if (r.status === "rejected") { feeds[key] = { ...prev, ok: false, status: "error", error: String(r.reason && r.reason.message || r.reason).slice(0, 200), fetched_at: now, fails: (prev.fails || 0) + 1 }; return; }
      try {
        feeds[key] = this.ingestFeed(key, r.value, now, batch, prev);
        changed.push(key);
      } catch (e) { feeds[key] = { ...prev, ok: false, status: "error", error: `ingest: ${String(e && e.message || e).slice(0, 200)}`, fetched_at: now, fails: (prev.fails || 0) + 1 }; }
    });
    this.tick.feeds = feeds;
    if (doAlerts) {
      const r = results[FEED_KEYS.length];
      if (r.status === "rejected") this.tick.alerts = { ...this.tick.alerts, error: String(r.reason && r.reason.message || r.reason).slice(0, 200), fetched_at: now };
      else { try { this.tick.alerts = { ...this.tick.alerts, ...this.ingestAlerts(r.value, now, batch), error: null, fetched_at: now, last_ts: now }; } catch (e) { this.tick.alerts = { ...this.tick.alerts, error: `ingest: ${String(e && e.message || e)}`, fetched_at: now }; } }
    }
    // D1, then the state, then the documents
    const feedsOk = Object.values(feeds).filter(f => f.ok).length;
    await this.writeBatch(batch, now, { feeds_ok: feedsOk, feeds_total: FEED_KEYS.length, ms: Date.now() - t0 });
    this.tick.n = n; this.tick.ts = now;
    try { await this.persistTrackers(changed); if (doAlerts) this.bookChunks = await putGzJson(this.storage, "ab", this.book.toState(), this.bookChunks); } catch (e) { this.noteError("persist", e); }
    try { this.buildDocs(now, doAlerts); } catch (e) { this.noteError("docs", e); }
    this.tick.ms = Date.now() - t0;
    try { await this.storage.put("tick", this.tick); } catch (e) { this.noteError("tick-state", e); }
    return this.tick;
  }

  ingestFeed(key, bytes, now, batch, prev) {
    const feed = parseFeed(bytes);
    const tu = tripUpdatesFrame(feed, key, now);
    const vp = vehiclePositionsFrame(feed, key, now);
    const { at, dt, st } = this.trackersFor(key);
    const arrivals = at.update(tu, now);
    const samples = at.takeSamples();
    const dwells = dt.update(vp, now);
    const runs = st.update(vp, now);
    batch.add("arrivals", arrivals, key);
    batch.add("eta_samples", samples, key);
    batch.add("dwells", dwells, key);
    batch.add("segment_runs", runs, key);
    batch.add("snapshots", [{ feed: key, fetched_at: now, feed_ts: feed.timestamp, n_trip_updates: nTrips(tu), n_vehicles: vp.length, n_arrivals_emitted: arrivals.length }]);
    for (const d of dwells) if (d.dwell_sec >= HOLD_SEC) this.holds.push(d);
    this.holds = this.holds.filter(h => now - h.stopped_from_ts <= HOLDS_WINDOW_SEC);
    this.raw.set(key, { bytes, ts: now, feed_ts: feed.timestamp });
    const unchanged = prev.feed_ts != null && prev.feed_ts === feed.timestamp ? (prev.unchanged_ticks || 0) + 1 : 0;
    const age = feed.timestamp == null ? null : now - feed.timestamp;
    const status = unchanged >= STALE_TICKS || (age != null && age > STALE_SEC) ? "stale" : "ok";
    return { ok: true, status, fetched_at: now, feed_ts: feed.timestamp, feed_age_sec: age == null ? null : Math.round(age), unchanged_ticks: unchanged,
             n_trip_updates: nTrips(tu), n_vehicles: vp.length, n_arrivals: arrivals.length, n_dwells: dwells.length, n_runs: runs.length, bad_entities: feed.bad_entities || 0, bytes: bytes.length, fails: 0, error: null };
  }

  /** The alerts document: the book decides which rows D1 needs (new, changed, gone, or untouched for 15 min). */
  ingestAlerts(doc, now, batch) {
    const rows = alertsFrame(doc);
    const r = this.book.ingest(rows, now);
    const toWrite = [];
    const consider = [...r.new, ...r.changed, ...r.gone];
    for (const k of r.touched) { const e = this.book.entries.get(k); if (!e.written_ts || now - e.written_ts >= ALERT_TOUCH_SEC) consider.push(k); }
    for (const k of new Set(consider)) {
      const e = this.book.entries.get(k);
      if (!e) continue;
      const row = this.book.storeRow(k);
      toWrite.push({ ...row, first_seen_ts: e.first_seen_ts, row_hash: e.hash });
      e.written_ts = now;
    }
    this.book.prune(now, ALERT_KEEP_SEC);
    this.lastAlertsDoc = doc;
    batch.alerts = toWrite;
    return { n_rows: rows.length, n_book: this.book.entries.size, n_written: toWrite.length, n_new: r.new.length, n_changed: r.changed.length, n_gone: r.gone.length };
  }

  async _execBatches(db, batches, now, day, poll) {
    const stmts = [];
    const createdAll = [];
    for (const b of batches) {
      const { stmts: s, created } = batchStatements(db, b, now, this.known);
      stmts.push(...s); createdAll.push(...created); created.forEach(c => this.known.add(c));
      if (b.alerts && b.alerts.length) { stmts.push(...alertStatements(db, b.alerts)); stmts.push(dirtyStatement(db, "alerts", day, now, b.alerts.length)); }
    }
    if (poll) {
      stmts.push(pollStatement(db, { ts: now, rows: batches.reduce((n, b) => n + b.n, 0), errors: Object.values(this.tick.feeds).filter(f => !f.ok).map(f => f.error), ...poll }));
    }
    if (!stmts.length) return 0;
    try {
      const res = await db.batch(stmts);
      let written = 0; for (const r of res) written += Number(r && r.meta && r.meta.rows_written) || 0;
      return written;
    } catch (e) {
      for (const c of createdAll) this.known.delete(c);
      throw e;
    }
  }

  /** The tick's rows in one D1 transaction; on failure, isolate poison outbox entries so healthy ticks keep flowing. */
  async writeBatch(batch, now, poll) {
    const db = this.env.DB;
    const day = localDate(now);
    if (this.tick.d1.rows_written_day !== day) { this.tick.d1.rows_written_day = day; this.tick.d1.rows_written_today = 0; this.tick.d1.writes_today = 0; }
    if (!db) { this.tick.d1.last_error = "no DB binding"; return; }
    const pending = await this.loadOutbox();
    const batches = [...pending.map(p => p.batch), batch];
    try {
      const written = await this._execBatches(db, batches, now, day, poll);
      this.tick.d1.last_write_ts = now; this.tick.d1.last_error = null;
      this.tick.d1.rows_written_today += written; this.tick.d1.writes_today += 1;
      if (pending.length) { await this.deleteOutboxKeys(pending.map(p => p.key)); }
      this.tick.d1.outbox = Math.max(0, (await this.storage.list({ prefix: "outbox:" })).size);
      return;
    } catch (e) {
      if (!pending.length) {
        this.tick.d1.last_error = `${isoLocal(now)} ${String(e && e.message || e).slice(0, 300)}`;
        await this.pushOutbox(batch, now);
        return;
      }
    }
    // Combined write failed with pending outbox entries: isolate whether D1 is down or a single outbox entry is poison.
    try {
      const written = await this._execBatches(db, [batch], now, day, poll);
      this.tick.d1.last_write_ts = now; this.tick.d1.last_error = null;
      this.tick.d1.rows_written_today += written; this.tick.d1.writes_today += 1;
    } catch (e) {
      this.tick.d1.last_error = `${isoLocal(now)} ${String(e && e.message || e).slice(0, 300)}`;
      await this.pushOutbox(batch, now);
      return;
    }
    for (const p of pending) {
      try {
        const written = await this._execBatches(db, [p.batch], now, day, null);
        this.tick.d1.rows_written_today += written; this.tick.d1.writes_today += 1;
        await this.deleteOutboxKeys([p.key]);
      } catch (e) {
        const attempts = (p.attempts || 0) + 1;
        this.tick.d1.last_error = `${isoLocal(now)} ${String(e && e.message || e).slice(0, 300)}`;
        if (attempts >= OUTBOX_MAX_ATTEMPTS) {
          this.noteError("outbox-poison", `${p.key}: ${String(e && e.message || e)}`);
          await this.deleteOutboxKeys([p.key]);
        } else {
          await this.putOutboxPayload(p.key, p.batch, attempts);
        }
      }
    }
    this.tick.d1.outbox = Math.max(0, (await this.storage.list({ prefix: "outbox:" })).size);
  }

  async putOutboxPayload(key, batch, attempts = 0) {
    const bytes = await gzipText(JSON.stringify({ ...batch.toJSON(), alerts: batch.alerts || [], attempts }));
    const prev = await this.storage.get(key);
    const prevN = prev && typeof prev === "object" && prev.chunked ? prev.n : 0;
    if (bytes.length <= CHUNK_BYTES) {
      await this.storage.put(key, bytes);
      if (prevN > 0) await this.storage.delete(Array.from({ length: prevN }, (_, i) => `outbox_chunk:${key}:${i}`));
      return;
    }
    const n = Math.ceil(bytes.length / CHUNK_BYTES);
    const obj = { [key]: { chunked: true, n, bytes: bytes.length } };
    for (let i = 0; i < n; i++) obj[`outbox_chunk:${key}:${i}`] = bytes.slice(i * CHUNK_BYTES, (i + 1) * CHUNK_BYTES);
    await this.storage.put(obj);
    if (prevN > n) await this.storage.delete(Array.from({ length: prevN - n }, (_, i) => `outbox_chunk:${key}:${n + i}`));
  }

  async readOutboxBytes(key, raw) {
    if (raw && typeof raw === "object" && !(raw instanceof Uint8Array) && !ArrayBuffer.isView(raw) && raw.chunked) {
      const ckeys = Array.from({ length: raw.n }, (_, i) => `outbox_chunk:${key}:${i}`);
      const parts = await this.storage.get(ckeys);
      const out = new Uint8Array(raw.bytes);
      let o = 0;
      for (const ck of ckeys) {
        const part = parts.get(ck);
        if (!part) return null;
        const u = part instanceof Uint8Array ? part : new Uint8Array(part);
        out.set(u, o); o += u.length;
      }
      return out;
    }
    return raw instanceof Uint8Array ? raw : new Uint8Array(raw);
  }

  async deleteOutboxKeys(keys) {
    if (!keys.length) return;
    const vals = await this.storage.get(keys);
    const all = [...keys];
    for (const k of keys) {
      const v = vals.get(k);
      if (v && typeof v === "object" && v.chunked && v.n > 0) {
        for (let i = 0; i < v.n; i++) all.push(`outbox_chunk:${k}:${i}`);
      }
    }
    await this.storage.delete(all);
  }

  async loadOutbox() {
    const m = await this.storage.list({ prefix: "outbox:", limit: OUTBOX_RETRY_PER_TICK });
    const out = [];
    for (const [key, raw] of m) {
      try {
        const bytes = await this.readOutboxBytes(key, raw);
        if (!bytes) { await this.deleteOutboxKeys([key]); continue; }
        const o = JSON.parse(await gunzipText(bytes));
        const b = RowBatch.fromJSON(o); b.alerts = o.alerts || [];
        out.push({ key, batch: b, attempts: Number(o.attempts) || 0 });
      } catch {
        await this.deleteOutboxKeys([key]);
      }
    }
    return out;
  }

  async pushOutbox(batch, now) {
    if (batch.n === 0 && !(batch.alerts && batch.alerts.length)) return;
    const all = await this.storage.list({ prefix: "outbox:" });
    if (all.size >= OUTBOX_MAX) {
      const oldest = [...all.keys()].sort().slice(0, all.size - OUTBOX_MAX + 1);
      await this.deleteOutboxKeys(oldest);
    }
    let key = `outbox:${now.toFixed(3)}`;
    if (all.has(key)) {
      let seq = 1;
      while (all.has(`${key}:${seq}`)) seq += 1;
      key = `${key}:${seq}`;
    }
    await this.putOutboxPayload(key, batch, 0);
    this.tick.d1.outbox = Math.min(OUTBOX_MAX, all.size + 1);
  }

  // ---- documents ---------------------------------------------------------------------------------------------
  feedsRaw() { const o = {}; for (const [k, v] of this.raw) o[k] = v.bytes; return o; }

  buildDocs(now, withAlerts) {
    if (!this.site || !this.site.schedule) return;
    const holdsLastHour = () => this.holds.map(h => ({ stop_id: h.stop_id, route_id: h.route_id, direction: h.direction, dwell_sec: h.dwell_sec, stopped_from_ts: h.stopped_from_ts }));
    const live = buildLive({ feedsRaw: this.feedsRaw(), alertsDoc: this.lastAlertsDoc, schedule: this.site.schedule, lineSched: this.site.lines, clientModel: this.site.model,
                             now, holdsLastHour, liveModel: this.site.liveModel, source: "engine" });
    const body = JSON.stringify(live);
    this.docs.live = { body, ts: now, etag: `"${hashText(body)}"` };
    if (withAlerts || !this.docs.alerts) {
      const rows = this.book.recent(now, 86400);
      const assessed = assessAlerts(rows, { delayModel: this.site.delayModel, live, now });
      const abody = JSON.stringify(assessed);
      this.docs.alerts = { body: abody, ts: now, etag: `"${hashText(abody)}"` };
    }
  }

  // ---- what the Worker asks of the object -------------------------------------------------------------------
  health(now = nowSec()) {
    const t = this.tick;
    const feeds = {};
    for (const k of FEED_KEYS) { const f = t.feeds[k] || { ok: false, status: "never" }; feeds[k] = { ...f, raw_age_sec: this.raw.has(k) ? Math.round(now - this.raw.get(k).ts) : null }; }
    const trackers = {};
    for (const [k, v] of this.trackers) trackers[k] = { trips: v.at.state.size, pending: v.at.pending(), dwelling: v.dt.state.size, segments: v.st.state.size };
    const pollAge = t.ts == null ? null : Math.round(now - t.ts);
    return {
      ok: pollAge != null && pollAge < 3 * POLL_SEC && Object.values(feeds).some(f => f.ok),
      now, iso: isoLocal(now), tick: { n: t.n, ts: t.ts, age_sec: pollAge, ms: t.ms },
      feeds, alerts: t.alerts, d1: t.d1, docs: { live_ts: this.docs.live ? this.docs.live.ts : null, alerts_ts: this.docs.alerts ? this.docs.alerts.ts : null },
      site: { base: this.siteBase, loaded_ts: this.site ? this.site.loaded_ts : null, errors: this.site ? this.site.errors : null, live_model: !!(this.site && this.site.liveModel) },
      config: { stops_of_interest: this.cfg.stops ? this.cfg.stops.length : null, sample_stops: this.cfg.sample_stops ? this.cfg.sample_stops.length : null, loaded_ts: this.cfg.loaded_ts },
      trackers, holds_last_hour: this.holds.length, errors: t.errors || [],
    };
  }

  async ensureAlarm() {
    const cur = await this.storage.getAlarm();
    if (cur == null) { await this.storage.setAlarm(Date.now() + 1000); return true; }
    return false;
  }

  /** Flush the trackers (source "flush", confidence ≤ 0.7) — the admin's way to close out before a long stop. */
  async flush(now = nowSec()) {
    if (this._flushInFlight) return this._flushInFlight;
    const prevTick = this._tickInFlight;
    const p = (async () => {
      await this.restored;
      if (prevTick) { try { await prevTick; } catch {} }
      return this._flush(now);
    })();
    this._flushInFlight = p;
    try { return await p; }
    finally { if (this._flushInFlight === p) this._flushInFlight = null; }
  }

  async _flush(now = nowSec()) {
    const batch = new RowBatch();
    let n = 0;
    for (const [key, t] of this.trackers) { const rows = t.at.flush(now); batch.add("arrivals", rows, key); n += rows.length; }
    await this.writeBatch(batch, now, { feeds_ok: 0, feeds_total: 0, ms: 0 });
    await this.persistTrackers([...this.trackers.keys()]);
    return n;
  }

  async fetch(request) {
    await this.restored;
    const url = new URL(request.url);
    const p = url.pathname;
    const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json; charset=utf-8" } });
    if (p === "/health") return json(200, this.health());
    if (p === "/live.json" || p === "/alerts.json") {
      const d = p === "/live.json" ? this.docs.live : this.docs.alerts;
      if (!d) return json(503, { error: "not built yet", tick: this.tick.n, site: this.site ? this.site.errors : "not loaded" });
      return new Response(d.body, { status: 200, headers: { "content-type": "application/json; charset=utf-8", etag: d.etag, "x-generated-ts": String(d.ts) } });
    }
    if (p.startsWith("/feeds/")) {
      const key = p.slice("/feeds/".length);
      if (key === "alerts.json") return this.lastAlertsDoc ? json(200, this.lastAlertsDoc) : json(404, { error: "no alerts document yet" });
      const r = this.raw.get(key);
      if (!r) return json(404, { error: `no bytes for feed ${key}` });
      return new Response(r.bytes, { status: 200, headers: { "content-type": "application/x-protobuf", "x-feed-ts": String(r.feed_ts ?? ""), "x-fetched-at": String(r.ts) } });
    }
    if (p.startsWith("/admin/")) {
      const action = p.slice("/admin/".length);
      if (action === "start") return json(200, { started: await this.ensureAlarm(), alarm: await this.storage.getAlarm() });
      if (action === "tick") return json(200, await this.runTick());
      if (action === "reload-config") { await this.loadSite(nowSec()); return json(200, { site: this.site.errors, config: this.cfg }); }
      if (action === "flush") return json(200, { flushed: await this.flush() });
      if (action === "stop") { await this.storage.deleteAlarm(); return json(200, { stopped: true }); }
      if (action === "state") { const tables = this.env.DB ? (await listDayTables(this.env.DB)).map(t => t.name) : []; return json(200, { health: this.health(), tables, known: [...this.known], outbox: [...(await this.storage.list({ prefix: "outbox:" })).keys()] }); }
      return json(404, { error: "unknown admin action" });
    }
    return json(404, { error: "not found" });
  }
}

function hashText(s) {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619) >>> 0; }
  return h.toString(16).padStart(8, "0") + s.length.toString(16);
}

export { dayTableName, dayBounds };
