// Stand-ins for the Cloudflare bindings so the engine runs under node --test: D1 over node:sqlite, an R2 bucket in a
// Map, Durable Object storage with an alarm, and a scripted fetch.
import { DatabaseSync } from "node:sqlite";
import { createHash } from "node:crypto";

const bindable = v => (typeof v === "boolean" ? (v ? 1 : 0) : v === undefined ? null : v);

class FakeStatement {
  constructor(d1, sql, params) { this.d1 = d1; this.sql = sql; this.params = params; }
  bind(...params) { return new FakeStatement(this.d1, this.sql, params.map(bindable)); }
  _stmt() { return this.d1.db.prepare(this.sql); }
  async run() {
    this.d1.failIfAsked();
    this.d1.log.push(this.sql);
    const r = this._stmt().run(...this.params);
    this.d1.rowsWritten += Number(r.changes) || 0;
    return { success: true, results: [], meta: { changes: Number(r.changes), rows_written: Number(r.changes), rows_read: 0, duration: 0 } };
  }
  async all() {
    this.d1.failIfAsked();
    this.d1.log.push(this.sql);
    const rows = this._stmt().all(...this.params).map(r => ({ ...r }));
    this.d1.rowsRead += rows.length;
    return { success: true, results: rows, meta: { rows_read: rows.length, duration: 0 } };
  }
  async first(col) {
    this.d1.failIfAsked();
    this.d1.log.push(this.sql);
    const r = this._stmt().get(...this.params);
    if (!r) return null;
    return col === undefined ? { ...r } : r[col];
  }
  async raw() { const r = await this.all(); return r.results.map(o => Object.values(o)); }
}

export class FakeD1 {
  constructor(path = ":memory:") {
    this.db = new DatabaseSync(path);
    this.failNext = 0;          // make the next N calls throw, like an outage
    this.log = [];
    this.rowsWritten = 0; this.rowsRead = 0; this.batches = 0;
  }
  failIfAsked() { if (this.failNext > 0) { this.failNext -= 1; throw new Error("D1_ERROR: unavailable (fake)"); } }
  prepare(sql) { return new FakeStatement(this, sql, []); }
  async batch(stmts) {
    this.failIfAsked();
    this.batches += 1;
    this.db.exec("BEGIN");
    try { const out = []; for (const s of stmts) out.push(await s.run()); this.db.exec("COMMIT"); return out; }
    catch (e) { this.db.exec("ROLLBACK"); throw e; }
  }
  async exec(sql) { this.failIfAsked(); this.db.exec(sql); return { count: sql.split(";").filter(s => s.trim()).length, duration: 0 }; }
  tables() { return this.db.prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").all().map(r => r.name); }
}

async function toBytes(value) {
  if (value === null || value === undefined) return new Uint8Array();
  if (typeof value === "string") return new TextEncoder().encode(value);
  if (value instanceof Uint8Array) return new Uint8Array(value);
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  if (ArrayBuffer.isView(value)) return new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
  if (value instanceof Blob) return new Uint8Array(await value.arrayBuffer());
  if (typeof value.getReader === "function") return new Uint8Array(await new Response(value).arrayBuffer());
  throw new Error("FakeR2: unsupported body");
}

export class FakeR2 {
  constructor() { this.objects = new Map(); this.puts = 0; this.gets = 0; this.failNext = 0; }
  failIfAsked() { if (this.failNext > 0) { this.failNext -= 1; throw new Error("R2 unavailable (fake)"); } }
  _meta(o) { return { key: o.key, size: o.size, etag: o.etag, httpEtag: `"${o.etag}"`, uploaded: o.uploaded, customMetadata: { ...o.customMetadata }, httpMetadata: { ...o.httpMetadata },
                      writeHttpMetadata(h) { if (o.httpMetadata.contentType) h.set("content-type", o.httpMetadata.contentType); } }; }
  async put(key, value, opts = {}) {
    this.failIfAsked();
    const body = await toBytes(value);
    const etag = createHash("md5").update(body).digest("hex");
    const o = { key, body, size: body.length, etag, uploaded: new Date(), customMetadata: opts.customMetadata || {}, httpMetadata: opts.httpMetadata || {} };
    this.objects.set(key, o);
    this.puts += 1;
    return this._meta(o);
  }
  async get(key, opts = {}) {
    this.failIfAsked();
    this.gets += 1;
    const o = this.objects.get(key);
    if (!o) return null;
    if (opts.onlyIf && opts.onlyIf.etagMatches === o.etag) return { ...this._meta(o), body: null };
    const bytes = o.body;
    return {
      ...this._meta(o),
      body: new Blob([bytes]).stream(),
      bodyUsed: false,
      arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
      text: async () => new TextDecoder().decode(bytes),
      json: async () => JSON.parse(new TextDecoder().decode(bytes)),
    };
  }
  async head(key) { this.failIfAsked(); const o = this.objects.get(key); return o ? this._meta(o) : null; }
  async delete(keys) { this.failIfAsked(); for (const k of Array.isArray(keys) ? keys : [keys]) this.objects.delete(k); }
  async list({ prefix = "", cursor = null, limit = 1000, delimiter = null } = {}) {
    this.failIfAsked();
    const keys = [...this.objects.keys()].filter(k => k.startsWith(prefix)).sort();
    let start = cursor ? Number(cursor) : 0;
    const objects = [], delimitedPrefixes = new Set();
    let i = start;
    for (; i < keys.length && objects.length < limit; i++) {
      const k = keys[i];
      if (delimiter) {
        const rest = k.slice(prefix.length);
        const j = rest.indexOf(delimiter);
        if (j >= 0) { delimitedPrefixes.add(prefix + rest.slice(0, j + 1)); continue; }
      }
      objects.push(this._meta(this.objects.get(k)));
    }
    const truncated = i < keys.length;
    return { objects, truncated, cursor: truncated ? String(i) : undefined, delimitedPrefixes: [...delimitedPrefixes] };
  }
  text(key) { const o = this.objects.get(key); return o ? new TextDecoder().decode(o.body) : null; }
  bytes(key) { const o = this.objects.get(key); return o ? o.body : null; }
}

export class FakeStorage {
  constructor() { this.map = new Map(); this.alarm = null; this.puts = 0; this.deletes = 0; }
  async get(k) {
    if (Array.isArray(k)) { const m = new Map(); for (const x of k) if (this.map.has(x)) m.set(x, structuredClone(this.map.get(x))); return m; }
    return this.map.has(k) ? structuredClone(this.map.get(k)) : undefined;
  }
  async put(k, v) {
    if (typeof k === "object" && k !== null) { for (const [a, b] of Object.entries(k)) { this.map.set(a, structuredClone(b)); this.puts += 1; } }
    else { this.map.set(k, structuredClone(v)); this.puts += 1; }
  }
  async delete(k) {
    if (Array.isArray(k)) { let n = 0; for (const x of k) if (this.map.delete(x)) n += 1; this.deletes += n; return n; }
    const ok = this.map.delete(k); if (ok) this.deletes += 1; return ok;
  }
  async deleteAll() { this.map.clear(); this.alarm = null; }
  async list({ prefix = "", limit = null, reverse = false } = {}) {
    const m = new Map();
    let keys = [...this.map.keys()].filter(k => k.startsWith(prefix)).sort();
    if (reverse) keys = keys.reverse();
    for (const k of keys) { m.set(k, structuredClone(this.map.get(k))); if (limit && m.size >= limit) break; }
    return m;
  }
  async setAlarm(t) { this.alarm = t instanceof Date ? t.getTime() : Number(t); }
  async getAlarm() { return this.alarm; }
  async deleteAlarm() { this.alarm = null; }
  async sync() {}
  async transaction(fn) { return fn(this); }
}

export class FakeState {
  constructor(storage = new FakeStorage(), name = "main") {
    this.storage = storage;
    this.id = { toString: () => name, name };
    this.waited = [];
  }
  async blockConcurrencyWhile(fn) { return fn(); }
  waitUntil(p) { this.waited.push(p); }
}

/** A Durable Object namespace stand-in over one object instance. */
export function fakeNamespace(instance) {
  return {
    idFromName: name => ({ toString: () => name, name }),
    get: () => ({ fetch: (input, init) => instance.fetch(input instanceof Request ? input : new Request(input, init)) }),
  };
}

/**
 * A fetch stand-in: routes map a URL (or "default") to a Response, a {status, body, headers} literal, an Error to
 * throw, or a function (url, init, nthCall) returning one of those. Records every call in ``calls``.
 */
export function fakeFetch(routes = {}) {
  const calls = [];
  const fn = async (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    calls.push({ url, init });
    let h = routes[url] ?? routes.default;
    if (typeof h === "function") h = await h(url, init, calls.length);
    if (h === undefined || h === null) return new Response("not found (fake)", { status: 404 });
    if (h instanceof Error) throw h;
    if (h instanceof Response) return h.clone();
    const body = h.body instanceof Uint8Array || typeof h.body === "string" ? h.body : h.body === undefined ? null : JSON.stringify(h.body);
    return new Response(body, { status: h.status ?? 200, headers: h.headers || {} });
  };
  fn.calls = calls;
  fn.routes = routes;
  return fn;
}

export function fakeExecutionContext() {
  const waited = [];
  return { waitUntil: p => waited.push(p), passThroughOnException() {}, waited, async settle() { await Promise.allSettled(waited); } };
}
