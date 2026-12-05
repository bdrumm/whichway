import { test } from "node:test";
import assert from "node:assert/strict";
import { localDate, dayBounds, serviceDay, nextDay, localHour, isoLocal } from "../src/nydate.js";
import { toCsv, fromCsv, typedRows, formatCell, gzipText, gunzipText } from "../src/csv.js";
import { alertsFrame, classifyCause, alertKind, AlertBook, alertKey } from "../src/alerts.js";
import { ARRIVAL_COLUMNS } from "../src/config.js";

test("New York dates across both 2026 DST edges, with day bounds and the service day", () => {
  assert.equal(localDate(1791495854), "2026-10-08");                 // 17:44 EDT
  assert.equal(localDate(1791432000), "2026-10-08"); assert.equal(localDate(1791431999), "2026-10-07");
  // DST ends 2026-11-01 02:00 EDT → 01:00 EST; midnight that day is 04:00 UTC, the next midnight 05:00 UTC
  const [s, e] = dayBounds("2026-11-01");
  assert.equal(s, Date.UTC(2026, 10, 1, 4) / 1000); assert.equal(e, Date.UTC(2026, 10, 2, 5) / 1000);
  assert.equal(e - s, 25 * 3600, "the day DST ends has 25 hours");
  assert.equal(localDate(s - 1), "2026-10-31"); assert.equal(localDate(e - 1), "2026-11-01"); assert.equal(localDate(e), "2026-11-02");
  // DST begins 2026-03-08: 23 hours
  const [s2, e2] = dayBounds("2026-03-08");
  assert.equal(e2 - s2, 23 * 3600);
  assert.equal(nextDay("2026-10-31"), "2026-11-01"); assert.equal(nextDay("2026-12-31"), "2027-01-01");
  assert.equal(serviceDay(s + 2 * 3600), "2026-10-31", "02:00 still belongs to yesterday's service");
  assert.equal(serviceDay(s + 3 * 3600), "2026-11-01");
  assert.equal(localHour(1791495854), 17);
  // fractional-second rounding overflow carries cleanly into whole seconds (even across midnight)
  assert.equal(isoLocal(1791495854.9996), "2026-10-08T17:44:15.000-04:00");
  assert.equal(isoLocal(1791431999.9996), "2026-10-08T00:00:00.000-04:00");
  assert.equal(isoLocal(1791495854.9994), "2026-10-08T17:44:14.999-04:00");
});

test("CSV matches pandas' conventions and round-trips through gzip", async () => {
  const rows = [
    { trip_key: "20261031|a..N", stop_id: "A31N", arrival_ts: 1791495854.5, n_predictions: 3, confidence: 1, train_id: null, sched_track: "4", header: 'say "hi", now' },
    { trip_key: "x|y", stop_id: "", arrival_ts: 1791495900, n_predictions: 1, confidence: 0.6, train_id: "06 1300 PEL/BBR" },
  ];
  const cols = ["trip_key", "stop_id", "arrival_ts", "n_predictions", "confidence", "train_id", "sched_track", "header"];
  const text = toCsv(rows, cols);
  assert.equal(text.split("\n")[0], cols.join(","));
  assert.equal(text.split("\n")[1], '20261031|a..N,A31N,1791495854.5,3,1,,4,"say ""hi"", now"');
  assert.equal(text.split("\n")[2], "x|y,,1791495900,1,0.6,06 1300 PEL/BBR,,");
  assert.ok(text.endsWith("\n"));
  const back = typedRows(fromCsv(text), ["arrival_ts", "n_predictions", "confidence"]);
  assert.equal(back[0].header, 'say "hi", now'); assert.equal(back[0].arrival_ts, 1791495854.5); assert.equal(back[0].train_id, null);
  assert.equal(back[1].n_predictions, 1); assert.equal(back[1].sched_track, null);
  assert.equal(formatCell(true, "planned"), "True"); assert.equal(formatCell(["A", "C"], "routes"), '"[""A"",""C""]"');
  const gz = await gzipText(text);
  assert.equal(gz[0], 0x1f); assert.equal(await gunzipText(gz), text);
  assert.equal(ARRIVAL_COLUMNS.length, 18);
});

test("alerts: the Mercury fields, one row per active period, routes and stops sorted, the cause tags", () => {
  const doc = { entity: [
    { id: "lmm:alert:1", alert: { active_period: [{ start: 1700000000, end: 1700003600 }, { start: "1700010000" }],
      informed_entity: [{ route_id: "F" }, { route_id: "A" }, { stop_id: "A41", route_id: "A" }],
      header_text: { translation: [{ text: "Hola", language: "es" }, { text: "Signal problems at Jay St", language: "en" }] },
      description_text: { translation: [{ text: "Expect delays" }] },
      "transit_realtime.mercury_alert": { created_at: 1699999000, updated_at: "1700000500", alert_type: "Delays" } } },
    { id: "lmm:alert:2", alert: { header_text: { translation: [{ text: "Planned work: buses replace trains" }] },
      "transit_realtime.mercury_alert": { alert_type: "Planned - Part Suspended" } } },
    { id: "nope" },
  ] };
  const rows = alertsFrame(doc);
  assert.equal(rows.length, 3);
  assert.deepEqual(rows[0].routes, ["A", "F"]); assert.deepEqual(rows[0].stops, ["A41"]);
  assert.equal(rows[0].header, "Signal problems at Jay St"); assert.equal(rows[0].description, "Expect delays");
  assert.equal(rows[0].cause_category, "signal"); assert.equal(rows[0].planned, false);
  assert.equal(rows[0].created_at, 1699999000); assert.equal(rows[0].updated_at, 1700000500);
  assert.equal(rows[0].active_start, 1700000000); assert.equal(rows[0].active_end, 1700003600);
  assert.equal(rows[1].active_start, 1700010000); assert.equal(rows[1].active_end, null);
  assert.equal(rows[2].planned, true); assert.equal(rows[2].active_start, null); assert.equal(rows[2].cause_category, "planned_work");
  assert.equal(classifyCause("A person on the track at 14 St"), "person_on_track");
  assert.equal(classifyCause("NYPD activity"), "police");
  assert.equal(classifyCause("Train with mechanical problems"), "rolling_stock");
  assert.equal(classifyCause("Switch problems"), "switch");
  assert.equal(classifyCause("nothing here"), "unknown");
  assert.equal(alertKind("Station Notice"), "notice"); assert.equal(alertKind("Delays"), "delay"); assert.equal(alertKind("Weekend Service Change"), "planned");
  // the book: first seen, changed, gone, touched
  const book = new AlertBook();
  let r = book.ingest(rows.slice(0, 2), 1000);
  assert.deepEqual(r.new.length, 2);
  r = book.ingest([{ ...rows[0], header: "Signal problems at Jay St (updated)" }], 1120);
  assert.deepEqual([r.new, r.changed.length, r.gone.length], [[], 1, 1]);
  assert.equal(book.storeRow(alertKey(rows[0])).last_seen_ts, 1120);
  assert.equal(book.storeRow(alertKey(rows[1])).last_seen_ts, 1000);
  assert.equal(book.recent(1200, 100).length, 1);
  const copy = AlertBook.fromState(JSON.parse(JSON.stringify(book.toState())));
  assert.equal(copy.entries.size, 2);
  copy.prune(1120 + 90000, 86400);
  assert.equal(copy.entries.size, 1);
});
