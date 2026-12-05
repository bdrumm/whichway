// A port of mta_delay_insights/sources/alerts.py alerts_frame (the MTA JSON alerts feed with the Mercury extension,
// one row per alert × active period, the cause tagging) and an AlertBook that remembers when each alert was first
// and last seen so D1 is written only on a change, not on every fetch.

import { ALERT_COLUMNS } from "./config.js";

export const MERCURY_KEY = "transit_realtime.mercury_alert";

// Ordered: first match wins, so more specific patterns go first (alerts.py CAUSE_PATTERNS, verbatim).
export const CAUSE_PATTERNS = [
  ["person_on_track", /person (on|struck|in) the (track|roadbed)|unauthorized person|someone (on|struck by) (the )?(track|train)|struck by a train/],
  ["police", /\bnypd\b|police (activity|investigation)|criminal|assault|unruly|disruptive/],
  ["medical", /\bems\b|medical|sick (customer|passenger)|injured/],
  ["fire_smoke", /\bfire\b|smoke|\bfdny\b/],
  ["signal", /signal(s|ling)? (problem|malfunction|failure|trouble|issue|work|maintenance)|signal(s)?\b/],
  ["switch", /switch (problem|trouble|malfunction|failure)/],
  ["track", /rail condition|track (condition|problem|fire|maintenance|work|replacement|inspection|defect)|broken rail|switch/],
  ["rolling_stock", /mechanical (problem|issue)|door (problem|issue)|brakes?|disabled train|train with mechanical|(removed|moved) a train|train (car|from service)|train that (had|has|needed)|in need of cleaning/],
  ["power", /power (problem|loss|outage)|third rail|electrical|con ?ed(ison)?/],
  ["obstruction", /debris|obstruction|object on the track|tree/],
  ["water_weather", /flood|water condition|\bweather\b|\bsnow\b|\bice\b|\bheat\b|\bstorm\b|\bwind\b|hurricane|lightning/],
  ["crowding_dwell", /crowd|overcrowd|customer volume|holding (the )?doors|door holding|heavy ridership/],
  ["crew", /crew (availability|shortage)|operator availability|staffing/],
  ["reduced_service", /runs every \d+ minutes|reduced service|fewer trains/],
  ["planned_work", /planned work|scheduled maintenance|capital work|construction|track work|station work|maintenance/],
  ["investigation", /investigation/],
];

const PLANNED_TYPE_PREFIX = ["planned", "weekend service", "buses replace trains", "no midday service", "no weekend service", "special schedule"];
const NOTICE_TYPES = ["boarding change", "station notice", "extra service", "elevator", "escalator", "accessibility", "service reminder", "shuttle bus"];

/** 'planned' (advance service change), 'notice' (informational), or 'delay' (unplanned condition). */
export function alertKind(alertType, header = "") {
  const at = (alertType || "").toLowerCase();
  if (PLANNED_TYPE_PREFIX.some(p => at.startsWith(p)) || /planned work|scheduled maintenance/.test((header || "").toLowerCase())) return "planned";
  if (NOTICE_TYPES.some(p => at.startsWith(p))) return "notice";
  return "delay";
}

export function classifyCause(text) {
  const t = (text || "").toLowerCase();
  for (const [cat, re] of CAUSE_PATTERNS) if (re.test(t)) return cat;
  return "unknown";
}

export const isPlanned = (alertType, header = "") => alertKind(alertType, header) === "planned";

function text(field, lang = "en") {
  if (!field) return "";
  const trs = field.translation || [];
  for (const tr of trs) if (tr.language === lang) return tr.text || "";
  return trs.length ? trs[0].text || "" : "";
}

function f(v) {
  if (v === null || v === undefined) return null;
  const x = typeof v === "number" ? v : Number(v);
  return Number.isFinite(x) ? x : null;
}

const sortedUnique = xs => [...new Set(xs)].sort();

/** The alerts document → rows with ALERT_COLUMNS minus last_seen_ts (alerts_frame). */
export function alertsFrame(doc) {
  const rows = [];
  for (const ent of doc.entity || []) {
    const a = ent.alert;
    if (!a) continue;
    const merc = a[MERCURY_KEY] || {};
    const header = text(a.header_text);
    const desc = text(a.description_text);
    const alertType = merc.alert_type ?? null;
    const informed = a.informed_entity || [];
    const routes = sortedUnique(informed.map(ie => ie.route_id).filter(Boolean));
    const stops = sortedUnique(informed.map(ie => ie.stop_id).filter(Boolean));
    const periods = a.active_period && a.active_period.length ? a.active_period : [{}];
    for (const p of periods) {
      rows.push({
        alert_id: ent.id ?? null, alert_type: alertType, planned: isPlanned(alertType, header),
        cause_category: classifyCause(header + " " + desc),
        created_at: f(merc.created_at), updated_at: f(merc.updated_at),
        active_start: f(p.start), active_end: f(p.end),
        routes, stops, header, description: desc,
      });
    }
  }
  return rows;
}

export const alertKey = r => `${r.alert_id}|${r.active_start == null ? "" : r.active_start}`;

const rowHash = r => JSON.stringify([r.alert_type, r.planned, r.cause_category, r.created_at, r.updated_at, r.active_end, r.routes, r.stops, r.header, r.description]);

/** What the engine knows about every alert it has seen: first/last seen, whether it changed, when it left the feed. */
export class AlertBook {
  constructor() { this.entries = new Map(); }   // key -> {row, first_seen_ts, last_seen_ts, hash, gone_ts}

  /** Ingest one fetch; returns the keys that are new, changed, gone (left the feed) and touched (seen again). */
  ingest(rows, now) {
    const seen = new Set();
    const out = { new: [], changed: [], gone: [], touched: [] };
    for (const r of rows) {
      const k = alertKey(r);
      seen.add(k);
      const h = rowHash(r);
      const e = this.entries.get(k);
      if (!e || e.gone_ts != null) {
        this.entries.set(k, { row: r, first_seen_ts: e ? e.first_seen_ts : now, last_seen_ts: now, hash: h, gone_ts: null });
        out.new.push(k);
      } else {
        e.last_seen_ts = now;
        if (e.hash !== h) { e.row = r; e.hash = h; out.changed.push(k); } else out.touched.push(k);
      }
    }
    for (const [k, e] of this.entries) {
      if (!seen.has(k) && e.gone_ts == null) { e.gone_ts = now; out.gone.push(k); }
    }
    return out;
  }

  /** The store's shape (ALERT_COLUMNS) for a key. */
  storeRow(k) {
    const e = this.entries.get(k);
    if (!e) return null;
    const r = { ...e.row, last_seen_ts: e.last_seen_ts };
    const o = {};
    for (const c of ALERT_COLUMNS) o[c] = r[c] === undefined ? null : r[c];
    return o;
  }

  /** Rows seen within ``lookbackSec`` of now (gone or not), newest first seen last. */
  recent(now, lookbackSec) {
    const out = [];
    for (const k of this.entries.keys()) { const e = this.entries.get(k); if (now - e.last_seen_ts <= lookbackSec) out.push(this.storeRow(k)); }
    return out;
  }

  /** Forget alerts gone for longer than ``keepSec``. */
  prune(now, keepSec) {
    for (const [k, e] of this.entries) if (e.gone_ts != null && now - e.gone_ts > keepSec) this.entries.delete(k);
  }

  toState() { return { entries: [...this.entries] }; }
  static fromState(s) { const b = new AlertBook(); for (const [k, v] of (s && s.entries) || []) b.entries.set(k, v); return b; }
}
