// CSV the way pandas writes and reads the day files (pipeline/lib.py _save_daily): the column list as the header,
// empty for null, integers without a decimal point, RFC 4180 quoting only where needed, "\n" line endings; gzip
// through the platform's CompressionStream (Workers and Node alike).

import { INT_COLUMNS } from "./config.js";

const NEEDS_QUOTE = /[",\r\n]/;

export function formatCell(v, col) {
  if (v === null || v === undefined) return "";
  if (typeof v === "number") {
    if (Number.isNaN(v)) return "";
    if (INT_COLUMNS.has(col)) return String(Math.trunc(v));
    return String(v);
  }
  if (typeof v === "boolean") return v ? "True" : "False";
  const s = typeof v === "string" ? v : JSON.stringify(v);
  return NEEDS_QUOTE.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

/** Rows (objects) to CSV text with exactly ``columns`` in order. */
export function toCsv(rows, columns) {
  const lines = [columns.join(",")];
  for (const r of rows) lines.push(columns.map(c => formatCell(r[c], c)).join(","));
  return lines.join("\n") + "\n";
}

/** A small RFC 4180 reader (tests and the compactor's merge of an existing day file): rows as objects of strings,
 *  "" for an empty cell. */
export function fromCsv(text) {
  const rows = [];
  let i = 0, field = "", record = [], inQuotes = false;
  const n = text.length;
  const pushField = () => { record.push(field); field = ""; };
  const pushRecord = () => { if (record.length > 1 || record[0] !== "") rows.push(record); record = []; };
  while (i < n) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') { if (text[i + 1] === '"') { field += '"'; i += 2; continue; } inQuotes = false; i++; continue; }
      field += ch; i++; continue;
    }
    if (ch === '"') { inQuotes = true; i++; continue; }
    if (ch === ",") { pushField(); i++; continue; }
    if (ch === "\r") { i++; continue; }
    if (ch === "\n") { pushField(); pushRecord(); i++; continue; }
    field += ch; i++;
  }
  if (field !== "" || record.length) { pushField(); pushRecord(); }
  if (!rows.length) return { columns: [], rows: [] };
  const columns = rows[0];
  return { columns, rows: rows.slice(1).map(r => Object.fromEntries(columns.map((c, k) => [c, r[k] ?? ""]))) };
}

/** Typed rows back from a CSV read: numbers for numeric columns, null for empty cells. */
export function typedRows(parsed, numericColumns) {
  const num = new Set(numericColumns);
  return parsed.rows.map(r => {
    const o = {};
    for (const c of parsed.columns) {
      const v = r[c];
      if (v === "") o[c] = null;
      else if (num.has(c)) { const x = Number(v); o[c] = Number.isNaN(x) ? v : x; }
      else o[c] = v;
    }
    return o;
  });
}

async function pipe(bytes, stream) {
  const out = new Blob([bytes]).stream().pipeThrough(stream);
  return new Uint8Array(await new Response(out).arrayBuffer());
}

export const gzipBytes = bytes => pipe(bytes, new CompressionStream("gzip"));
export const gunzipBytes = bytes => pipe(bytes, new DecompressionStream("gzip"));
export const gzipText = async text => gzipBytes(new TextEncoder().encode(text));
export const gunzipText = async bytes => new TextDecoder().decode(await gunzipBytes(bytes));
