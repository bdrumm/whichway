# whichway-engine

The data engine on Cloudflare: one Durable Object polls the eight MTA GTFS-RT feeds every 30 s for every stop of the
network, runs the same trackers as `mta_delay_insights.collect` (ported line for line, held to the Python by recorded
polls), writes the rows to D1, compacts them hourly into day files in the R2 bucket `whichway-lake` laid out exactly
like the git `data` branch (so `pipeline/build_site.py --data-dir <mirror>` and the lake read them unchanged), and
serves `live.json`, `alerts.json`, the feed bytes and per-station reads. The pandas batch stays on GitHub Actions and
reads the bucket through `pipeline/mirror.py`. Workers Paid; the design and rollout are in the plan the owner
approved on 2026-10-31 (`docs/` will carry the write-up once the parallel run is done).

Only public feed-derived rows live here: no trips, traces or rider notes (see `CLAUDE.md`).

## Layout

```
src/index.js        the Worker: routes, the edge cache, the cron → compactor
src/poller.js       the Durable Object: alarm loop, fetch → trackers → D1 batch → state → documents, health, admin
src/d1.js           per-day tables (DDL, json_each inserts, dirty marks, paging, retention, queries)
src/compactor.js    D1 → R2 day files, manifest.json, runs.json, the final pass, DROP past the window
src/live.js         live.json (boards from vendor/rt-client.js + the route_status / annotate_practical port)
src/assess.js       alerts.json (current_alerts + the delay-model assessment port)
src/api.js          /api/station and /api/line from D1
src/gtfs_rt.js      the hardened feed decoder → Python-identical frames;  src/trackers/  the tracker ports
src/alerts.js       the alerts frame port + the AlertBook;  src/csv.js  pandas-compatible CSV + gzip;  src/nydate.js
vendor/rt-client.js a byte copy of site/rt-client.js (npm run vendor)
migrations/         the global D1 tables;  scripts/  seed, smoke, fixture tools;  test/  node --test + fakes
```

## Routes

| Route | What | Cache |
|---|---|---|
| `GET /data/live.json` | boards for every featured line, rebuilt every poll (`source: "engine"`) | 5 s edge, ETag |
| `GET /data/alerts.json` | current alerts with the delay-model assessment, rebuilt every 2 min | 30 s |
| `GET /feeds/<key>` | the bytes the engine ingested last (`x-feed-ts`); MTA proxy when the object has none | 5 s |
| `GET /feeds/alerts.json` | the alerts document as fetched | 30 s |
| `GET /api/station/<stop_id>?hours=2` | arrivals, dwells, 24 h of holds, headways per route at any platform (D1) | 30 s |
| `GET /api/line/<route>_<N\|S>?minutes=60` | a line's recent trips stop by stop (D1) | 30 s |
| `GET /data/reports/<stop_id>.json`, `/data/models/<stop_id>.json` | the nightly all-stations output (R2) | 300 s, ETag |
| `GET /data/day/<table>/<day>.csv.gz`, `/data/alerts/<day>.json.gz` | the day files (R2); yesterday and earlier cacheable, today `no-store` | |
| `GET /data/manifest.json`, `/data/runs.json`, `/data/stations.json`, `/data/config/<f>`, `/data/context/<f>` | R2 passthrough | |
| `GET /v1/health` | poll age, per-feed status, D1 writes and outbox, last compaction, dirty days (200 or 503) | none |
| `POST /admin/{compact,tick,flush,reload-config,start,stop}`, `GET /admin/state` | with `X-Admin-Key` (the `ADMIN_KEY` secret) | |

Every answer carries `Access-Control-Allow-Origin: *`; HEAD and OPTIONS work everywhere.

## How a tick runs (`src/poller.js`)

1. The next alarm is set first (`now + 30 s`), so a failure never stops the loop; nothing throws out of `alarm()`.
2. The eight feeds are fetched at once (10 s timeout each), the alerts JSON every fourth tick; one `now` for all of
   them, as `Collector.poll_once` does.
3. Per feed: decode → `tripUpdatesFrame` / `vehiclePositionsFrame` → `ArrivalTracker.update` (every stop; ETA samples
   at the stops of interest) → `DwellTracker.update` (every stop) → `SegmentTracker.update` → one snapshot row.
4. One `DB.batch`: `CREATE TABLE IF NOT EXISTS` for a day not seen yet, one `INSERT OR REPLACE … SELECT … FROM
   json_each(?1)` per (table, day) touched, a `dirty_days` upsert each, a `polls` row; alerts rows only when new,
   changed, gone or untouched for 15 min. If D1 fails the batch waits gzipped in the object's storage (`outbox:`,
   ≤ 20) and the next tick writes it in the same transaction as its own rows.
5. Tracker state per feed is gzipped JSON in ≤ 100 KB chunks (`tr:<feed>:*`), the alert book under `ab:*`, the tick
   summary under `tick`; a new object over the same storage continues exactly (tested).
6. `live.json` is rebuilt in memory every tick, `alerts.json` every fourth; the raw feed bytes stay in memory.
7. Every hour: `client_schedule.json`, `client_lines.json`, `client_model.json`, `delay_model.json` from `SITE_BASE`
   and `config/stops_of_interest.json` + `site/live_model.json` from the bucket.

A feed whose timestamp has not moved for 4 ticks, or is older than 120 s, reads `stale` in health; collection goes on.

## D1

Day tables `<kind>_<YYYY_MM_DD>` (`arrivals`, `dwells`, `eta_samples`, `segment_runs`, `snapshots`) hold the day
file's columns plus `feed` and `ingested_ts`; the primary key is the day file's dedupe key (`ON CONFLICT REPLACE`),
`arrivals_*` and `dwells_*` carry a `(stop_id, ts)` index. The day is the New York date of the row's own timestamp
column (`pipeline/lib.py local_date`). Global tables (`migrations/0001_global.sql`): `alerts` (keyed on `alert_id`,
`active_start_key`; `first_seen_ts`, `last_seen_ts`, `row_hash`), `polls`, `dirty_days`, `compactions`. Retention is
`DROP TABLE` past 45 days (`RETENTION_DAYS`), never a per-row DELETE. Check `d1.rows_written_today` in health on the
first day: if index entries are billed as writes the schema stays, the cost estimate moves.

## The compactor (`src/compactor.js`)

Cron `7 * * * *` plus `12 9/10 * * *` (one of them is 05:12 New York; the code decides). For each dirty (kind, day),
newest first, at most 16 per run: page the table in key order (5 000 rows a page), stream CSV through gzip (header =
the column list, empty for null, integers without a point, RFC 4180 quoting) and put the object with
`customMetadata {rows, final, written_ts, kind}`:

```
arrivals  → arrivals_all/<day>.csv.gz  + arrivals/<day>.csv.gz (the stops of interest)
dwells    → dwells_all/<day>.csv.gz    + dwells/<day>.csv.gz (subset) + holds/<day>.csv.gz (dwell_sec ≥ 150 anywhere)
eta_samples/, segment_runs/, snapshots/;  alerts → alerts/<day>.json.gz (rows live during the day, last_seen_ts clamped)
```

A day is final from 05:00 New York the next day; a straggler row re-opens it (`rewrites` counts in `manifest.json`).
`runs.json` gets a `{kind: "collect", source: "engine", per_feed: [...]}` record per run, as the Action's collect
step wrote. `tests/test_engine_parity.py` shows these files equal `pipeline/lib.py`'s own writers on the fixtures.

## Setting up (once, on the Cloudflare account)

```
npx wrangler login
npx wrangler d1 create whichway-engine            # paste database_id into wrangler.toml
npx wrangler r2 bucket create whichway-lake
make engine-migrate                               # the global tables
npx wrangler secret put ADMIN_KEY
make engine-config engine-seed                    # config/stops_of_interest.json + the history (see scripts/)
make engine-deploy                                # tests, deploy, start the poller
make engine-health                                # poll age, per-feed status, D1 writes
```

Seeding: `make engine-export` (this Mac's store → day files), `make engine-seed-merge` (with the data branch),
`make engine-seed` (upload), `scripts/seed_d1.py data/engine-seed/merged --days 2 --max-bytes 1000000` (the last two days into D1: `/api/*` looks back 48 h at most, and a week would be ~3 M row writes). The parallel run:
`make engine-compare` nightly, `CRITERIA=1` for the cutover check.

## Tests

`npm test` (or `make engine-test`): the decoder, the tracker scenarios re-expressed from the Python tests, the
**parity fixtures** (`test/fixtures/parity/`, written by `python -m pipeline.record_polls`: polls as protobuf and
what the Python trackers emitted, compared row by row), New York dates across both DST edges, CSV/gzip, the alert
book, D1 over `node:sqlite`, the compactor's day files, the poller with fakes (restart mid-run, D1 outage → outbox,
alerts cadence, health), the router (CORS, HEAD, ETag/304, admin, cron), `live.json`/`alerts.json` against the
Python (`pipeline/record_live_fixture.py`), and `vendor/rt-client.js == site/rt-client.js`. Node 24 (node:sqlite).
`scripts/smoke.sh` curls a running Worker (`BASE=… ADMIN_KEY=…`).

## live.json and alerts.json

`src/live.js` (`buildLive`) and `src/assess.js` (`assessAlerts`) build the two documents the website reads from
`data/` every poll, from the feed bytes the engine already holds. They are ports of
`mta_delay_insights/realtime/status.py` (`build_live`, `route_status`, `annotate_practical`, `recent_holds`),
`pipeline/build_site.py` (`current_alerts`) and `mta_delay_insights/realtime/delay_service.py` (`assess_alerts`,
`feed_from_routes`, with `phases.phase_now` and `delay_lifecycle.extract_station` / `extract_direction`), over the
client boards in `vendor/rt-client.js` (a byte copy of `site/rt-client.js`) with `client_schedule.json` /
`client_lines.json` standing in for the static GTFS the Python has.

```js
import { buildLive } from "./src/live.js";
import { assessAlerts } from "./src/assess.js";

const live = buildLive({ feedsRaw, alertsDoc, schedule, lineSched, clientModel, now, holdsLastHour, liveModel, source: "engine" });
const alerts = assessAlerts(alertRows, { delayModel, live, now });
```

| input | what it is |
| --- | --- |
| `feedsRaw` | `{feedKey: Uint8Array}` of the FeedMessages, keys as `config.js` `FEED_KEYS`; an unparsable feed is skipped |
| `alertsDoc` | the MTA alerts JSON document (parsed); `alertsFrame` from `alerts.js` turns it into rows |
| `schedule`, `lineSched`, `clientModel` | `client_schedule.json`, `client_lines.json` (the file or its `lines` map), `client_model.json` from the batch |
| `now` | epoch seconds |
| `holdsLastHour` | the dwell rows of the last hour (`{stop_id, route_id, direction, dwell_sec, stopped_from_ts}`), an array or a synchronous accessor `now => rows`; `null` when the store is unavailable (await the D1 read before calling: `buildLive` is synchronous) |
| `liveModel` | optional: the batch's hourly model-backed snapshot (today's live.json shape) to merge the model-only fields from |
| `alertRows` | store-shaped alert rows (`alerts.js` `alertsFrame` + `AlertBook.storeRow`: `alert_id … last_seen_ts`), the last 24 h |
| `delayModel` | `delay_model.json`; without it `assessAlerts` returns the rows with no `assessment` |

The fixture under `test/fixtures/live/` (regenerated by `python -m pipeline.record_live_fixture`: the synthetic
corridor at four moments, with a signal episode and an injected hold, plus 72 hand-made `assess_alert` cases) pins
the ports to the Python: route status labels and gaps exact, lateness within 60 s (in practice exact on the
corridor), phases and statuses exact, probabilities within 1e-6.

### Keys of live.json

Every key the Python snapshot has is present, with the same shape. Where the value comes from:

| key | source |
| --- | --- |
| `generated_at` (ISO, New York local, as `datetime.now(NY_TZ).isoformat()`), `generated_ts`, `source` (`"engine"`), `feeds` (the keys passed, sorted) | the call |
| `trains_total`, `trains_scheduled_not_started`, `trains_matched`, `positions` | the feeds, through `lineBoard` for every line in `client_schedule.json` |
| `routes[]` (`route_id, direction, trains, scheduled_not_started, matched, median_lateness_sec, p90_lateness_sec, worst_practical_sec, median_practical_sec, n_practical, positions{n, holding, stalled, feed_optimistic, stalled_trains[], holding_trains[]}, sched_headway_sec, max_gap_sec, max_gap_ratio, max_gap_stop, max_gap_stop_name, max_gap_at_ts, bunching_share, unplanned_alerts, alert_headers[], status`), `summary` | `routeStatus` over the trains (`status.route_status`); the scheduled headway from `client_lines.json` |
| `alerts[]` (`alert_id, alert_type, cause_category, routes, header, active_start`, plus `planned: false`, which the Travel page reads) | the alerts document, the active unplanned delays |
| `stations[]` (`id, label, stop_id, station_name, direction, routes, status, arrivals[], per_route{}, effects[], model{}, upstream_now[], scenarios`) | `computeBoard` over the monitored platforms, in `propagation.forecast_station`'s shape; `arrivals[].model_eta_ts/eta_lo_ts/eta_hi_ts` are the client model's calibrated ETAs (`model_source: "client_model"`); `effects` carries the gap, wait and alert kinds; `scenarios` comes from the simulation |
| `simulation[]` (`route, direction, disturbed, scenarios{baseline, hold_persists?, clears_now?}` each `{route, direction, scenario, hold_extra_sec, hold_model, now, stops[], trains[], per_stop[], worst_gap, n_knock_on, knock_on_total_sec}`) | `predictBoard` for the lines the platforms and journeys use, in `simulate.simulate_routes`'s shape |
| `journeys[]` (`id, label, legs, options[], best, typical_total_sec, model, stringline`) | `planJourneys` for the options and the best, in `journey.plan_journey`'s shape; `typical_total_sec` and `model` only from `liveModel` (else `null` and `{fitted_at: null, n_samples: 0, coef: {}}`); `stringline` is `[]` |
| `route_choice[]` | `journey.compare_alternatives` over the journeys above |
| `track_changes[]` | the trains (`LiveTrain.as_dict`) |
| `incidents_developing[]` | the trains only: a stalled train, or one holding 5 min or more (the store-based "consecutive trains losing time between two stops" kind needs the last hour of matched arrivals) |
| `holds_last_hour` | `holdsLastHour`; `null` without it |
| `learned_model`, `leave_by` | only from `liveModel`; else `{ready: false}` and `[]` |
| `simulation_error` | always `null` |

Null guards the site needs on top of the ones it has: `journeys[].typical_total_sec` is `null` without a model
snapshot (the Plan page subtracts it from `best.total_sec`); `stations[].scenarios` is `null` when no simulated line
serves the platform and `effects` may be `[]`; `learned_model.ready` is `false`; `holds_last_hour` is `null`
without the store; `journeys[].model.fitted_at` is `null`; `routes[].sched_headway_sec` and every lateness field are
`null` on lines `client_schedule.json` does not carry (`6X`, `FS`, `GS`, `H`, `SI`, or every line while the batch
publishes empty `client_lines.json` entries and `run_sec: []`).

What the port reads differently from the Python, by design:

- A train is started when it has a position or the feed assigns it (`lineBoard`'s rule); the Python reads a
  schedule-matched trip that still lists every stop and is not due for a minute as not started, and everything else as
  started. The lateness is the trip's time at its last canonical stop less the canonical running times back to its
  next stop (`client_lines.json`), not the trip's own stop times; within 60 s unless the trip runs a different pattern.
- Holds, stalls and the position's lateness are judged only on lines in `client_schedule.json`; elsewhere the position
  is kept (`n_with_position`) but reads as neither. Stop names come from the exported lines, else the stop id.
- The scheduled headway at a stop counts every trip of the day whose last canonical stop is at or past it (a short turn
  starting mid-line would be counted at stops before its origin).
- `vendor/rt-client.js` keeps a module-level vehicle history (`observeVehicle`, one entry per trip seen, no expiry) that
  `lineBoard` feeds; in a long-lived isolate that is roughly 10k small entries a day until the isolate restarts.

### Keys of alerts.json

`{generated_at, generated_ts, alerts: [...], prewarnings: []}`: `alerts` is `current_alerts` (the rows whose effective
end falls within the look-back, active first, delays before planned before notices, newest first, at most 400, each
`alert_id, alert_type, planned, kind, cause_category, active_start, active_end, created_at, updated_at, routes,
header, active_now`) with an `assessment` on every active unplanned delay alert (`assess_alert`'s full dict: `phase,
active, interpretation, trajectory{excess_now_sec, peak_excess_sec, recovered_min, seen, local, bins}, status,
p_clear_15/30/60, expected_remaining_min, stale_score, text, …`). The phone reads only `alert_id`,
`assessment.{phase, active, interpretation, trajectory.*}` and `generated_at`; those are kept exactly.

The Worker has no store of schedule-matched arrivals, so no alert has a trajectory (`delay_service.alert_histories`)
and `prewarnings` is `[]`. The phase comes from `phase_now` on the boards' reading now alone (`feed_from_routes` over
`live.routes`): "in effect" when the alert's lines read 2 min or more over the scheduled spacing now, "waning" only
while a train is held on a line that otherwise reads normal, "starting" or "unconfirmed" by the alert's age when
nothing shows, and "stale" only once a notice has stood four hours with nothing in the feed; `trajectory.bins` is
always `[]`, `peak_excess_sec` is the reading now and `recovered_min` is `null`. Posting times in `text` are New York
time (the Python formats them in the host's zone). Numerics follow the Python: medians average the two middle values,
`expected_remaining_min` is the trapezoid over a one-minute grid, rounding is to even, and the by-cause phase rates
shrink toward all alerts with k = 10.
