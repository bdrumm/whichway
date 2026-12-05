// Response helpers for the Worker: CORS on everything, JSON bodies, conditional GETs, R2 passthrough.

export const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "GET, HEAD, POST, OPTIONS",
  "access-control-allow-headers": "content-type, x-admin-key, authorization, if-none-match",
  "access-control-expose-headers": "etag, x-feed-ts, x-fetched-at, x-generated-ts, x-engine",
  "access-control-max-age": "86400",
};

export function withCors(resp, extra = {}) {
  const h = new Headers(resp.headers);
  for (const [k, v] of Object.entries(CORS)) h.set(k, v);
  for (const [k, v] of Object.entries(extra)) if (v != null) h.set(k, v);
  h.set("x-engine", "whichway");
  return new Response(resp.body, { status: resp.status, statusText: resp.statusText, headers: h });
}

export function json(status, body, headers = {}) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json; charset=utf-8", ...headers } });
}

export const preflight = () => new Response(null, { status: 204, headers: CORS });

/** A HEAD answer for a GET response: same headers, no body. */
export function headOf(resp) { return new Response(null, { status: resp.status, headers: resp.headers }); }

export function notModified(request, etag) {
  if (!etag) return false;
  const inm = request.headers.get("if-none-match");
  if (!inm) return false;
  return inm.split(",").map(s => s.trim()).some(s => s === etag || s === "*" || s.replace(/^W\//, "") === etag.replace(/^W\//, ""));
}

const CONTENT_TYPES = { ".json": "application/json; charset=utf-8", ".gz": "application/gzip", ".csv": "text/csv; charset=utf-8", ".zip": "application/zip", ".txt": "text/plain; charset=utf-8", ".pb": "application/x-protobuf" };
export function contentTypeFor(key) {
  const i = key.lastIndexOf(".");
  return (i >= 0 && CONTENT_TYPES[key.slice(i)]) || "application/octet-stream";
}

/** Serve an R2 object: ETag, conditional GET, the given cache-control, a HEAD without the body. */
export async function r2Response(bucket, key, request, { cacheControl = "public, max-age=300", contentType = null } = {}) {
  const head = request.method === "HEAD";
  const obj = head ? await bucket.head(key) : await bucket.get(key);
  if (!obj) return json(404, { error: "not found", key });
  const etag = obj.httpEtag || (obj.etag ? `"${obj.etag}"` : null);
  const headers = { etag, "cache-control": cacheControl, "content-type": contentType || (obj.httpMetadata && obj.httpMetadata.contentType) || contentTypeFor(key), "content-length": String(obj.size) };
  if (obj.customMetadata) { for (const [k, v] of Object.entries(obj.customMetadata)) headers[`x-meta-${k}`] = String(v); }
  if (obj.uploaded) headers["last-modified"] = new Date(obj.uploaded).toUTCString();
  if (notModified(request, etag)) return new Response(null, { status: 304, headers: { etag, "cache-control": cacheControl } });
  if (head) return new Response(null, { status: 200, headers });
  return new Response(obj.body, { status: 200, headers });
}

/** The admin key check: X-Admin-Key or a bearer token; a missing secret denies everything. */
export function isAdmin(request, env) {
  const key = env.ADMIN_KEY;
  if (!key) return false;
  const given = request.headers.get("x-admin-key") || (request.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
  return given.length > 0 && timingSafeEqual(given, key);
}

function timingSafeEqual(a, b) {
  if (a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}
