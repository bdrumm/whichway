// Replay a parity fixture's polls through the ports, as the Python trackers were run by pipeline/record_polls.py.
import { parseFeed, tripUpdatesFrame, vehiclePositionsFrame, nTrips } from "../src/gtfs_rt.js";
import { ArrivalTracker } from "../src/trackers/arrivals.js";
import { DwellTracker, SegmentTracker } from "../src/trackers/dwells.js";

export function replay(doc) {
  const opts = doc.options || {};
  const trackers = new Map();
  const out = { arrivals: [], eta_samples: [], dwells: [], segment_runs: [], snapshots: [], flush: [] };
  let last = -Infinity;
  for (const p of doc.polls) {
    const ts = Number(p.ts);
    last = Math.max(last, ts);
    if (!trackers.has(p.feed)) {
      trackers.set(p.feed, {
        at: new ArrivalTracker({ stopsOfInterest: opts.stops_of_interest, pollIntervalSec: opts.poll_interval_sec ?? 30, sampleStops: opts.sample_stops ?? null }),
        dt: new DwellTracker({ stopsOfInterest: opts.stops_of_interest }),
        st: new SegmentTracker(),
      });
    }
    const { at, dt, st } = trackers.get(p.feed);
    const feed = parseFeed(Buffer.from(p.pb, "base64"));
    const tu = tripUpdatesFrame(feed, p.feed, ts);
    const vp = vehiclePositionsFrame(feed, p.feed, ts);
    const arr = at.update(tu, ts);
    for (const r of arr) out.arrivals.push({ poll_ts: ts, feed: p.feed, ...r });
    for (const r of at.takeSamples()) out.eta_samples.push({ poll_ts: ts, feed: p.feed, ...r });
    for (const r of dt.update(vp, ts)) out.dwells.push({ poll_ts: ts, feed: p.feed, ...r });
    for (const r of st.update(vp, ts)) out.segment_runs.push({ poll_ts: ts, feed: p.feed, ...r });
    out.snapshots.push({ feed: p.feed, fetched_at: ts, feed_ts: feed.timestamp, n_trip_updates: nTrips(tu), n_vehicles: vp.length, n_arrivals_emitted: arr.length });
  }
  for (const [feed, { at }] of trackers) for (const r of at.flush(last + 60)) out.flush.push({ feed, ...r });
  return out;
}

/** The day-file view of emitted rows: deduped on the kind's key, the last emission winning (lib._save_daily). */
export function dedupeLast(rows, key) {
  const m = new Map();
  for (const r of rows) m.set(key.map(k => r[k]).join("|"), r);
  return [...m.values()];
}
