// The compactor: every hour (and once more at 05:12 New York for yesterday's final pass) each dirty (kind, day)
// pair in D1 becomes a day file in R2 laid out like the git data branch, so pipeline/build_site.py and the lake
// read it unchanged: arrivals_all/<day>.csv.gz with the arrivals/ subset at the stops of interest, dwells_all/
// with dwells/ (subset) and holds/ (>= HOLD_SEC anywhere), eta_samples/, segment_runs/, snapshots/,
// alerts/<day>.json.gz; plus runs.json, manifest.json and the DROP of day tables past the retention window.
// Rows are paged out of D1 in key order and streamed through gzip, so a day of every stop fits the Worker.

import { HOLD_SEC } from "./config.js";
import { DAY_TABLES, dayTableName, pageDayTable, dirtyDays, alertsForDay, listDayTables, dropOldTables } from "./d1.js";
import { formatCell, gzipText } from "./csv.js";
import { localDate, dayBounds, isoLocal } from "./nydate.js";

export const RETENTION_DAYS = 45;
export const FINAL_HOUR = 5;          // a day is final from 05:00 New York the next day
export const MAX_PAIRS = 16;
export const PAGE_ROWS = 5000;
export const RUNS_KEEP = 500;
export const CONFIG_KEY = "config/stops_of_interest.json";

export const isFinalDue = (day, now) => now >= dayBounds(day)[1] + FINAL_HOUR * 3600;

/** CSV rows streamed through gzip; holds only the compressed output. */
export class GzipCsv {
  constructor(columns) {
    this.columns = columns; this.rows = 0; this.buf = [columns.join(",")];
    this.cs = new CompressionStream("gzip"); this.writer = this.cs.writable.getWriter();
    this.chunks = []; this.total = 0; this.enc = new TextEncoder();
    this.drain = (async () => { const r = this.cs.readable.getReader(); for (;;) { const { done, value } = await r.read(); if (done) return; this.chunks.push(value); this.total += value.length; } })();
  }
  add(row) { this.buf.push(this.columns.map(c => formatCell(row[c], c)).join(",")); this.rows += 1; }
  async flush() { if (!this.buf.length) return; const text = this.buf.join("\n") + "\n"; this.buf = []; await this.writer.write(this.enc.encode(text)); }
  async finish() {
    await this.flush(); await this.writer.close(); await this.drain;
    const out = new Uint8Array(this.total); let o = 0;
    for (const c of this.chunks) { out.set(c, o); o += c.length; }
    return out;
  }
}

export async function readJson(lake, key, fallback = null) {
  const o = await lake.get(key);
  if (!o) return fallback;
  try { return await o.json(); } catch { return fallback; }
}

/** The stops of interest the batch published (config/stops_of_interest.json), or null when absent. */
export async function loadStopsOfInterest(lake) {
  const doc = await readJson(lake, CONFIG_KEY);
  return doc && Array.isArray(doc.stops) ? new Set(doc.stops) : null;
}

async function putGz(lake, key, bytes, meta) {
  const r = await lake.put(key, bytes, { httpMetadata: { contentType: "application/gzip" }, customMetadata: Object.fromEntries(Object.entries(meta).map(([k, v]) => [k, String(v)])) });
  return r && r.etag ? r.etag : null;
}

/** One day table → its day file(s). Returns [{key, prefix, rows, bytes, etag}] (derived files included). */
export async function compactTable(db, lake, kind, day, { stops = null, final = false, now = Date.now() / 1000 } = {}) {
  const t = DAY_TABLES[kind];
  const writers = [{ prefix: t.file, w: new GzipCsv(t.columns), take: () => true }];
  if (kind === "arrivals" && stops) writers.push({ prefix: "arrivals", w: new GzipCsv(t.columns), take: r => stops.has(r.stop_id) });
  if (kind === "dwells") {
    if (stops) writers.push({ prefix: "dwells", w: new GzipCsv(t.columns), take: r => stops.has(r.stop_id) });
    writers.push({ prefix: "holds", w: new GzipCsv(t.columns), take: r => r.dwell_sec != null && r.dwell_sec >= HOLD_SEC });
  }
  for await (const page of pageDayTable(db, kind, day, PAGE_ROWS)) {
    for (const r of page) for (const x of writers) if (x.take(r)) x.w.add(r);
    for (const x of writers) await x.w.flush();
  }
  const out = [];
  for (const x of writers) {
    const bytes = await x.w.finish();
    const key = `${x.prefix}/${day}.csv.gz`;
    if (x.w.rows === 0) { if (await lake.head(key)) await lake.delete(key); out.push({ key, prefix: x.prefix, rows: 0, bytes: 0, etag: null, deleted: true }); continue; }
    const etag = await putGz(lake, key, bytes, { rows: x.w.rows, final: final ? 1 : 0, written_ts: Math.round(now), kind });
    out.push({ key, prefix: x.prefix, rows: x.w.rows, bytes: bytes.length, etag });
  }
  return out;
}

/** The alerts live during a day → alerts/<day>.json.gz (rows as pipeline/lib.py save_alerts writes them). */
export async function compactAlerts(db, lake, day, { final = false, now = Date.now() / 1000 } = {}) {
  const rows = await alertsForDay(db, day);
  const key = `alerts/${day}.json.gz`;
  if (!rows.length) { if (await lake.head(key)) await lake.delete(key); return [{ key, prefix: "alerts", rows: 0, bytes: 0, etag: null, deleted: true }]; }
  const bytes = await gzipText(JSON.stringify(rows));
  const etag = await putGz(lake, key, bytes, { rows: rows.length, final: final ? 1 : 0, written_ts: Math.round(now), kind: "alerts" });
  return [{ key, prefix: "alerts", rows: rows.length, bytes: bytes.length, etag }];
}

export function emptyManifest() { return { version: 1, days: {}, updated_ts: null, last_run_ts: null }; }

function noteManifest(manifest, day, file, final, now) {
  const d = manifest.days[day] || (manifest.days[day] = {});
  const prev = d[file.prefix];
  if (file.deleted) { delete d[file.prefix]; return; }
  d[file.prefix] = { rows: file.rows, bytes: file.bytes, written_ts: Math.round(now), final, rewrites: prev ? prev.rewrites + (prev.final ? 1 : 0) : 0, etag: file.etag };
}

/** Which (kind, day) pairs to write this run: dirty ones newest day first, then final passes that are due. */
export function planPairs({ dirty, tables, manifest, now, maxPairs = MAX_PAIRS }) {
  const seen = new Set();
  const pairs = [];
  const push = (kind, day, reason, lastTs) => { const k = `${kind}|${day}`; if (seen.has(k)) return; seen.add(k); pairs.push({ kind, day, final: isFinalDue(day, now), reason, last_ts: lastTs }); };
  const byDayDesc = (a, b) => (a.day < b.day ? 1 : a.day > b.day ? -1 : a.kind < b.kind ? -1 : 1);
  for (const d of [...dirty].sort((a, b) => byDayDesc({ day: a.day, kind: a.tbl }, { day: b.day, kind: b.tbl }))) push(d.tbl, d.day, "dirty", d.last_ts);
  const finals = [];
  const days = new Set(tables.map(t => t.day));
  for (const t of tables) {
    const file = DAY_TABLES[t.kind].file;
    const m = manifest.days[t.day] && manifest.days[t.day][file];
    if (isFinalDue(t.day, now) && !(m && m.final)) finals.push({ kind: t.kind, day: t.day });
  }
  for (const day of days) { const m = manifest.days[day] && manifest.days[day].alerts; if (isFinalDue(day, now) && !(m && m.final) && m) finals.push({ kind: "alerts", day }); }
  for (const f of finals.sort(byDayDesc)) push(f.kind, f.day, "final", null);
  return pairs.slice(0, maxPairs);
}

/** Per-feed poll statistics since ``sinceTs`` for runs.json (what the Action's collect record carried). */
async function perFeed(db, now, sinceTs) {
  const out = new Map();
  for (const day of new Set([localDate(sinceTs), localDate(now)])) {
    const name = dayTableName("snapshots", day);
    let r;
    try {
      r = await db.prepare(`SELECT feed, MIN(fetched_at) AS first_ts, MAX(fetched_at) AS last_ts, COUNT(*) AS polls, SUM(n_arrivals_emitted) AS arrivals, MAX(n_trip_updates) AS max_trips FROM ${name} WHERE fetched_at > ?1 GROUP BY feed`).bind(sinceTs).all();
    } catch { continue; }
    for (const row of r.results || []) {
      const cur = out.get(row.feed);
      if (!cur) out.set(row.feed, { feed: row.feed, first_ts: row.first_ts, last_ts: row.last_ts, polls: row.polls, arrivals: row.arrivals, max_trips: row.max_trips });
      else { cur.first_ts = Math.min(cur.first_ts, row.first_ts); cur.last_ts = Math.max(cur.last_ts, row.last_ts); cur.polls += row.polls; cur.arrivals += row.arrivals; cur.max_trips = Math.max(cur.max_trips, row.max_trips); }
    }
  }
  return [...out.values()].sort((a, b) => (a.feed < b.feed ? -1 : 1));
}

/**
 * One compaction run. Returns a summary {pairs: [...], written, dropped, duration_sec}. Options: now (epoch s),
 * maxPairs, retentionDays, only (a [kind, day] to force), log.
 */
export async function compact(env, { now = Date.now() / 1000, maxPairs = MAX_PAIRS, retentionDays = RETENTION_DAYS, only = null, log = null } = {}) {
  const db = env.DB, lake = env.LAKE;
  const t0 = Date.now();
  const say = log || (() => {});
  const stops = await loadStopsOfInterest(lake);
  const manifest = (await readJson(lake, "manifest.json")) || emptyManifest();
  if (!manifest.days) manifest.days = {};
  const dirty = await dirtyDays(db);
  const tables = await listDayTables(db);
  const existing = new Set(tables.map(t => t.name));
  let pairs = planPairs({ dirty, tables, manifest, now, maxPairs });
  if (only) pairs = [{ kind: only[0], day: only[1], final: isFinalDue(only[1], now), reason: "forced", last_ts: null }];
  const summary = { ts: now, pairs: [], written: {}, dropped: [], errors: [], stops_of_interest: stops ? stops.size : null };
  const postManifestStmts = [];
  for (const p of pairs) {
    const t1 = Date.now();
    try {
      let files;
      if (p.kind === "alerts") files = await compactAlerts(db, lake, p.day, { final: p.final, now });
      else {
        if (!existing.has(dayTableName(p.kind, p.day))) {
          postManifestStmts.push(db.prepare("DELETE FROM dirty_days WHERE tbl = ?1 AND day = ?2").bind(p.kind, p.day));
          continue;
        }
        files = await compactTable(db, lake, p.kind, p.day, { stops, final: p.final, now });
      }
      const ms = Date.now() - t1;
      for (const f of files) {
        noteManifest(manifest, p.day, f, p.final, now);
        (summary.written[f.prefix] || (summary.written[f.prefix] = {}))[p.day] = f.rows;
      }
      const main = files[0];
      postManifestStmts.push(db.prepare("INSERT INTO compactions (ts, tbl, day, rows, bytes, ms, final) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)").bind(now, p.kind, p.day, main.rows, main.bytes, ms, p.final ? 1 : 0));
      postManifestStmts.push(db.prepare("DELETE FROM dirty_days WHERE tbl = ?1 AND day = ?2 AND last_ts <= ?3").bind(p.kind, p.day, p.last_ts != null ? p.last_ts : now));
      summary.pairs.push({ ...p, rows: main.rows, bytes: main.bytes, ms, files: files.map(f => f.key) });
      say(`compacted ${p.kind} ${p.day}: ${main.rows} rows, ${main.bytes} bytes, final=${p.final}`);
    } catch (e) {
      summary.errors.push({ kind: p.kind, day: p.day, error: String(e && e.message || e) });
      say(`compaction of ${p.kind} ${p.day} failed: ${e}`);
    }
  }
  // the run record, as pipeline/collect.py append_run wrote it; per_feed from the snapshots since the last run
  const since = manifest.last_run_ts || dayBounds(localDate(now))[0];   // the first run: since midnight
  const runs = (await readJson(lake, "runs.json")) || [];
  const pf = await perFeed(db, now, since);
  const record = {
    ts: now, iso: isoLocal(now), kind: "collect", source: "engine",
    feeds: pf.map(f => f.feed),
    polls: pf.reduce((n, f) => Math.max(n, f.polls), 0),
    arrivals: pf.reduce((n, f) => n + (Number(f.arrivals) || 0), 0),
    errors: summary.errors.length,
    per_feed: pf, written: summary.written, pairs: summary.pairs.length,
    duration_sec: Math.round((Date.now() - t0) / 1000),
  };
  runs.push(record);
  await lake.put("runs.json", JSON.stringify(runs.slice(-RUNS_KEEP)), { httpMetadata: { contentType: "application/json" } });
  manifest.updated_ts = now; manifest.last_run_ts = now;
  await lake.put("manifest.json", JSON.stringify(manifest), { httpMetadata: { contentType: "application/json" } });
  // Only clear dirty_days and record compactions after manifest.json has been persisted cleanly in R2.
  if (postManifestStmts.length) await db.batch(postManifestStmts);
  // retention: day tables past the window whose rows are already in R2 (not dirty)
  const stillDirty = new Set((await dirtyDays(db)).map(d => `${d.tbl}|${d.day}`));
  summary.dropped = await dropOldTables(db, retentionDays, localDate(now), t => stillDirty.has(`${t.kind}|${t.day}`));
  try {
    await db.batch([
      db.prepare("DELETE FROM polls WHERE ts < ?1").bind(now - 14 * 86400),
      db.prepare("DELETE FROM compactions WHERE ts < ?1").bind(now - 90 * 86400),
      db.prepare("DELETE FROM alerts WHERE last_seen_ts < ?1").bind(now - retentionDays * 86400),
    ]);
  } catch (e) { summary.errors.push({ kind: "prune", error: String(e && e.message || e) }); }
  summary.duration_sec = (Date.now() - t0) / 1000;
  return summary;
}
