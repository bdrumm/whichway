// Station report routing. The featured platforms (pipeline/targets.json) keep their target ids and their reports next
// to the site (data/reports/<id>.json); every other platform is addressed by its GTFS stop id (#/station/<stop_id>)
// and served from the API's nightly reports (pipeline/stations.py writes reports/<stop_id>.json and stations.json,
// the catalog). Pure functions: tests/test_stations.py runs them in node.
export const STOP_ID = /^[A-Z0-9]+[NS]$/;

const slash = u => (u && !u.endsWith("/") ? u + "/" : u);
export function apiBase(idx) { return idx && idx.api_base ? slash(String(idx.api_base)) : null; }
// index.json names the engine's endpoints next to api_base (client_export.api_endpoints: reports_base, stations_catalog);
// with only the origin known, the Worker's layout (/data/reports/<id>.json, /data/stations.json) is assumed.
export function reportsBase(idx, data) {
  if (idx && idx.reports_base) return slash(String(idx.reports_base));
  const api = apiBase(idx);
  return api ? `${api}data/reports/` : `${data}reports/`;
}
export function catalogUrl(idx, data = null) {
  if (!idx) return null;
  if (idx.stations_catalog) return idx.stations_catalog;
  const api = apiBase(idx);
  if (api) return `${api}data/stations.json`;
  return data != null ? `${slash(String(data))}stations.json` : null;
}

// {kind: "featured", meta, reportUrl} for a target id; {kind: "nightly", stopId, reportUrl, catalogUrl} for a stop id;
// null for anything else. Nightly reports come from the API when index.json names one, else from the data directory.
export function resolveStation(idx, id, data) {
  const featured = ((idx && idx.targets) || []).find(t => t.id === id);
  if (featured) return { kind: "featured", id, meta: featured, reportUrl: `${data}reports/${id}.json`, catalogUrl: catalogUrl(idx, data) };
  if (!STOP_ID.test(id || "")) return null;
  return { kind: "nightly", id, stopId: id, reportUrl: `${reportsBase(idx, data)}${id}.json`, catalogUrl: catalogUrl(idx, data) };
}

export const dirText = d => (d === "N" ? "northbound" : "southbound");

// The catalog entry in the shape the report page reads for a featured target.
export function catalogMeta(cat, stopId) {
  const s = ((cat && cat.stations) || []).find(x => x.stop_id === stopId);
  if (!s) return null;
  const routes = s.routes || [];
  return { id: s.stop_id, stop_id: s.stop_id, station: s.parent, station_name: s.name, direction: s.direction, routes,
    label: `${s.name}, ${dirText(s.direction)} ${routes.join("/")}`, status: s.status, severity: s.severity, verdict: s.verdict,
    featured: s.featured || null, generated_at: s.generated_at || null, shard: s.shard || null, primary: s.primary || routes[0] || null };
}

const ORDER = ["1", "2", "3", "4", "5", "6", "6X", "7", "7X", "A", "C", "E", "B", "D", "F", "FX", "M", "G", "J", "Z", "L", "N", "Q", "R", "W", "GS", "FS", "H", "SI"];
const routeRank = r => { const i = ORDER.indexOf(r); return i < 0 ? ORDER.length + (r || "").charCodeAt(0) : i; };
const byName = (a, b) => (a.name || "").localeCompare(b.name || "") || (a.direction || "").localeCompare(b.direction || "");

// [{route, items}] by primary route in subway order, items by station name then direction.
export function groupByLine(stations) {
  const groups = new Map();
  for (const s of stations || []) {
    const r = s.primary || (s.routes || [])[0] || "?";
    if (!groups.has(r)) groups.set(r, []);
    groups.get(r).push(s);
  }
  return [...groups.entries()].sort((a, b) => routeRank(a[0]) - routeRank(b[0])).map(([route, items]) => ({ route, items: items.slice().sort(byName) }));
}

// A line id (one or two characters: "L", "6X") lists that line's platforms; longer text matches station names and stop ids.
export function searchStations(stations, q, limit = 40) {
  const s = (q || "").trim().toLowerCase();
  const all = stations || [];
  if (!s) return all.slice().sort(byName).slice(0, limit);
  const onRoute = all.filter(x => (x.routes || []).some(r => r.toLowerCase() === s)).sort(byName);
  if (s.length <= 2) return onRoute.slice(0, limit);
  const named = all.filter(x => !onRoute.includes(x) && `${x.name || ""} ${x.stop_id || ""}`.toLowerCase().includes(s)).sort(byName);
  return onRoute.concat(named).slice(0, limit);
}
