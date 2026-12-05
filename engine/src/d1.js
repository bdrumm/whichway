// D1: one table per (kind, New York day) so retention is a DROP, not a DELETE billed per row. Rows go in through
// json_each so one statement carries a thousand rows under the 100-parameter limit. The global tables
// (alerts, polls, dirty_days, compactions) come from migrations/0001_global.sql.

import { ARRIVAL_COLUMNS, ETA_SAMPLE_COLUMNS, DWELL_COLUMNS, SEGMENT_RUN_COLUMNS, SNAPSHOT_COLUMNS, ALERT_COLUMNS, INT_COLUMNS } from "./config.js";
import { localDate, dayBounds } from "./nydate.js";

/** The day-partitioned kinds: their columns, the column that picks the day, the dedupe key (= primary key),
 *  the secondary index, and the R2 file prefix the compactor writes. */
export const DAY_TABLES = {
  arrivals:     { columns: ARRIVAL_COLUMNS,     ts: "arrival_ts",      key: ["trip_key", "stop_id"],            index: ["stop_id", "arrival_ts"],      extraIndexes: [["route_ix", ["route_id", "direction", "arrival_ts"]]], file: "arrivals_all" },
  dwells:       { columns: DWELL_COLUMNS,       ts: "stopped_from_ts", key: ["trip_key", "stop_id"],            index: ["stop_id", "stopped_from_ts"], extraIndexes: [["ts_ix", ["stopped_from_ts"]]], file: "dwells_all" },
  eta_samples:  { columns: ETA_SAMPLE_COLUMNS,  ts: "at_ts",           key: ["trip_key", "stop_id", "at_stop"], index: null,                           extraIndexes: [], file: "eta_samples" },
  segment_runs: { columns: SEGMENT_RUN_COLUMNS, ts: "depart_ts",       key: ["trip_key", "to_stop"],            index: null,                           extraIndexes: [], file: "segment_runs" },
  snapshots:    { columns: SNAPSHOT_COLUMNS,    ts: "fetched_at",      key: ["feed", "fetched_at"],             index: null,                           extraIndexes: [], file: "snapshots" },
};
export const DAY_TABLE_KINDS = Object.keys(DAY_TABLES);

export const MAX_ROWS_PER_STMT = 1000;
const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
const TABLE_RE = /^(arrivals|dwells|eta_samples|segment_runs|snapshots)_(\d{4})_(\d{2})_(\d{2})$/;

const REAL_COLUMNS = new Set(["confidence", "pred_drift_sec", "dwell_sec", "run_sec", "feed_ts", "fetched_at", "created_at", "updated_at", "active_start", "active_end"]);
export function sqlType(col) {
  if (INT_COLUMNS.has(col)) return "INTEGER";
  if (col.endsWith("_ts") || REAL_COLUMNS.has(col)) return "REAL";
  return "TEXT";
}

export function dayTableName(kind, day) {
  if (!DAY_TABLES[kind]) throw new Error(`unknown table kind ${kind}`);
  if (!DAY_RE.test(day)) throw new Error(`bad day ${day}`);
  return `${kind}_${day.replace(/-/g, "_")}`;
}

/** {kind, day} for a day table's name, or null. */
export function parseDayTable(name) {
  const m = TABLE_RE.exec(name);
  return m ? { kind: m[1], day: `${m[2]}-${m[3]}-${m[4]}` } : null;
}

/** The columns a day table holds: the day file's, then feed and ingested_ts. */
export function tableColumns(kind) {
  const cols = DAY_TABLES[kind].columns.slice();
  if (!cols.includes("feed")) cols.push("feed");
  cols.push("ingested_ts");
  return cols;
}

/** The DDL for a day table (idempotent). */
export function ddl(kind, day) {
  const t = DAY_TABLES[kind];
  const name = dayTableName(kind, day);
  const cols = tableColumns(kind).map(c => `${c} ${sqlType(c)}${t.key.includes(c) ? " NOT NULL" : ""}`);
  const out = [`CREATE TABLE IF NOT EXISTS ${name} (${cols.join(", ")}, PRIMARY KEY (${t.key.join(", ")}) ON CONFLICT REPLACE) WITHOUT ROWID`];
  if (t.index) out.push(`CREATE INDEX IF NOT EXISTS ${name}_ix ON ${name} (${t.index.join(", ")})`);
  for (const [suffix, idxCols] of t.extraIndexes || []) out.push(`CREATE INDEX IF NOT EXISTS ${name}_${suffix} ON ${name} (${idxCols.join(", ")})`);
  return out;
}

/** The insert statement text for a day table: one JSON array of rows in ?1, the ingestion time in ?2. */
export function insertSql(kind, day) {
  const t = DAY_TABLES[kind];
  const name = dayTableName(kind, day);
  const cols = tableColumns(kind);
  const sel = cols.map(c => (c === "ingested_ts" ? "?2" : `json_extract(value, '$.${c}')`));
  return `INSERT OR REPLACE INTO ${name} (${cols.join(", ")}) SELECT ${sel.join(", ")} FROM json_each(?1)`;
}

/** Rows → the prepared statements that write them (chunked), for a kind and a day. */
export function insertStatements(db, kind, day, rows, ingestedTs) {
  const sql = insertSql(kind, day);
  const out = [];
  for (let i = 0; i < rows.length; i += MAX_ROWS_PER_STMT) {
    out.push(db.prepare(sql).bind(JSON.stringify(rows.slice(i, i + MAX_ROWS_PER_STMT)), ingestedTs));
  }
  return out;
}

export function dirtyStatement(db, kind, day, now, n) {
  return db.prepare(
    "INSERT INTO dirty_days (tbl, day, since_ts, last_ts, rows) VALUES (?1, ?2, ?3, ?3, ?4) " +
    "ON CONFLICT (tbl, day) DO UPDATE SET last_ts = excluded.last_ts, rows = rows + excluded.rows").bind(kind, day, now, n);
}

export function pollStatement(db, p) {
  return db.prepare("INSERT OR REPLACE INTO polls (ts, feeds_ok, feeds_total, rows, ms, errors) VALUES (?1, ?2, ?3, ?4, ?5, ?6)")
    .bind(p.ts, p.feeds_ok, p.feeds_total, p.rows, p.ms, p.errors ? JSON.stringify(p.errors) : null);
}

export const ALERT_TABLE_COLUMNS = [...ALERT_COLUMNS, "active_start_key", "first_seen_ts", "row_hash"];

/** Alert rows (the store shape plus first_seen_ts and row_hash) → one INSERT OR REPLACE through json_each. */
export function alertStatements(db, rows) {
  const cols = ALERT_TABLE_COLUMNS;
  const sel = cols.map(c => {
    if (c === "routes" || c === "stops") return `json_extract(value, '$.${c}')`;   // stays JSON text
    return `json_extract(value, '$.${c}')`;
  });
  const sql = `INSERT OR REPLACE INTO alerts (${cols.join(", ")}) SELECT ${sel.join(", ")} FROM json_each(?1)`;
  const prepared = rows.map(r => ({
    ...r,
    planned: r.planned ? 1 : 0,
    routes: JSON.stringify(r.routes || []),
    stops: JSON.stringify(r.stops || []),
    active_start_key: r.active_start == null ? "" : String(r.active_start),
  }));
  const out = [];
  for (let i = 0; i < prepared.length; i += MAX_ROWS_PER_STMT) out.push(db.prepare(sql).bind(JSON.stringify(prepared.slice(i, i + MAX_ROWS_PER_STMT))));
  return out;
}

/** Group emitted rows by (kind, day) for a batch; rows carry their feed. */
export class RowBatch {
  constructor() { this.groups = new Map(); this.n = 0; }   // kind -> Map(day -> rows)
  add(kind, rows, feed) {
    if (!rows || !rows.length) return;
    const t = DAY_TABLES[kind];
    let days = this.groups.get(kind);
    if (!days) { days = new Map(); this.groups.set(kind, days); }
    for (const r of rows) {
      const ts = r[t.ts];
      if (ts == null || Number.isNaN(ts)) continue;
      const day = localDate(ts);
      let list = days.get(day);
      if (!list) { list = []; days.set(day, list); }
      list.push(feed !== undefined && r.feed === undefined ? { ...r, feed } : r);
      this.n += 1;
    }
  }
  *pairs() { for (const [kind, days] of this.groups) for (const [day, rows] of days) yield [kind, day, rows]; }
  toJSON() { return { groups: [...this.pairs()] }; }
  static fromJSON(o) {
    const b = new RowBatch();
    for (const [kind, day, rows] of o.groups || []) { let days = b.groups.get(kind); if (!days) { days = new Map(); b.groups.set(kind, days); } days.set(day, (days.get(day) || []).concat(rows)); b.n += rows.length; }
    return b;
  }
}

/** The statements that write a RowBatch at ``now``: DDL for tables not yet known, the inserts, the dirty marks. */
export function batchStatements(db, batch, now, known = new Set()) {
  const stmts = [];
  const created = [];
  for (const [kind, day, rows] of batch.pairs()) {
    const name = dayTableName(kind, day);
    if (!known.has(name)) { for (const s of ddl(kind, day)) stmts.push(db.prepare(s)); created.push(name); }
    stmts.push(...insertStatements(db, kind, day, rows, now));
    stmts.push(dirtyStatement(db, kind, day, now, rows.length));
  }
  return { stmts, created };
}

// ---- queries ----------------------------------------------------------------------------------------------------

/** Every day table present, as [{name, kind, day}] sorted by day. */
export async function listDayTables(db) {
  const r = await db.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name GLOB '*_[0-9][0-9][0-9][0-9]_[0-9][0-9]_[0-9][0-9]'").all();
  const out = [];
  for (const row of r.results || []) { const p = parseDayTable(row.name); if (p) out.push({ name: row.name, ...p }); }
  return out.sort((a, b) => (a.day < b.day ? -1 : a.day > b.day ? 1 : a.kind < b.kind ? -1 : 1));
}

/** The day tables of a kind that can hold rows between two timestamps. */
export async function tablesForWindow(db, kind, sinceTs, untilTs) {
  const all = await listDayTables(db);
  const from = localDate(sinceTs), to = localDate(untilTs);
  return all.filter(t => t.kind === kind && t.day >= from && t.day <= to);
}

/** Rows from one day table between two bounds on the kind's ts column, optionally at a stop or set of stops. */
export async function dayRows(db, kind, day, { sinceTs = null, untilTs = null, stop = null, where = "", params = [] } = {}) {
  const t = DAY_TABLES[kind];
  const name = dayTableName(kind, day);
  const conds = [], args = [];
  if (sinceTs != null) { conds.push(`${t.ts} >= ?`); args.push(sinceTs); }
  if (untilTs != null) { conds.push(`${t.ts} < ?`); args.push(untilTs); }
  if (stop != null) { conds.push("stop_id = ?"); args.push(stop); }
  if (where) { conds.push(where); args.push(...params); }
  const sql = `SELECT ${t.columns.join(", ")} FROM ${name}${conds.length ? " WHERE " + conds.join(" AND ") : ""} ORDER BY ${t.ts}`;
  const r = await db.prepare(sql).bind(...args).all();
  return r.results || [];
}

/** Page through a day table in primary-key order; yields arrays of up to ``pageSize`` rows. */
export async function* pageDayTable(db, kind, day, pageSize = 5000) {
  const t = DAY_TABLES[kind];
  const name = dayTableName(kind, day);
  const cols = t.columns.join(", ");
  const keyList = t.key.join(", ");
  let last = null;
  for (;;) {
    let stmt;
    if (last === null) stmt = db.prepare(`SELECT ${cols} FROM ${name} ORDER BY ${keyList} LIMIT ${pageSize}`);
    else {
      const ph = t.key.map((_, i) => `?${i + 1}`).join(", ");
      stmt = db.prepare(`SELECT ${cols} FROM ${name} WHERE (${keyList}) > (${ph}) ORDER BY ${keyList} LIMIT ${pageSize}`).bind(...t.key.map(k => last[k]));
    }
    const r = await stmt.all();
    const rows = r.results || [];
    if (!rows.length) return;
    yield rows;
    if (rows.length < pageSize) return;
    last = rows[rows.length - 1];
  }
}

export async function countRows(db, kind, day) {
  const r = await db.prepare(`SELECT COUNT(*) AS n FROM ${dayTableName(kind, day)}`).first();
  return r ? Number(r.n) : 0;
}

/** Drop day tables older than ``keepDays`` before ``today``; returns the names dropped. ``keep(name)`` can veto. */
export async function dropOldTables(db, keepDays, today, keep = () => false) {
  const cutoff = localDate(dayBounds(today)[0] - keepDays * 86400);
  const dropped = [];
  for (const t of await listDayTables(db)) {
    if (t.day < cutoff && !keep(t)) { await db.prepare(`DROP TABLE IF EXISTS ${t.name}`).run(); dropped.push(t.name); }
  }
  return dropped;
}

export async function dirtyDays(db) {
  const r = await db.prepare("SELECT tbl, day, since_ts, last_ts, rows FROM dirty_days ORDER BY day, tbl").all();
  return r.results || [];
}

/** Alerts rows (store shape) that were live during a New York day. */
export async function alertsForDay(db, day) {
  const [start, end] = dayBounds(day);
  const r = await db.prepare(`SELECT ${ALERT_TABLE_COLUMNS.join(", ")} FROM alerts WHERE first_seen_ts < ?1 AND last_seen_ts >= ?2 ORDER BY first_seen_ts, alert_id`).bind(end, start).all();
  return (r.results || []).map(row => alertRowOut(row, end));
}

/** The store/day-file shape of an alerts table row: arrays back, planned a boolean, last_seen_ts clamped to the day. */
export function alertRowOut(row, dayEnd = null) {
  const o = {};
  for (const c of ALERT_COLUMNS) o[c] = row[c] === undefined ? null : row[c];
  o.planned = !!row.planned;
  o.routes = parseList(row.routes); o.stops = parseList(row.stops);
  if (dayEnd != null && o.last_seen_ts != null && o.last_seen_ts > dayEnd) o.last_seen_ts = dayEnd;
  return o;
}
function parseList(v) { if (Array.isArray(v)) return v; if (typeof v !== "string" || !v) return []; try { const x = JSON.parse(v); return Array.isArray(x) ? x : []; } catch { return []; } }

export const GLOBAL_DDL = [
  "CREATE TABLE IF NOT EXISTS alerts (" + ALERT_TABLE_COLUMNS.map(c => `${c} ${c === "planned" ? "INTEGER" : sqlType(c)}`).join(", ") +
    ", PRIMARY KEY (alert_id, active_start_key) ON CONFLICT REPLACE) WITHOUT ROWID",
  "CREATE INDEX IF NOT EXISTS alerts_seen ON alerts (last_seen_ts)",
  "CREATE TABLE IF NOT EXISTS polls (ts REAL PRIMARY KEY, feeds_ok INTEGER, feeds_total INTEGER, rows INTEGER, ms REAL, errors TEXT)",
  "CREATE TABLE IF NOT EXISTS dirty_days (tbl TEXT NOT NULL, day TEXT NOT NULL, since_ts REAL, last_ts REAL, rows INTEGER, PRIMARY KEY (tbl, day))",
  "CREATE TABLE IF NOT EXISTS compactions (ts REAL, tbl TEXT, day TEXT, rows INTEGER, bytes INTEGER, ms REAL, final INTEGER)",
];

/** Create the global tables (tests and the local fake; production runs migrations/0001_global.sql). */
export async function ensureGlobal(db) {
  for (const s of GLOBAL_DDL) await db.prepare(s).run();
}
