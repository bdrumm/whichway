// New York calendar dates, as pipeline/lib.py local_date (America/New_York, DST-safe through Intl).

const fmt = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

function parts(ts) {
  const out = {};
  for (const p of fmt.formatToParts(new Date(ts * 1000))) if (p.type !== "literal") out[p.type] = p.value;
  return out;
}

/** "YYYY-MM-DD" in New York for an epoch-seconds timestamp. */
export function localDate(ts) {
  const p = parts(ts);
  return `${p.year}-${p.month}-${p.day}`;
}

const boundsCache = new Map();

/** [start, end) epoch seconds of a New York calendar day "YYYY-MM-DD" (the end is the next day's start). */
export function dayBounds(day) {
  if (boundsCache.has(day)) return boundsCache.get(day);
  const [y, m, d] = day.split("-").map(Number);
  // midnight New York is 04:00 or 05:00 UTC; probe both and keep the one that is the day's first second
  let start = Date.UTC(y, m - 1, d, 5) / 1000;
  if (localDate(start - 3600) === day) start -= 3600;
  const next = new Date(Date.UTC(y, m - 1, d + 1));
  const nextDay = `${next.getUTCFullYear()}-${String(next.getUTCMonth() + 1).padStart(2, "0")}-${String(next.getUTCDate()).padStart(2, "0")}`;
  let end = Date.UTC(y, m - 1, d + 1, 5) / 1000;
  if (localDate(end - 3600) === nextDay) end -= 3600;
  const b = [start, end];
  boundsCache.set(day, b);
  return b;
}

/** The service day a moment belongs to: trains after midnight still run yesterday's timetable until 03:00. */
export const serviceDay = ts => localDate(ts - 3 * 3600);

/** The day after "YYYY-MM-DD". */
export function nextDay(day) {
  const [y, m, d] = day.split("-").map(Number);
  const n = new Date(Date.UTC(y, m - 1, d + 1));
  return `${n.getUTCFullYear()}-${String(n.getUTCMonth() + 1).padStart(2, "0")}-${String(n.getUTCDate()).padStart(2, "0")}`;
}

/** New York wall-clock hour (0-23) of a timestamp. */
export const localHour = ts => Number(parts(ts).hour) % 24;

/** New York local ISO time with the UTC offset, as Python's datetime.now(NY_TZ).isoformat() (milliseconds). */
export function isoLocal(ts) {
  let whole = Math.floor(ts);
  let ms = Math.round((ts - whole) * 1000);
  if (ms >= 1000) { whole += 1; ms = 0; }
  const p = parts(whole);
  const hour = Number(p.hour) % 24;
  const wall = Date.UTC(Number(p.year), Number(p.month) - 1, Number(p.day), hour, Number(p.minute), Number(p.second)) / 1000;
  const off = Math.round((wall - whole) / 60);
  const a = Math.abs(off);
  const hh = String(hour).padStart(2, "0");
  return `${p.year}-${p.month}-${p.day}T${hh}:${p.minute}:${p.second}.${String(ms).padStart(3, "0")}${off < 0 ? "-" : "+"}${String(Math.floor(a / 60)).padStart(2, "0")}:${String(a % 60).padStart(2, "0")}`;
}
