// vendor/rt-client.js is a byte copy of site/rt-client.js (npm run vendor); the boards the engine serves must be
// the ones the site computes.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));

test("vendor/rt-client.js equals site/rt-client.js", { skip: !existsSync(join(HERE, "..", "..", "site", "rt-client.js")) && "site/ not checked out" }, () => {
  const a = readFileSync(join(HERE, "..", "vendor", "rt-client.js"));
  const b = readFileSync(join(HERE, "..", "..", "site", "rt-client.js"));
  assert.ok(a.equals(b), "run `npm run vendor` in engine/ after changing site/rt-client.js");
});
