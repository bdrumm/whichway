// The compactor against the synthetic-corridor parity fixture: the day files it writes to R2 hold exactly the rows
// the trackers emitted (deduped on the key, last wins), in the pandas CSV form, with the derived subsets, the
// manifest, the run record, the final pass and the retention DROP.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { FakeD1, FakeR2 } from "./fakes.mjs";
import { dedupeLast } from "./replay.mjs";
import { RowBatch, batchStatements, ensureGlobal, DAY_TABLES, alertStatements, listDayTables, dirtyDays } from "../src/d1.js";
import { compact, compactTable, isFinalDue, planPairs, emptyManifest, GzipCsv } from "../src/compactor.js";
import { fromCsv, typedRows, gunzipText, gunzipBytes } from "../src/csv.js";
import { localDate, dayBounds } from "../src/nydate.js";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "parity", "synthetic-corridor");
const expected = JSON.parse(readFileSync(join(ROOT, "expected.json"), "utf8"));
const DAY = localDate(expected.snapshots[0].fetched_at);
const NUMERIC = ["arrival_ts", "departure_ts", "first_seen_ts", "last_seen_ts", "first_pred_ts", "n_predictions", "pred_drift_sec", "confidence",
  "stopped_from_ts", "stopped_to_ts", "dwell_sec", "polls", "at_ts", "stops_ahead", "eta_ts", "depart_ts", "arrive_ts", "run_sec",
  "fetched_at", "feed_ts", "n_trip_updates", "n_vehicles", "n_arrivals_emitted"];

async function seeded(now) {
  const db = new FakeD1(); await ensureGlobal(db);
  const lake = new FakeR2();
  await lake.put("config/stops_of_interest.json", JSON.stringify({ stops: ["631N", "632N", "633N"], sample_stops: ["631N", "632N", "633N"] }));
  // two ticks' worth of writes so dirty_days accumulates like the poller's
  const half = Math.floor(expected.arrivals.length / 2);
  for (const [i, slice] of [[0, half], [half, expected.arrivals.length]].entries()) {
    const b = new RowBatch();
    b.add("arrivals", expected.arrivals.slice(slice[0], slice[1]), "1234567S");
    if (i === 0) { b.add("eta_samples", expected.eta_samples, "1234567S"); b.add("dwells", expected.dwells, "1234567S"); b.add("segment_runs", expected.segment_runs, "1234567S"); b.add("snapshots", expected.snapshots); }
    await db.batch(batchStatements(db, b, now - 100 + i, new Set((await listDayTables(db)).map(t => t.name))).stmts);
  }
  return { db, lake, env: { DB: db, LAKE: lake } };
}

async function readDayFile(lake, key) {
  const bytes = lake.bytes(key);
  assert.ok(bytes, `${key} missing`);
  return typedRows(fromCsv(await gunzipText(bytes)), NUMERIC);
}

function sameRows(got, want, cols, label, key) {
  assert.equal(got.length, want.length, `${label}: ${got.length} vs ${want.length}`);
  const keyOf = r => key.map(c => r[c] ?? "").join("|");
  const g = new Map(got.map(r => [keyOf(r), r]));
  for (const w of want) {
    const r = g.get(keyOf(w));
    assert.ok(r, `${label}: missing ${keyOf(w)}`);
    for (const c of cols) {
      const a = r[c], b = w[c] === undefined ? null : w[c];
      if (typeof b === "number") assert.ok(Math.abs(a - b) <= 1e-6, `${label} ${keyOf(w)}.${c}: ${a} vs ${b}`);
      else assert.equal(a, b, `${label} ${keyOf(w)}.${c}`);
    }
  }
}

test("a compaction writes every day file with the deduped rows, the subsets, the manifest and the run record", async () => {
  const now = dayBounds(DAY)[1] - 3600;          // 23:00 that day: not final
  const { db, lake, env } = await seeded(now);
  assert.equal((await dirtyDays(db)).length, 5);
  const s = await compact(env, { now });
  assert.deepEqual(s.errors, []);
  assert.equal(s.pairs.length, 5);
  assert.ok(s.pairs.every(p => p.final === false && p.reason === "dirty"));
  const keys = [...lake.objects.keys()].sort();
  const nHolds = dedupeLast(expected.dwells, ["trip_key", "stop_id"]).filter(r => r.dwell_sec >= 150).length;
  assert.deepEqual(keys, ["arrivals/" + DAY + ".csv.gz", "arrivals_all/" + DAY + ".csv.gz", "config/stops_of_interest.json", "dwells/" + DAY + ".csv.gz", "dwells_all/" + DAY + ".csv.gz",
    "eta_samples/" + DAY + ".csv.gz", ...(nHolds ? ["holds/" + DAY + ".csv.gz"] : []), "manifest.json", "runs.json", "segment_runs/" + DAY + ".csv.gz", "snapshots/" + DAY + ".csv.gz"]);
  for (const [kind, t] of Object.entries(DAY_TABLES)) {
    const want = dedupeLast(expected[kind], t.key);
    sameRows(await readDayFile(lake, `${t.file}/${DAY}.csv.gz`), want, t.columns, t.file, t.key);
  }
  const stops = new Set(["631N", "632N", "633N"]);
  sameRows(await readDayFile(lake, `arrivals/${DAY}.csv.gz`), dedupeLast(expected.arrivals, ["trip_key", "stop_id"]).filter(r => stops.has(r.stop_id)), DAY_TABLES.arrivals.columns, "arrivals subset", ["trip_key", "stop_id"]);
  sameRows(await readDayFile(lake, `dwells/${DAY}.csv.gz`), dedupeLast(expected.dwells, ["trip_key", "stop_id"]).filter(r => stops.has(r.stop_id)), DAY_TABLES.dwells.columns, "dwells subset", ["trip_key", "stop_id"]);
  if (nHolds) { const holds = await readDayFile(lake, `holds/${DAY}.csv.gz`); assert.ok(holds.every(r => r.dwell_sec >= 150)); assert.equal(holds.length, nHolds); }
  else assert.equal(await lake.head(`holds/${DAY}.csv.gz`), null, "no dwell of 150 s in the corridor: no holds file");
  // the CSV form: header = the column list, integers without a point, no trailing junk
  const text = await gunzipText(lake.bytes(`snapshots/${DAY}.csv.gz`));
  assert.equal(text.split("\n")[0], DAY_TABLES.snapshots.columns.join(","));
  assert.match(text.split("\n")[1], /^1234567S,\d+,\d+,\d+,\d+,\d+$/);
  // metadata, manifest, runs, compactions, dirty cleared
  const head = await lake.head(`arrivals_all/${DAY}.csv.gz`);
  assert.equal(head.customMetadata.final, "0"); assert.equal(Number(head.customMetadata.rows), dedupeLast(expected.arrivals, ["trip_key", "stop_id"]).length);
  assert.equal(head.httpMetadata.contentType, "application/gzip");
  const manifest = JSON.parse(lake.text("manifest.json"));
  assert.equal(manifest.version, 1);
  assert.deepEqual(Object.keys(manifest.days[DAY]).sort(), ["arrivals", "arrivals_all", "dwells", "dwells_all", "eta_samples", ...(nHolds ? ["holds"] : []), "segment_runs", "snapshots"]);
  assert.equal(manifest.days[DAY].arrivals_all.final, false); assert.equal(manifest.days[DAY].arrivals_all.rewrites, 0);
  assert.equal(manifest.days[DAY].arrivals_all.etag, head.etag);
  const runs = JSON.parse(lake.text("runs.json"));
  assert.equal(runs.length, 1); assert.equal(runs[0].kind, "collect"); assert.equal(runs[0].source, "engine");
  assert.deepEqual(runs[0].feeds, ["1234567S"]);
  assert.equal(runs[0].arrivals, runs[0].per_feed.reduce((n, f) => n + f.arrivals, 0));
  assert.equal(runs[0].per_feed[0].feed, "1234567S"); assert.equal(runs[0].per_feed[0].polls, 41); assert.match(runs[0].iso, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}-0[45]:00$/);
  assert.deepEqual(await dirtyDays(db), []);
  assert.equal((await db.prepare("SELECT COUNT(*) n FROM compactions").first()).n, 5);
  // nothing dirty: the next run writes only runs.json and manifest.json
  const puts = lake.puts;
  const s2 = await compact(env, { now: now + 600 });
  assert.equal(s2.pairs.length, 0); assert.equal(lake.puts, puts + 2);
});

test("the final pass at 05:00 the next day marks the files final; a straggler re-opens the day and counts a rewrite", async () => {
  const now = dayBounds(DAY)[1] - 3600;
  const { db, lake, env } = await seeded(now);
  await compact(env, { now });
  const atFive = dayBounds(DAY)[1] + 5 * 3600 + 720;
  assert.equal(isFinalDue(DAY, atFive), true); assert.equal(isFinalDue(DAY, atFive - 721), false);
  const s = await compact(env, { now: atFive });
  assert.equal(s.pairs.length, 5); assert.ok(s.pairs.every(p => p.final && p.reason === "final"));
  const manifest = JSON.parse(lake.text("manifest.json"));
  assert.equal(manifest.days[DAY].arrivals_all.final, true); assert.equal(manifest.days[DAY].dwells_all.final, true); assert.equal(manifest.days[DAY].arrivals.final, true);
  assert.equal((await lake.head(`arrivals_all/${DAY}.csv.gz`)).customMetadata.final, "1");
  // final and clean: nothing more to do
  assert.equal((await compact(env, { now: atFive + 3600 })).pairs.length, 0);
  // a straggler arrival for that day written after the final pass
  const b = new RowBatch();
  b.add("arrivals", [{ ...expected.arrivals[0], trip_key: "20260908|late..N", stop_id: "640N" }], "1234567S");
  await db.batch(batchStatements(db, b, atFive + 4000, new Set([`arrivals_${DAY.replace(/-/g, "_")}`])).stmts);
  const s3 = await compact(env, { now: atFive + 7200 });
  assert.deepEqual(s3.pairs.map(p => [p.kind, p.reason, p.final]), [["arrivals", "dirty", true]]);
  const m3 = JSON.parse(lake.text("manifest.json"));
  assert.equal(m3.days[DAY].arrivals_all.rewrites, 1); assert.equal(m3.days[DAY].arrivals_all.rows, dedupeLast(expected.arrivals, ["trip_key", "stop_id"]).length + 1);
});

test("retention drops day tables past the window unless they are still dirty; the R2 files stay", async () => {
  const now = dayBounds(DAY)[1] + 46 * 86400;
  const { db, lake, env } = await seeded(now);
  const s = await compact(env, { now, retentionDays: 45 });
  // everything was dirty: compacted first (so the rows are in R2), then dropped in the same run
  assert.equal(s.pairs.length, 5); assert.equal(s.dropped.length, 5);
  assert.deepEqual(await listDayTables(db), []);
  // a dirty table past the window is kept until it has been written out
  const b = new RowBatch(); b.add("arrivals", [expected.arrivals[0]], "1234567S");
  await db.batch(batchStatements(db, b, now + 10).stmts);
  const s2 = await compact(env, { now: now + 3600, retentionDays: 45, maxPairs: 0 });
  assert.deepEqual(s2.dropped, []); assert.equal((await listDayTables(db)).length, 1);
  assert.ok(lake.objects.has(`arrivals_all/${DAY}.csv.gz`));
  const s3 = await compact(env, { now: now + 7200, retentionDays: 45 });
  assert.deepEqual([s3.pairs.length, s3.dropped.length], [1, 1], "written out, then dropped");
});

test("alerts become alerts/<day>.json.gz with the day-file row shape", async () => {
  const now = dayBounds(DAY)[1] - 3600;
  const { db, lake, env } = await seeded(now);
  const [start] = dayBounds(DAY);
  const row = { alert_id: "lmm:alert:9", alert_type: "Delays", planned: false, cause_category: "signal", created_at: start + 100, updated_at: null,
    active_start: start + 100, active_end: null, routes: ["6"], stops: ["631N"], header: "Signal problems at 68 St", description: "Expect delays",
    last_seen_ts: start + 5000, first_seen_ts: start + 120, row_hash: "x" };
  await db.batch([...alertStatements(db, [row]), db.prepare("INSERT INTO dirty_days (tbl, day, since_ts, last_ts, rows) VALUES ('alerts', ?1, ?2, ?2, 1)").bind(DAY, start + 5000)]);
  const s = await compact(env, { now });
  assert.ok(s.pairs.some(p => p.kind === "alerts"));
  const rows = JSON.parse(await gunzipText(lake.bytes(`alerts/${DAY}.json.gz`)));
  assert.equal(rows.length, 1);
  assert.deepEqual(Object.keys(rows[0]), ["alert_id", "alert_type", "planned", "cause_category", "created_at", "updated_at", "active_start", "active_end", "routes", "stops", "header", "description", "last_seen_ts"]);
  assert.equal(rows[0].planned, false); assert.deepEqual(rows[0].routes, ["6"]); assert.equal(rows[0].last_seen_ts, start + 5000);
  assert.equal(JSON.parse(lake.text("manifest.json")).days[DAY].alerts.rows, 1);
});

test("planPairs: dirty newest first, then due finals, capped; GzipCsv streams a valid gzip", async () => {
  const now = dayBounds("2026-10-10")[0] + 6 * 3600;
  const manifest = emptyManifest();
  manifest.days["2026-10-08"] = { arrivals_all: { final: true }, alerts: { final: false, rows: 2 } };
  const pairs = planPairs({
    dirty: [{ tbl: "arrivals", day: "2026-10-09", last_ts: 1 }, { tbl: "arrivals", day: "2026-10-10", last_ts: 2 }, { tbl: "dwells", day: "2026-10-09", last_ts: 3 }],
    tables: [{ kind: "arrivals", day: "2026-10-08" }, { kind: "dwells", day: "2026-10-08" }, { kind: "arrivals", day: "2026-10-09" }, { kind: "arrivals", day: "2026-10-10" }],
    manifest, now, maxPairs: 5,
  });
  assert.deepEqual(pairs.map(p => [p.kind, p.day, p.reason, p.final]), [
    ["arrivals", "2026-10-10", "dirty", false], ["arrivals", "2026-10-09", "dirty", true], ["dwells", "2026-10-09", "dirty", true],
    ["alerts", "2026-10-08", "final", true], ["dwells", "2026-10-08", "final", true],
  ]);
  assert.equal(planPairs({ dirty: [], tables: [], manifest, now, maxPairs: 1 }).length, 0);
  const w = new GzipCsv(["a", "n_vehicles"]);
  for (let i = 0; i < 20000; i++) { w.add({ a: `x${i}`, n_vehicles: i }); if (i % 5000 === 0) await w.flush(); }
  const bytes = await w.finish();
  assert.equal(bytes[0], 0x1f);
  const text = new TextDecoder().decode(await gunzipBytes(bytes));
  assert.equal(text.split("\n").length, 20002); assert.equal(text.split("\n")[1], "x0,0");
});

test("compactTable with no rows for a subset deletes a stale file rather than writing an empty one", async () => {
  const db = new FakeD1(); await ensureGlobal(db);
  const lake = new FakeR2();
  await lake.put(`holds/${DAY}.csv.gz`, "stale");
  const b = new RowBatch();
  b.add("dwells", [{ ...expected.dwells[0], dwell_sec: 10 }], "1234567S");
  await db.batch(batchStatements(db, b, 1).stmts);
  const files = await compactTable(db, lake, "dwells", DAY, { stops: new Set(["nowhere"]), now: 1 });
  assert.deepEqual(files.map(f => [f.prefix, f.rows, !!f.deleted]), [["dwells_all", 1, false], ["dwells", 0, true], ["holds", 0, true]]);
  assert.equal(await lake.head(`holds/${DAY}.csv.gz`), null);
});

test("dirty_days stays intact if writing manifest.json to R2 fails", async () => {
  const now = dayBounds(DAY)[1] - 3600;
  const { db, lake, env } = await seeded(now);
  const dirtyBefore = (await dirtyDays(db)).length;
  assert.equal(dirtyBefore, 5);
  const origPut = lake.put.bind(lake);
  lake.put = async (key, value, opts) => {
    if (key === "manifest.json") throw new Error("R2 manifest put failed");
    return origPut(key, value, opts);
  };
  await assert.rejects(() => compact(env, { now }), /R2 manifest put failed/);
  assert.equal((await dirtyDays(db)).length, dirtyBefore, "dirty_days must not be cleared before manifest.json succeeds");
  lake.put = origPut;
  await compact(env, { now: now + 60 });
  assert.equal((await dirtyDays(db)).length, 0, "dirty_days cleared once manifest.json succeeds");
});
