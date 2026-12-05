# The data engine on Cloudflare — what moved, how it runs, how to cut over

Decided 2026-10-31. Until now the data came from three gatherers that never agreed: an hourly GitHub Action that
polled for 50 minutes then spent an hour building the site (so it ran every ~5 h), this Mac's launchd server (the
only continuous 30-s poller, but a laptop), and the git `data` branch as the record. From here on:

| Piece | Before | After |
|---|---|---|
| Collection | the Action (50 min/run) + the Mac | `engine/` on Cloudflare: one Durable Object, every 30 s, every stop |
| The store | the Mac's SQLite, the `data` branch | D1 per-day tables (45 days) + the R2 bucket `whichway-lake` (the day files, forever) |
| `live.json`, `alerts.json` | written by the Action's run, hours old | built by the engine every poll, served from the Worker |
| The batch (reports, models, site) | the Action, reading the `data` branch | the Action, reading a mirror of the bucket (`pipeline/mirror.py`); ~15 min hourly |
| The website | `bdrumm.github.io/whichway` | GitHub Pages at `data.trywhichway.com` (github.io 301s there, shipped apps keep working) |
| Stations | the 11 featured platforms | every platform, nightly (`pipeline/stations.py`), served from R2 through the Worker |
| Static GTFS | `make gtfs` downloads whatever MTA serves today | `pipeline/gtfs.py` keeps versions and picks the one whose calendar covers the service date |

Private data never enters this: trips, traces and rider notes stay in `data/trips/` and the private data repository
(`CLAUDE.md`).

## The contract: the bucket is the data branch

Keys in `whichway-lake` mirror the branch layout byte for byte (`arrivals_all/<day>.csv.gz`, `arrivals/`, `dwells/`,
`dwells_all/`, `holds/`, `eta_samples/`, `segment_runs/`, `snapshots/`, `alerts/<day>.json.gz`, `runs.json`,
`manifest.json`, `config/stops_of_interest.json`, and the batch's `context/`, `gtfs/`, `reports/`, `models/`,
`stations.json`, `forecast_eval/`). Day bucketing is the New York date of each row's own timestamp column; the
engine rewrites today's files hourly and finalises a day at 05:12 NY the next morning (`engine/README.md`).

## Rollout

| Phase | Work | Done when |
|---|---|---|
| 0 | Cloudflare account on Workers Paid; `npx wrangler d1 create whichway-engine` (id into `engine/wrangler.toml`), `npx wrangler r2 bucket create whichway-lake`, `make engine-migrate`, `npx wrangler secret put ADMIN_KEY`; GitHub secrets `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `SOCRATA_APP_TOKEN`, vars `R2_BUCKET`, `WHICHWAY_API_BASE` | the bucket and the database exist |
| 1 | `make engine-config engine-export engine-seed-merge engine-seed` (the history into the bucket), `engine/scripts/seed_d1.py data/engine-seed/merged --days 2 --max-bytes 1000000` then its `run.sh`, `make engine-deploy`; the Action and the Mac unchanged; `make engine-compare` nightly | 7 days meeting the cutover criteria below |
| 2 | the hourly workflow reads the mirror (`.github/workflows/pipeline.yml` as rewritten): collect/backfill/live_publish retired, the `data` branch frozen | 3 days of builds matching the branch build, then 24 runs under 20 min with `live.json` from the Worker |
| 3 | the domain: Porkbun `CNAME data → bdrumm.github.io`, `cname:` in the publish step, `gh api -X PUT repos/bdrumm/whichway/pages -f cname=data.trywhichway.com`, HTTPS enforced | `curl -I https://data.trywhichway.com/data/index.json` 200; `https://bdrumm.github.io/whichway/data/index.json` 301; a TestFlight build loads boards |
| 4 | `.github/workflows/stations.yml` nightly; the site's station picker | nightly < 2 h, ≥ 95 % of reports `ok`, five random `#/station/<stop_id>` pages |
| 5 | this Mac: `make mirror` into `data/cloud`, the lake's `cloud` source; optional nameservers → Cloudflare for `api.trywhichway.com`; `client_schedule.feeds` → `/feeds/<key>` | `make lake` shows cloud days |

### Cutover criteria (phase 1 → 2), from `pipeline/compare_sources.py --criteria`

- polls ≥ 2 800 per feed per day (a 30-s cadence with a 3 % loss allowance)
- `arrivals_all` rows within 3 % of this Mac's store per day
- at shared (trip_key, stop_id) keys: ≥ 99 % of `arrival_ts` within 30 s, median |Δ| ≤ 5 s
- dwells within 5 %, holds ≥ 95 % overlap
- yesterday final in `manifest.json` by 05:30 NY
- `/v1/health` poll age < 90 s for 99.5 % of minutes; `d1.rows_written_today` on budget (~1.25 M/day)

## Day to day

- `make engine-health` — poll age, per-feed status (`ok`, `stale`, `error`), D1 writes and outbox, the last compaction
  and the dirty days. A 503 means the poller has not ticked in 90 s: `curl -X POST -H "x-admin-key: …" …/admin/start`
  (the hourly cron does this too; a health request also re-arms the alarm).
- `make engine-tail` — the Worker's logs (one line per compaction run).
- `make engine-compare` — the comparison report appended to `docs/engine_compare.md`.
- `make engine-smoke` — every route once.
- D1 outage: rows wait in the object's outbox (≤ 20 ticks) and go in with the next successful tick; longer than that
  and the tick's rows are lost (the Mac keeps polling until two weeks after cutover).
- A code deploy restarts the object: the trackers resume from storage; the first `live.json` is 30 s away.

## Rollback

The Action's collect/backfill steps stay in git history and the `data` branch is frozen, not deleted: reverting
`.github/workflows/pipeline.yml` restores the old pipeline within an hour. Shipped apps read `bdrumm.github.io`,
which keeps serving (301 to the domain, or directly if the CNAME is removed).

## Known follow-ups

- `runs.json` has two writers, the engine's compactor every hour and the Action's steps. `pipeline.mirror push`
  merges with the bucket's copy before uploading it, so neither drops the other's records.
- The transition backfill (`workflow_dispatch` with `backfill: true`) writes archive rows into `arrivals_all/` and
  pushes them. Use it only for days before the engine's first day. If the engine later re-opens a day it covers, it
  rewrites that file from D1 and the archive rows on it go.
- `forecast_eval/` was written by the Action's collect step, which is retired. Nothing writes it now, so the
  forecast-accuracy figures stop at the cutover until the engine or the build scores its own projections.
- `client_lines.json` has empty line entries and `client_schedule.json` has `run_sec: []` for every line in today's
  published build, so neither the Python nor the engine can judge lateness or holds by running time on the live
  boards (`matched: 0`). A batch-side export defect to fix before relying on the engine's lateness fields.

- `live.json` from the engine is boards-only; the model-backed fields (`typical_total_sec`, `leave_by`, the learned
  model) merge from `site/live_model.json` when the batch publishes it, else the site shows them blank (null guards in
  `site/app.js`). Decide at phase 2 whether the hourly merge is enough.
- Alert trajectories and pre-warnings need the arrivals history the Worker does not hold; `alerts.json` carries
  `prewarnings: []` and phases from the current reading (`engine/README.md`).
- `segments.json` values look implausible (20–30 s medians for 600–700 m): unrelated, check after phase 2.
- D1 billing of index writes and `DROP TABLE` decides whether the per-day schema holds its cost estimate; read
  `rows_written_today` on day one.
