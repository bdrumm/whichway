#!/usr/bin/env node
// Replay a parity fixture through the engine (poller trackers → D1 fake → compactor → R2 fake) and write the day
// files to a directory, so tests/test_engine_parity.py can read them with pandas next to pipeline/lib.py's own
// writers. Usage: node scripts/compact_fixture.mjs <case> <out_dir> [--sample-stops A,B]
import { readFileSync, mkdirSync, writeFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { FakeD1, FakeR2 } from "../test/fakes.mjs";
import { replay } from "../test/replay.mjs";
import { RowBatch, batchStatements, ensureGlobal, listDayTables } from "../src/d1.js";
import { compact } from "../src/compactor.js";
import { dayBounds, localDate } from "../src/nydate.js";

const [name, outDir, ...rest] = process.argv.slice(2);
if (!name || !outDir) { console.error("usage: compact_fixture.mjs <case> <out_dir> [--sample-stops A,B] [--stops-of-interest A,B]"); process.exit(2); }
const arg = flag => { const i = rest.indexOf(flag); return i >= 0 ? rest[i + 1] : null; };
const HERE = dirname(fileURLToPath(import.meta.url));
const doc = JSON.parse(readFileSync(join(HERE, "..", "test", "fixtures", "parity", name, "polls.json"), "utf8"));
if (arg("--sample-stops")) doc.options = { ...doc.options, sample_stops: arg("--sample-stops").split(",") };

const out = replay(doc);
const db = new FakeD1(); await ensureGlobal(db);
const lake = new FakeR2();
const stops = arg("--stops-of-interest") ? arg("--stops-of-interest").split(",") : doc.options.sample_stops;
if (stops) await lake.put("config/stops_of_interest.json", JSON.stringify({ stops, sample_stops: stops }));

// write the rows poll by poll, as the poller does (one batch per poll_ts)
const byPoll = new Map();
const add = (kind, rows) => { for (const r of rows) { const ts = r.poll_ts ?? r.fetched_at; if (!byPoll.has(ts)) byPoll.set(ts, new RowBatch()); byPoll.get(ts).add(kind, r, r.feed); } };
RowBatch.prototype.addOne = function (kind, row, feed) { this.add(kind, [row], feed); };
for (const kind of ["arrivals", "eta_samples", "dwells", "segment_runs", "snapshots"]) for (const r of out[kind]) { const ts = r.poll_ts ?? r.fetched_at; if (!byPoll.has(ts)) byPoll.set(ts, new RowBatch()); byPoll.get(ts).add(kind, [r], r.feed); }
for (const r of out.flush) { const ts = Math.max(...byPoll.keys()) + 60; if (!byPoll.has(ts)) byPoll.set(ts, new RowBatch()); byPoll.get(ts).add("arrivals", [r], r.feed); }
const known = new Set();
for (const ts of [...byPoll.keys()].sort((a, b) => a - b)) {
  const { stmts, created } = batchStatements(db, byPoll.get(ts), ts, known);
  await db.batch(stmts); created.forEach(c => known.add(c));
}
const last = Math.max(...byPoll.keys());
const summary = await compact({ DB: db, LAKE: lake }, { now: dayBounds(localDate(last))[1] + 6 * 3600 });   // the final pass
mkdirSync(outDir, { recursive: true });
for (const [key, o] of lake.objects) { mkdirSync(join(outDir, dirname(key)), { recursive: true }); writeFileSync(join(outDir, key), o.body); }
writeFileSync(join(outDir, "_summary.json"), JSON.stringify({ case: name, pairs: summary.pairs, written: summary.written, errors: summary.errors, tables: (await listDayTables(db)).map(t => t.name), emitted: Object.fromEntries(Object.entries(out).map(([k, v]) => [k, v.length])) }, null, 1));
console.log(`${name}: ${summary.pairs.length} pairs → ${lake.objects.size} objects in ${outDir}`);
