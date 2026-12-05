# Local development on a Mac: the Python environment, site data, the local server and the iOS app.
#   make venv site-synthetic serve   # offline preview data on http://localhost:8000, then open Xcode
#   make site serve                  # the full build from the collected history, like the pipeline
PY ?= python3
VENV ?= .venv
PIP := $(VENV)/bin/pip
PYTHON := $(VENV)/bin/python
SITE ?= _site
PORT ?= 8000

.PHONY: help local venv gtfs site-synthetic site data-branch map-dev serve serve-agent model test relay-test relay-deploy relay-health ios ios-build ios-test ios-ipa ios-testflight ios-organizer ios-fixtures ios-seed lake lake-status lake-nightly lake-sql features-lake model-lake benchmark-lake research-overnight bundle bundle-gate bundle-publish nightly doctor replay mirror r2-status

help:
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{ printf "  %-16s %s\n", $$1, $$2 }'

local: ## Everything for a Mac in one go: env, offline data, Xcode config, local server, open Xcode (--real via the script)
	scripts/local_setup.sh

venv: ## Python environment with the package and the dev tools
	test -x $(PYTHON) || $(PY) -m venv $(VENV)
	$(PIP) install -q -U pip && $(PIP) install -q -e ".[dev,lake]"

gtfs: ## The MTA static schedule: every published version cached in data/gtfs/, the one whose calendar covers today selected (data/gtfs_subway.zip links to it)
	$(PYTHON) -m pipeline.gtfs ensure --cache data/gtfs --link data/gtfs_subway.zip
data/gtfs_subway.zip: gtfs

mirror: ## The R2 bucket's current windows (the engine's day files) brought down to data/cloud; credentials in .local/r2.env (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET)
	@set -a; test -f .local/r2.env && . ./.local/r2.env; set +a; $(PYTHON) -m pipeline.mirror sync --dest data/cloud --prune

r2-status: ## What the bucket and data/cloud hold, by table and day
	@set -a; test -f .local/r2.env && . ./.local/r2.env; set +a; $(PYTHON) -m pipeline.mirror status --dest data/cloud

site-synthetic: ## Offline preview site with recorded feeds and a synthetic history (no network needed)
	$(PYTHON) -m pipeline.build_site --synthetic --out $(SITE)

data-branch: ## The collected history (the repository's data branch) as a worktree in ./data-branch
	test -d data-branch || (git fetch origin data && git worktree add data-branch origin/data)

site: gtfs data-branch ## Full site build from the collected history: engine tables, models, geometry (takes minutes)
	$(PYTHON) -m pipeline.build_site --data-dir data-branch --out $(SITE)

model: gtfs data-branch ## Train the arrival model on the archive + collected history with weather, alerts and day patterns (writes data/arrival.joblib)
	$(PYTHON) -m pipeline.train_model --data-dir data-branch --db data/mta.sqlite --out data --skip-ablation --max-iter 1500 --max-leaf-nodes 255 --min-samples-leaf 200

LAKE_DAYS ?= 365
LAKE_FETCH ?= 30
lake: gtfs ## Pull what the gatherers collected into the local lake (data/lake): the data branch, the subwaydata.nyc archive back LAKE_DAYS days (LAKE_FETCH a run), this Mac's store
	$(PYTHON) -m pipeline.lake sync --lake data/lake --db data/mta.sqlite --archive-days $(LAKE_DAYS) --max-fetch $(LAKE_FETCH)

lake-status: ## Coverage of the lake by table, source and day
	$(PYTHON) -m pipeline.lake status --days 14

lake-sql: ## A DuckDB query over the lake (Q='select source, count(*) from arrivals group by 1')
	$(PYTHON) -m pipeline.lake sql "$(Q)"

lake-nightly: ## Install a launchd agent that runs `make lake` every night at 03:20 (remove with scripts/lake_agent.sh remove)
	scripts/lake_agent.sh install

features-lake: gtfs ## Build float32 partitioned DuckDB features from data/lake into data/lake/features (dense k=1..25, multi-pick GTFS)
	$(PYTHON) -m pipeline.features_duckdb --lake data/lake --gtfs-cache data/gtfs --out data/lake/features --max-k 25 --sample $(or $(SAMPLE),0.12) $(if $(START),--start $(START)) $(if $(END),--end $(END))

model-lake: gtfs ## Train the arrival model from the lake (multi-pick GTFS, DuckDB features, XGBoost/LightGBM, Val CQR, Stage 2 fusion, Tier 2 distilled client GBDT)
	$(PYTHON) -m pipeline.train_model --lake data/lake --gtfs-cache data/gtfs $(if $(wildcard data/lake/features/day=*),--features-dir data/lake/features,--use-duckdb) --out data/models_lake $(if $(START),--start $(START)) $(if $(END),--end $(END)) $(if $(TEST_FROM),--test-from $(TEST_FROM)) --val-days $(or $(VAL_DAYS),14) --gap-hours 4 --backend $(or $(BACKEND),auto) --final-cap $(or $(FINAL_CAP),25000000) --distill-out data/models_lake/client_gbdt.json.gz --fusion --skip-ablation --max-iter $(or $(MAX_ITER),1200) --learning-rate $(or $(LR),0.06) --max-leaf-nodes 255 --min-samples-leaf 100 $(if $(JOBS),--jobs $(JOBS))

benchmark-lake: gtfs ## Run the leak-free 3-track arrival benchmark against data/lake/features
	$(PYTHON) -m pipeline.benchmark --features-dir data/lake/features --out data/models_lake/benchmark --backend $(or $(BACKEND),auto) --val-days $(or $(VAL_DAYS),14) --distill $(if $(wildcard data/bundle/client_model.json),--client-model data/bundle/client_model.json)

research-overnight: gtfs ## Run Phase 3B M5 Ultra 64-core GPU R&D suite (Physics GBDT, MLX TrackGraphNet, Survival Hazard, Bimodal Transfer Sim, Mondrian CQR/ACI, Distillation)
	$(PYTHON) -m research.run_overnight --lake data/lake --gtfs-cache data/gtfs --out data/research_overnight --full

bundle: gtfs ## Build the model bundle the site and the app take from this Mac (data/bundle): multi-pick GTFS client tables, delay model, arrival card, optional compact GBDT
	$(PYTHON) -m pipeline.bundle build --lake data/lake --gtfs-cache data/gtfs --out data/bundle

bundle-gate: ## Run the model bundle release gate (privacy, route count, bands, hold bounds, regression vs models-branch)
	$(PYTHON) -m pipeline.bundle gate --bundle data/bundle $(if $(wildcard models-branch/model_manifest.json),--prev models-branch)

bundle-publish: ## Push data/bundle to the models branch (enforces release gate); the hourly site build installs it
	$(PYTHON) -m pipeline.bundle publish --bundle data/bundle $(if $(wildcard models-branch/model_manifest.json),--prev models-branch)

nightly: ## Zero-touch overnight Mac ops (local-only by default; pass NIGHTLY_ARGS='--auto-publish' to push)
	scripts/nightly_ops.sh $(NIGHTLY_ARGS)

doctor: ## Quick operational health check: lake span/gaps, bundle age, SQLite size/indexes, GTFS picks, model card MAE
	@$(PYTHON) -m pipeline.bundle doctor


trips: ## Pull the phone's trips (when it is connected), merge them with the uploads, review them against the trains → data/trips/trip_review.md (IMPORT=file.json takes an export from the app)
	$(PYTHON) -m pipeline.trip_review --pull $(if $(IMPORT),--import "$(IMPORT)") --db data/mta.sqlite --out data/trips

replay: ## Replay every stored trip with a motion trace through the phone's current decisions (RideSession) against the store's trains → data/trips/replay/replay_report.md (run make trips first)
	$(PYTHON) -m pipeline.trip_replay --db data/mta.sqlite --trips data/trips

corpus: ## The station-stop training corpus: every station stop the phone felt (ultra training mode, else the motion traces) named from the matched train → data/corpus (run make trips first)
	$(PYTHON) -m pipeline.corpus --db data/mta.sqlite --trips data/trips --out data/corpus

relay-test: ## The trip relay's tests (relay/, a Cloudflare Worker; Node's own test runner)
	cd relay && node --test

relay-deploy: ## Deploy the trip relay (needs `npx wrangler login` once, and the two secrets: see relay/README.md)
	cd relay && npx wrangler deploy

relay-health: ## Ask the deployed relay whether it is configured and its token can see the data repository (RELAY=https://... or WHICHWAY_TRIP_RELAY from Local.xcconfig)
	@u="$(RELAY)"; test -n "$$u" || u=$$(sed -n 's/^WHICHWAY_TRIP_RELAY *= *//p' ios/WhichWay/Config/Local.xcconfig | sed 's#\$$()##g'); \
	test -n "$$u" || { echo "no relay address: set WHICHWAY_TRIP_RELAY in ios/WhichWay/Config/Local.xcconfig"; exit 1; }; \
	curl -s -m 20 "$${u%/}/v1/health?probe=1"; echo

.PHONY: engine-export engine-seed-merge engine-config engine-seed engine-compare
ENGINE_URL ?= https://whichway-engine.barond.workers.dev

engine-export: ## This Mac's store → day files laid out like the data branch, for the engine seed (SINCE=YYYY-MM-DD UNTIL=YYYY-MM-DD)
	$(PYTHON) -m pipeline.export_store_days --db data/mta.sqlite --out data/engine-seed/export $(if $(SINCE),--since $(SINCE)) $(if $(UNTIL),--until $(UNTIL))

engine-seed-merge: ## Merge the export with the data branch into data/engine-seed/merged (branch first for arrivals_all, the Mac last elsewhere) + manifest.json
	$(PYTHON) -m pipeline.seed_merge --export data/engine-seed/export --branch origin/data --repo . --fetch --out data/engine-seed/merged

engine-config: ## config/stops_of_interest.json for the engine (into data/engine-seed/merged; engine-seed uploads it)
	$(PYTHON) engine/scripts/engine_config.py --out data/engine-seed/merged

engine-seed: ## Upload data/engine-seed/merged to the R2 bucket, key = path (idempotent via .seeded.json; DRY=1 lists only)
	engine/scripts/seed_r2.sh data/engine-seed/merged $(if $(DRY),--dry-run)

engine-compare: ## The parallel-run report: engine vs this Mac vs the data branch → docs/engine_compare.md (CLOUD=URL or CLOUD_DIR=dir, DAYS=7, CRITERIA=1)
	$(PYTHON) -m pipeline.compare_sources $(if $(CLOUD_DIR),--cloud-dir $(CLOUD_DIR),--cloud $(or $(CLOUD),$(ENGINE_URL))) --db data/mta.sqlite --branch origin/data --days $(or $(DAYS),7) --out docs/engine_compare.md $(if $(CRITERIA),--criteria)

.PHONY: engine-test engine-dev engine-deploy engine-migrate engine-health engine-tail engine-smoke engine-vendor
engine-test: ## The engine's tests (engine/, a Cloudflare Worker + Durable Object; Node's own test runner over a SQLite D1 fake)
	cd engine && node --test

engine-vendor: ## Refresh engine/vendor/rt-client.js from site/rt-client.js (the boards the engine serves are the site's)
	cd engine && npm run vendor

engine-dev: ## Run the engine locally (wrangler dev with local D1/R2; POST /admin/tick with ADMIN_KEY from engine/.dev.vars)
	cd engine && npx wrangler dev --test-scheduled

engine-migrate: ## Apply the D1 migrations to the remote database (after `npx wrangler d1 create whichway-engine`)
	cd engine && npx wrangler d1 migrations apply whichway-engine --remote

engine-deploy: engine-test ## Deploy the engine Worker (needs the D1 id in engine/wrangler.toml, the R2 bucket and the ADMIN_KEY secret), then start its poller
	cd engine && npx wrangler deploy
	@test -n "$$ADMIN_KEY" && curl -sS -X POST -H "x-admin-key: $$ADMIN_KEY" $(ENGINE_URL)/admin/start || echo "set ADMIN_KEY=... to start the poller, or open $(ENGINE_URL)/v1/health once"

engine-health: ## The deployed engine's health: poll age, per-feed status, D1 writes, the last compaction
	curl -sS $(ENGINE_URL)/v1/health | $(PYTHON) -m json.tool | head -80

engine-tail: ## Stream the deployed engine's logs
	cd engine && npx wrangler tail

engine-smoke: ## Curl every route of the deployed engine (BASE=... ADMIN_KEY=... engine/scripts/smoke.sh)
	BASE=$(ENGINE_URL) engine/scripts/smoke.sh

trips-nightly: ## Install a launchd agent that runs `make trips` every night at 23:40 (remove with scripts/trips_agent.sh remove)
	scripts/trips_agent.sh install

map-dev: ## The Atlas live map (site/map/) against the published data on http://localhost:$(PORT)/map/
	git fetch -q origin gh-pages && rm -rf site/data && git archive origin/gh-pages data | tar -x -C site
	cd site && python3 -m http.server $(PORT)

serve: gtfs ## Serve $(SITE) on http://localhost:$(PORT); live.json and the timetable extract refresh from the feeds
	$(VENV)/bin/mta-insights serve --site $(SITE) --port $(PORT) --db data/mta.sqlite

serve-agent: gtfs ## Keep the local server running as a launchd agent: starts at login, restarts if it stops (scripts/serve_agent.sh remove|status)
	PORT=$(PORT) scripts/serve_agent.sh install

test: ## Python tests (the JS harness and the engine cross-checks included)
	OMP_NUM_THREADS=1 KMP_BLOCKTIME=0 $(PYTHON) -m pytest -q

ios: ## Open the app in Xcode
	open ios/WhichWay/WhichWay.xcodeproj

ios-build: ## Compile the app for the Simulator from the command line (what CI does)
	cd ios/WhichWay && xcodebuild -project WhichWay.xcodeproj -scheme WhichWay -configuration Debug -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build 2>&1 | grep -E "error:|BUILD" 

ios-test: ## The core package tests: predictor against the Python fixture, presets, nearest stations
	cd ios/WhichWayCore && swift test

ios-ipa: ## Archive the app (Release) and export build/WhichWay.ipa, signed with your team
	scripts/testflight.sh

ios-testflight: ## Archive the app and upload it to TestFlight (needs an App Store Connect API key, see scripts/testflight.sh)
	scripts/testflight.sh --upload

ios-organizer: ## Archive the app (Release) and hand it to Xcode's Organizer, to distribute with the signed-in Apple ID
	scripts/testflight.sh --organizer

ios-fixtures: ## Regenerate the Swift predictor fixture from the Python reference
	$(PYTHON) ios/WhichWayCore/Tests/make_fixtures.py

delay-model: ## Refit the delay-alert lifecycle model from this Mac's store: data/delay_model.json (published by the site build, force-added to git) + docs/delay_model_report.md
	$(PYTHON) -m pipeline.delay_model --store data/mta.sqlite --out data/delay_model.json --report docs/delay_model_report.md
	cp data/delay_model.json ios/WhichWay/WhichWay/Resources/Seed/delay_model.json

ios-seed: ## Refresh the tables built into the app (its last resort when the data site is unreachable) from gh-pages
	@for f in client_schedule.json client_lines.json client_model.json holds.json segments.json client_geometry.json delay_model.json; do \
	  curl -sfL -o ios/WhichWay/WhichWay/Resources/Seed/$$f https://raw.githubusercontent.com/bdrumm/whichway/gh-pages/data/$$f && echo "  $$f"; done
	@du -sh ios/WhichWay/WhichWay/Resources/Seed
