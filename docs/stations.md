# Every platform, once a night

The hourly build analyses the eleven featured platforms of `pipeline/targets.json`. The nightly all-stations job
(`.github/workflows/stations.yml`, `pipeline/stations.py`) runs the same analysis for every directional platform of
the subway (992 in the current schedule, 989 with a route that serves them) and publishes the results next to the
engine's day files in the R2 bucket, where the site and the apps read them on demand:

```
reports/<stop_id>.json    analysis/engine.py::analyze_station's report + the stop's dwell profile and hold summary
models/<stop_id>.json     realtime/propagation.py::fit_model (ETA calibration, lateness carry, gap persistence, alert effect)
stations.json             the catalog: every platform with its routes, complex, featured id, severity, verdict, generated_at
```

The site addresses any platform as `#/station/<stop_id>` (`site/stations.js` resolves the id: a featured target id keeps
its hourly report next to the site, a stop id loads the nightly one from `index.json`'s `reports_base`, the engine's
`/data/reports/` under `api_base`, and the catalog from `stations_catalog`), and the home page's "Every platform"
picker lists the catalog grouped by line with a name search. The report page renders both kinds through the same
code, with a banner ("All-stations report, nightly, generated …") on the nightly ones.

## What one platform gets

Per platform the job builds the same `AnalysisRequest` as the hourly build, with the GTFS parent id as the station
and the platform's routes:

* **Window and baseline** split the available coverage in half (the most recent half, at least a day, is the window;
  below 36 hours the report describes the window only), as `pipeline/build_site.py::_windows` does.
* **Bootstrap iterations** 500 (`--bootstrap`; the featured eleven keep 2000 in the hourly build): the comparisons'
  confidence intervals are a little wider, the verdicts the same.
* **Rider share** (`route_share_of_entries`) is one over the platforms serving the direction at the station complex,
  clamped to [0.2, 1.0]: 1.0 at a single-line station, 0.5 at 4 Av-9 St (F/G and R platforms), 0.2 at Times Sq. The
  complex comes from `context/stations.csv.gz`; without it the GTFS parent stands in (share 1.0). The featured eleven
  keep their configured 0.5 in the hourly build.
* **Ridership** by complex from `context/ridership_profile_complex.csv.gz`, written by
  `python -m pipeline.context --ridership-all` (Socrata hourly ridership for every complex, 60 days, `$group`ed
  server-side and paged; needs `SOCRATA_APP_TOKEN`); the rider impact is the placeholder 1,000 entries/hour without it.
* **Coverage**: whole days whose `arrivals_all` file has at least 50,000 rows, the collect runs' per-feed polling
  intervals from `runs.json` (the engine's hourly compactions log the same), the backfilled days, and
  `pipeline.mirror`'s intervals when that module is present. Nothing known means a continuous collector.
* **Upstream context**: six stops before the platform on each route and the route's origin terminal are loaded into the
  shard store, so the upstream, gap-inheritance, terminal and merge lenses and the model's lateness carry work exactly
  as for the featured platforms.
* **Dwell profile** (`analysis/dwell.py`) and **hold summary** (`analysis/holds.py`, holds of the last 30 days, each
  platform summarised on its own so the summary's top-25 cap cannot drop it) are embedded in the report under
  `dwell` and `holds`.

Each report also carries `id`, `label`, `station_name`, `routes`, `direction`, `status`, `arrival_count`,
`generated_at`, `source: "nightly"`, `shard`, `bootstrap_iterations` and `route_share_of_entries`. A platform without
arrivals gets a stub with `status: "insufficient_data"`; an analysis that raised gets `status: "error"` and the message.

## Sharding

The workflow is a matrix of ten shards, one per route group of the realtime feeds (`SHARDS` in `pipeline/stations.py`):

| shard | routes | platforms (schedule of 2026-10-31) |
|---|---|---|
| 123 | 1 2 3 | 178 |
| 456 | 4 5 6 6X | 130 |
| 7S | 7 7X GS | 46 |
| ace | A C E H FS | 157 |
| bdfm | B D F FX M | 128 |
| g | G | 42 |
| jz | J Z | 58 |
| l | L | 48 |
| nqrw | N Q R W | 160 |
| si | SI | 42 |

A platform belongs to the group of its **primary route**: the route with the most scheduled stop events there over the
seven service dates from the job's service date (so a weekday-only route like the B or the W still counts when the
job runs on a Saturday). Routes with fewer than ten scheduled stop events per day at the platform are ignored; a
platform with no qualifying route (the unused 7 express stops `711N`/`713N`, the Rockaway Park loop end `H01S`) is left
out. 148 platforms are served by routes of two groups (the D at 4 Av-9 St, the M on the J/Z's Williamsburg stretch);
each is analysed once, by its primary route's shard, with all of its routes.

Per shard the job:

1. restores the R2 mirror from the Actions cache (`mirror sync --days 45`) and the schedule version covering the
   service date (`pipeline.gtfs ensure`);
2. builds a **shard store** (a `Store` on a temporary SQLite file) from the `arrivals_all/` and `dwells_all/` day files
   (`dwells/` when there is no `dwells_all/`), read one day at a time and filtered to the shard's platforms, upstream
   stops and terminals, plus 45 days of alerts;
3. computes the dwell profile and the per-platform hold summaries once, then analyses the platforms in a
   `multiprocessing` pool (`--jobs 4`; each worker opens the store file and the schedule for itself);
4. writes `reports/`, `models/` and `summary_<shard>.json` (per platform: id, name, status, severity, verdict,
   arrival_count, seconds) and pushes the first two to the bucket; the summary is a workflow artifact.

The `catalog` job downloads the summaries and folds them into `stations.json`: every platform of the schedule, with
the latest summary's status, severity and verdict (`"missing"` when no shard reported it), and the featured target id
for the eleven hourly platforms. A failed shard keeps its platforms in the catalog as missing; the picker still lists
them.

## Knobs

| where | knob | default | effect |
|---|---|---|---|
| CLI / workflow input | `--bootstrap` | 500 | bootstrap iterations per comparison |
| CLI / workflow input | `--days` | 45 | day files of `arrivals_all` and `dwells_all` loaded |
| CLI | `--jobs` | 4 | pool size (Actions runners have 4 cores) |
| CLI | `--limit N` | – | only the first N platforms of the shard (local runs) |
| CLI | `--now ISO` | now | analyse as of a given time (replays, tests) |
| CLI | `--store PATH` | temp file | keep the shard store |
| `stations.py` | `MIN_EVENTS_PER_DAY` | 10 | a route below this at a platform does not serve it |
| `stations.py` | `SHARD_DAYS` | 7 | service dates the primary route is decided over |
| `stations.py` | `UPSTREAM_STOPS` | 6 | upstream stops per route in the shard store |
| `stations.py` | `HOLD_DAYS` | 30 | the hold summary's window |
| `stations.py` | `FULL_DAY_ROWS` | 50,000 | an `arrivals_all` day this big counts as fully covered |
| `stations.py` | `MODEL_LOOKBACK_DAYS` | 21 | `fit_model`'s history |
| `stations.py` | `SHARE_MIN`, `SHARE_MAX` | 0.2, 1.0 | the rider share clamp |
| workflow | `shard` input | all | one shard, or all ten |

## Budget

From the plan: the worst shard at about 21 minutes with four workers, the whole nightly 30–45 minutes across the
matrix, about 2,000 R2 PUTs and about 110 MB of reports per night; the mirror (about 700 MB warm) comes from the
Actions cache, a cold restore costs 2–3 minutes. The matrix runs the shards in parallel, so the wall time is the
slowest shard plus the context and catalog jobs.

Measured (2026-10-31, an 18-core Mac): the synthetic 28-platform corridor (nine days, both directions, 500
bootstraps) takes 2.2 s per platform with four workers (20 s wall for the shard, 1.7 s per platform and 49 s wall with
one worker); eight L platforms on the real data branch (21 days, 71 k arrivals in the shard store, 129 polling
intervals) take 5.3 s per platform with four workers, 25 s wall including the store build. At that rate the largest
shard (123, 178 platforms) is about four minutes of analysis plus the store build, well inside the plan's budget;
the summary's `seconds_per_platform` records each night's figure. `tests/test_stations.py` runs six platforms with
200 bootstraps and two workers.

The job writes nothing the apps must have: the hourly build, `live.json`, the featured reports and the client tables
are unchanged. What the apps gain without a release is `holds.by_stop` for every stop (`reports/<stop_id>.json`
carries the platform's entry) and a propagation model per platform.

## Running one shard locally

```
make gtfs                                        # data/gtfs_subway.zip
make mirror                                      # data/cloud, the R2 mirror (or point --data-dir at data-branch)
.venv/bin/python -m pipeline.stations run --data-dir data/cloud --gtfs data/gtfs_subway.zip --shard l --out /tmp/stations-l --jobs 4 --limit 5
.venv/bin/python -m pipeline.stations catalog --summaries /tmp/stations-l/summary_l.json --gtfs data/gtfs_subway.zip --out /tmp/stations-l/stations.json
```

`--limit 5` analyses the first five platforms of the shard (sorted by stop id) and is the quick way to check a change
end to end; `--now 2026-10-08T12:00` replays a past night against the history the mirror has for it. To see a nightly
report in the site, serve the output next to the built site and point the page at it:
`index.json`'s `api_base` (or `?data=` for everything) is where `#/station/<stop_id>` fetches `reports/<stop_id>.json`
and `stations_catalog` is where the picker reads `stations.json`.

## Notes for the analysis code

* `StaticGTFS.find_stations` matches an exact id *and* every station whose name contains the query, and
  `engine.resolve_target` takes the first match: twenty parent ids of the current schedule collide this way (`125`,
  59 St-Columbus Circle, resolves to "125 St" first). `pipeline/stations.py` wraps the schedule in `_ExactStations`,
  whose `find_stations` answers an exact parent id with that station only; the report's `target.stop_id` is checked
  against the platform after the analysis.
* `analysis/holds.py::hold_summary` selects no columns (`a[[]]`) when the alerts it is given hold no unplanned delay
  alert; the job hands it `None` in that case.
* A terminal platform has no upstream stops: the upstream, gap-inheritance and merge lenses are skipped there, as
  the report's caveats say.
