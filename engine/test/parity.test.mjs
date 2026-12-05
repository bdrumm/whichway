// The JavaScript ports against the Python collector on the same polls: engine/test/fixtures/parity/<case>/ holds
// the polls (base64 protobuf) and what ArrivalTracker/DwellTracker/SegmentTracker emitted; pipeline/record_polls.py
// regenerates them. Rows are compared exactly (numbers to 1e-6), in emission order.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync, existsSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { replay } from "./replay.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "parity");

const norm = v => (v === undefined ? null : v);

function same(a, b, path) {
  if (typeof a === "number" && typeof b === "number") { assert.ok(Math.abs(a - b) <= 1e-6, `${path}: ${a} vs ${b}`); return; }
  assert.deepEqual(norm(a), norm(b), path);
}

function compareRows(got, want, table) {
  assert.equal(got.length, want.length, `${table}: ${got.length} rows, Python emitted ${want.length}\n${JSON.stringify(got.slice(0, 3))}\n${JSON.stringify(want.slice(0, 3))}`);
  want.forEach((w, i) => {
    const g = got[i];
    for (const k of Object.keys(w)) same(g[k], w[k], `${table}[${i}].${k}`);
  });
}

const cases = existsSync(ROOT) ? readdirSync(ROOT).filter(d => existsSync(join(ROOT, d, "expected.json"))) : [];

test("parity fixtures are present (run `python -m pipeline.record_polls`)", () => { assert.ok(cases.length > 0); });

for (const name of cases) {
  test(`parity: ${name} emits what the Python trackers emitted`, () => {
    const doc = JSON.parse(readFileSync(join(ROOT, name, "polls.json"), "utf8"));
    const want = JSON.parse(readFileSync(join(ROOT, name, "expected.json"), "utf8"));
    const got = replay(doc);
    for (const table of ["arrivals", "eta_samples", "dwells", "segment_runs", "snapshots", "flush"]) compareRows(got[table], want[table], `${name}/${table}`);
  });
}
