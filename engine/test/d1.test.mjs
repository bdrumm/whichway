import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { FakeD1 } from "./fakes.mjs";
import {
  ddl, insertSql, dayTableName, parseDayTable, tableColumns, RowBatch, batchStatements, listDayTables, tablesForWindow,
  dayRows, pageDayTable, countRows, dropOldTables, dirtyDays, ensureGlobal, GLOBAL_DDL, alertStatements, alertsForDay, pollStatement,
} from "../src/d1.js";

const HERE = dirname(fileURLToPath(import.meta.url));

const arrival = (tripKey, stop, ts, extra = {}) => ({
  trip_key: tripKey, trip_id: tripKey.split("|")[1], route_id: "A", start_date: "20261031", direction: "N", stop_id: stop,
  arrival_ts: ts, departure_ts: ts + 20, source: "rt_dropoff", first_seen_ts: ts - 300, last_seen_ts: ts - 30, first_pred_ts: ts - 5,
  n_predictions: 9, pred_drift_sec: 5, confidence: 1, train_id: null, sched_track: "B1", actual_track: null, ...extra,
});

test("the migration file and GLOBAL_DDL agree, and both apply to SQLite", async () => {
  const sql = readFileSync(join(HERE, "..", "migrations", "0001_global.sql"), "utf8");
  const a = new FakeD1(); await a.exec(sql);
  const b = new FakeD1(); await ensureGlobal(b);
  assert.deepEqual(a.tables(), b.tables());
  for (const t of a.tables()) {
    const ca = a.db.prepare(`PRAGMA table_info(${t})`).all().map(r => [r.name, r.type, r.pk]);
    const cb = b.db.prepare(`PRAGMA table_info(${t})`).all().map(r => [r.name, r.type, r.pk]);
    assert.deepEqual(ca, cb, t);
  }
  assert.equal(GLOBAL_DDL.length, 5);
});

test("day tables: names, DDL, json_each inserts that replace on the key, the dirty mark", async () => {
  const db = new FakeD1(); await ensureGlobal(db);
  assert.equal(dayTableName("arrivals", "2026-10-31"), "arrivals_2026_10_31");
  assert.deepEqual(parseDayTable("eta_samples_2026_11_01"), { kind: "eta_samples", day: "2026-11-01" });
  assert.equal(parseDayTable("alerts"), null);
  assert.throws(() => dayTableName("arrivals", "20261031"), /bad day/);
  assert.deepEqual(tableColumns("snapshots").slice(-2), ["n_arrivals_emitted", "ingested_ts"], "feed is already a snapshot column");
  assert.equal(tableColumns("arrivals").length, 20);
  assert.match(insertSql("dwells", "2026-10-31"), /INSERT OR REPLACE INTO dwells_2026_10_31 .* FROM json_each\(\?1\)$/);

  const batch = new RowBatch();
  // 1791432000 = 2026-10-08 00:00 EDT; one row the day before, one twice (the later one wins)
  batch.add("arrivals", [arrival("20261008|a..N", "A31N", 1791432100), arrival("20261008|a..N", "A31N", 1791432160, { confidence: 0.6 }), arrival("20261007|b..N", "A32N", 1791431999)], "ace");
  batch.add("snapshots", [{ feed: "ace", fetched_at: 1791432100, feed_ts: 1791432090, n_trip_updates: 3, n_vehicles: 2, n_arrivals_emitted: 1 }]);
  batch.add("dwells", [], "ace");
  assert.equal(batch.n, 4);
  const { stmts, created } = batchStatements(db, batch, 1791432200);
  assert.deepEqual(created, ["arrivals_2026_10_08", "arrivals_2026_10_07", "snapshots_2026_10_08"]);
  await db.batch(stmts);
  assert.equal(await countRows(db, "arrivals", "2026-10-08"), 1);
  const rows = await dayRows(db, "arrivals", "2026-10-08");
  assert.equal(rows[0].arrival_ts, 1791432160); assert.equal(rows[0].confidence, 0.6); assert.equal(rows[0].train_id, null); assert.equal(rows[0].sched_track, "B1");
  assert.equal(rows[0].n_predictions, 9);
  const full = await db.prepare("SELECT feed, ingested_ts FROM arrivals_2026_10_08").first();
  assert.equal(full.feed, "ace"); assert.equal(full.ingested_ts, 1791432200);
  assert.deepEqual((await dirtyDays(db)).map(d => [d.tbl, d.day, d.rows]), [["arrivals", "2026-10-07", 1], ["arrivals", "2026-10-08", 2], ["snapshots", "2026-10-08", 1]]);
  // a second batch on a known table adds no DDL and bumps the dirty row
  const b2 = new RowBatch(); b2.add("arrivals", [arrival("20261008|c..N", "A31N", 1791432300)], "ace");
  const r2 = batchStatements(db, b2, 1791432330, new Set(["arrivals_2026_10_08"]));
  assert.deepEqual(r2.created, []); assert.equal(r2.stmts.length, 2);
  await db.batch(r2.stmts);
  const d = (await dirtyDays(db)).find(x => x.day === "2026-10-08" && x.tbl === "arrivals");
  assert.equal(d.rows, 3); assert.equal(d.last_ts, 1791432330); assert.equal(d.since_ts, 1791432200);
  // the round trip of RowBatch (the outbox)
  const back = RowBatch.fromJSON(JSON.parse(JSON.stringify(b2)));
  assert.equal(back.n, 1); assert.deepEqual([...back.pairs()][0].slice(0, 2), ["arrivals", "2026-10-08"]);
  // tables, windows, paging
  assert.deepEqual((await listDayTables(db)).map(t => t.name), ["arrivals_2026_10_07", "arrivals_2026_10_08", "snapshots_2026_10_08"]);
  assert.deepEqual((await tablesForWindow(db, "arrivals", 1791432000 - 7200, 1791432400)).map(t => t.day), ["2026-10-07", "2026-10-08"]);
  const pages = []; for await (const p of pageDayTable(db, "arrivals", "2026-10-08", 1)) pages.push(p);
  assert.deepEqual(pages.map(p => p.map(r => r.trip_key)), [["20261008|a..N"], ["20261008|c..N"]]);
  assert.deepEqual((await dayRows(db, "arrivals", "2026-10-08", { stop: "A31N", sinceTs: 1791432200 })).map(r => r.trip_key), ["20261008|c..N"]);
  await db.batch([pollStatement(db, { ts: 1791432330, feeds_ok: 8, feeds_total: 8, rows: 1, ms: 120, errors: null })]);
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM polls").first()).n, 1);
  // retention: 45 days before 2026-11-22 drops 2026-10-07 only; a veto keeps it
  assert.deepEqual(await dropOldTables(db, 45, "2026-11-22", t => t.day === "2026-10-07"), []);
  assert.deepEqual(await dropOldTables(db, 45, "2026-11-22"), ["arrivals_2026_10_07"]);
  assert.deepEqual(await dropOldTables(db, 45, "2026-11-22"), []);
});

test("alerts: JSON lists in, arrays out, the day's rows with last_seen_ts clamped to the day", async () => {
  const db = new FakeD1(); await ensureGlobal(db);
  const row = { alert_id: "lmm:1", alert_type: "Delays", planned: false, cause_category: "signal", created_at: 1791430000, updated_at: null,
    active_start: 1791430000, active_end: null, routes: ["A", "C"], stops: [], header: 'Signal "problems"', description: "", last_seen_ts: 1791440000,
    first_seen_ts: 1791430100, row_hash: "h1" };
  await db.batch(alertStatements(db, [row, { ...row, active_start: null, last_seen_ts: 1791431000 }]));
  const raw = await db.prepare("SELECT planned, routes, active_start_key FROM alerts ORDER BY active_start_key").all();
  assert.deepEqual(raw.results, [{ planned: 0, routes: '["A","C"]', active_start_key: "" }, { planned: 0, routes: '["A","C"]', active_start_key: "1791430000" }]);
  // replace on the key keeps one row
  await db.batch(alertStatements(db, [{ ...row, header: "changed", last_seen_ts: 1791520000 }]));
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM alerts").first()).n, 2);
  const oct7 = await alertsForDay(db, "2026-10-07");    // ends 1791432000
  assert.deepEqual(oct7.map(r => [r.active_start, r.last_seen_ts, r.planned, r.routes]), [[null, 1791431000, false, ["A", "C"]], [1791430000, 1791432000, false, ["A", "C"]]]);
  const oct8 = await alertsForDay(db, "2026-10-08");
  assert.deepEqual(oct8.map(r => [r.active_start, r.last_seen_ts, r.header]), [[1791430000, 1791518400, "changed"]]);
  assert.equal(Object.keys(oct8[0]).length, 13);
});

test("DDL is valid for every kind", async () => {
  const db = new FakeD1();
  for (const kind of ["arrivals", "dwells", "eta_samples", "segment_runs", "snapshots"]) for (const s of ddl(kind, "2026-01-02")) await db.prepare(s).run();
  assert.equal(db.tables().length, 5);
  const idxNames = db.db.prepare("SELECT name FROM sqlite_master WHERE type='index'").all().map(r => r.name);
  assert.ok(idxNames.includes("arrivals_2026_01_02_ix"));
  assert.ok(idxNames.includes("arrivals_2026_01_02_route_ix"));
  assert.ok(idxNames.includes("dwells_2026_01_02_ix"));
  assert.ok(idxNames.includes("dwells_2026_01_02_ts_ix"));
  // EXPLAIN QUERY PLAN confirms /api/line/ and restoreHolds avoid full-table scans
  const linePlan = db.db.prepare(
    "EXPLAIN QUERY PLAN SELECT trip_key, stop_id, arrival_ts, departure_ts, train_id FROM arrivals_2026_01_02 WHERE arrival_ts >= ?1 AND arrival_ts < ?2 AND route_id = ?3 AND direction = ?4 ORDER BY arrival_ts"
  ).all(100, 200, "A", "N").map(r => r.detail).join(" | ");
  assert.match(linePlan, /USING (COVERING )?INDEX arrivals_2026_01_02_route_ix/);
  const holdsPlan = db.db.prepare(
    "EXPLAIN QUERY PLAN SELECT trip_key, route_id, direction, stop_id, stopped_from_ts, stopped_to_ts, dwell_sec, polls FROM dwells_2026_01_02 WHERE dwell_sec >= ?1 AND stopped_from_ts >= ?2"
  ).all(150, 100).map(r => r.detail).join(" | ");
  assert.match(holdsPlan, /USING (COVERING )?INDEX dwells_2026_01_02_ts_ix/);
});
