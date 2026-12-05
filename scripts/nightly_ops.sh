#!/usr/bin/env bash
# Zero-touch overnight Mac ops runner for WhichWay.
#
# Runs:
#   1. make gtfs                                  (3x retry)
#   2. make lake                                  (3x retry)
#   3. python -m pipeline.delay_model --lake ...  (3x retry)
#   4. model-lake (weekly on Sunday or --weekly/--train-model)
#   5. make bundle                                (3x retry)
#   6. python -m pipeline.bundle gate             (hard release gate)
#   7. python -m pipeline.bundle publish          (ONLY when --auto-publish is passed AND gate passed)
#   8. Writes data/ops/morning_digest.md
#
# Safety:
# - Default is local-only (never pushes to git remotes unless --auto-publish is explicitly passed).
# - Single-instance lock (flock when present, else atomic mkdir lockdir with stale-PID cleanup).
# - Wraps itself in `caffeinate -i` on macOS so the Mac stays awake until completion.
# - Rotates logs under data/ops/logs/ (keeping the newest 14 runs).
# - Never reads or touches private rider trips in data/trips/.

set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"

AUTO_PUBLISH=0
FORCE_MODEL=0
SKIP_MODEL=0
DRY_RUN=0
LOG_KEEP=14

usage() {
  cat <<'EOF'
Usage: scripts/nightly_ops.sh [options]

Options:
  --auto-publish   Publish data/bundle to the models branch if gate passes (default: off / local-only)
  --weekly         Force running model-lake training even if today is not Sunday
  --train-model    Alias for --weekly
  --skip-model     Skip model-lake training even on Sunday
  --dry-run        Log commands and write morning_digest.md without executing heavy steps
  --log-keep N     Number of rotated log files to retain (default: 14)
  -h, --help       Show this help message
EOF
}

ORIG_ARGS=("$@")
while [[ $# -gt 0 ]]; do
  case "$1" in
    --auto-publish) AUTO_PUBLISH=1; shift ;;
    --weekly|--train-model) FORCE_MODEL=1; shift ;;
    --skip-model) SKIP_MODEL=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --log-keep) LOG_KEEP="${2:-14}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Keep macOS awake for overnight runs unless already caffeinated or in --dry-run mode
if [[ "$DRY_RUN" -eq 0 ]] && [[ -z "${NIGHTLY_OPS_CAFFEINATED:-}" ]] && command -v caffeinate >/dev/null 2>&1; then
  exec env NIGHTLY_OPS_CAFFEINATED=1 caffeinate -i "$0" "${ORIG_ARGS[@]}"
fi

OPS_DIR="$REPO/data/ops"
LOG_DIR="$OPS_DIR/logs"
LOCK_DIR="$OPS_DIR/nightly.lock"
LOCK_FILE="$OPS_DIR/nightly.flock"
DIGEST_PATH="$OPS_DIR/morning_digest.md"
STAMP="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="$LOG_DIR/nightly-${STAMP}.log"
STEP_LOG="$OPS_DIR/.steps-${STAMP}.tsv"
mkdir -p "$LOG_DIR"

# Single-instance lock: prefer flock when available, otherwise atomic mkdir lockdir with stale-PID recovery
LOCK_FD=""
cleanup() {
  rm -f "$STEP_LOG" >/dev/null 2>&1 || true
  if [[ -z "$LOCK_FD" && -d "$LOCK_DIR" ]]; then
    if [[ -f "$LOCK_DIR/pid" ]] && [[ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" == "$$" ]]; then
      rm -rf "$LOCK_DIR"
    fi
  fi
}
trap cleanup EXIT

if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "nightly_ops: another instance holds $LOCK_FILE; exiting." >&2
    exit 0
  fi
  LOCK_FD=9
else
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    old_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
      echo "nightly_ops: another instance (pid $old_pid) holds $LOCK_DIR; exiting." >&2
      exit 0
    fi
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR"
  fi
  echo "$$" > "$LOCK_DIR/pid"
fi

# Rotate logs, retaining the newest LOG_KEEP files
ls -1t "$LOG_DIR"/nightly-*.log 2>/dev/null | tail -n +"$((LOG_KEEP + 1))" | xargs -r rm -f 2>/dev/null || true
ln -sfn "$(basename "$LOG_FILE")" "$LOG_DIR/latest.log"

if [[ -z "${PYTHON:-}" ]]; then
  if [[ -x "$REPO/.venv/bin/python" ]]; then
    PYTHON="$REPO/.venv/bin/python"
  else
    PYTHON="$(command -v python3)"
  fi
fi

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG_FILE"
}

record_step() {
  printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "$5" >> "$STEP_LOG"
}

run_retry() {
  local name="$1"
  local max_attempts="$2"
  shift 2
  local t0 attempt rc=0
  t0="$(date +%s)"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "[dry-run] $name: $*"
    record_step "$name" "dry-run" "0" "0" "$*"
    return 0
  fi
  for ((attempt = 1; attempt <= max_attempts; attempt++)); do
    log "step=$name attempt=$attempt/$max_attempts cmd=$*"
    set +e
    "$@" >>"$LOG_FILE" 2>&1
    rc=$?
    set -e
    if [[ "$rc" -eq 0 ]]; then
      local dt=$(( $(date +%s) - t0 ))
      log "step=$name status=ok duration=${dt}s attempts=$attempt"
      record_step "$name" "ok" "$dt" "$attempt" ""
      return 0
    fi
    log "step=$name attempt=$attempt failed (rc=$rc)"
    if [[ "$attempt" -lt "$max_attempts" ]]; then
      local backoff=$(( attempt * 10 ))
      sleep "$backoff"
    fi
  done
  local dt=$(( $(date +%s) - t0 ))
  record_step "$name" "failed" "$dt" "$max_attempts" "exit $rc"
  return "$rc"
}

log "=== nightly_ops start (auto_publish=$AUTO_PUBLISH force_model=$FORCE_MODEL skip_model=$SKIP_MODEL dry_run=$DRY_RUN) ==="
OVERALL_RC=0

# 1. Static GTFS cache refresh
run_retry "gtfs" 3 make gtfs || OVERALL_RC=1

# 2. Lake sync (branch + archive + Mac SQLite)
run_retry "lake" 3 make lake || OVERALL_RC=1

# 3. Delay-alert lifecycle model from lake
run_retry "delay-model" 3 "$PYTHON" -m pipeline.delay_model \
  --lake data/lake --gtfs data/gtfs_subway.zip \
  --out data/models_lake/delay_model.json --report docs/delay_model_report.md || OVERALL_RC=1

# 4. Arrival model + distilled compact GBDT (weekly on Sunday, or --weekly/--train-model)
DOW="$(date +%u)"  # 7 = Sunday
if [[ "$SKIP_MODEL" -eq 0 ]] && [[ "$FORCE_MODEL" -eq 1 || "$DOW" -eq 7 ]]; then
  run_retry "model-lake" 2 "$PYTHON" -m pipeline.train_model \
    --lake data/lake --gtfs-cache data/gtfs --out data/models_lake \
    --distill-out data/models_lake/client_gbdt.json.gz \
    --skip-ablation --max-iter 1500 --max-leaf-nodes 255 --min-samples-leaf 200 || OVERALL_RC=1
else
  log "step=model-lake status=skipped (dow=$DOW; pass --weekly to force)"
  record_step "model-lake" "skipped" "0" "0" "runs Sunday or with --weekly"
fi

# 5. Build model bundle (multi-pick GTFSCache + day-level lake convention + segment_excess + optional client_gbdt)
run_retry "bundle" 3 make bundle || OVERALL_RC=1

# 6. Release gate (comparing against previous published bundle when models-branch exists)
GATE_CMD=("$PYTHON" -m pipeline.bundle gate --bundle data/bundle)
if [[ -f "$REPO/models-branch/model_manifest.json" ]]; then
  GATE_CMD+=(--prev "$REPO/models-branch")
fi
GATE_OK=0
if run_retry "bundle-gate" 1 "${GATE_CMD[@]}"; then
  GATE_OK=1
else
  OVERALL_RC=1
fi

# 7. Publish (opt-in via --auto-publish only; default local-only)
if [[ "$AUTO_PUBLISH" -eq 1 ]]; then
  if [[ "$GATE_OK" -eq 1 ]]; then
    PUB_CMD=("$PYTHON" -m pipeline.bundle publish --bundle data/bundle)
    if [[ -f "$REPO/models-branch/model_manifest.json" ]]; then
      PUB_CMD+=(--prev "$REPO/models-branch")
    fi
    run_retry "bundle-publish" 3 "${PUB_CMD[@]}" || OVERALL_RC=1
  else
    log "step=bundle-publish status=blocked (release gate failed)"
    record_step "bundle-publish" "blocked" "0" "0" "release gate failed"
  fi
else
  log "step=bundle-publish status=skipped (local-only; pass --auto-publish to push)"
  record_step "bundle-publish" "skipped" "0" "0" "local-only (opt-in --auto-publish)"
fi

# 8. Morning digest (strictly public ops metrics; never reads data/trips/)
"$PYTHON" - "$REPO" "$STEP_LOG" "$DIGEST_PATH" "$LOG_FILE" "$OVERALL_RC" "$AUTO_PUBLISH" <<'PY'
import json
import sys
import time
from datetime import datetime
from pathlib import Path

repo = Path(sys.argv[1])
step_log = Path(sys.argv[2])
digest_path = Path(sys.argv[3])
log_file = Path(sys.argv[4])
overall_rc = int(sys.argv[5])
auto_publish = bool(int(sys.argv[6]))

lines = [
    f"# WhichWay Morning Ops Digest — {datetime.now().strftime('%Y-%m-%d %H:%M')}",
    "",
    f"- **Overall status:** {'OK' if overall_rc == 0 else 'ATTENTION NEEDED (exit ' + str(overall_rc) + ')'}",
    f"- **Publish mode:** {'auto-publish' if auto_publish else 'local-only (dry)'}",
    f"- **Log file:** `{log_file}`",
    "",
    "## Steps",
    "",
    "| Step | Status | Duration | Attempts | Note |",
    "|---|---|---:|---:|---|",
]
if step_log.exists():
    for raw in step_log.read_text().splitlines():
        parts = raw.split("\t")
        while len(parts) < 5:
            parts.append("")
        lines.append(f"| {parts[0]} | {parts[1]} | {parts[2]}s | {parts[3]} | {parts[4]} |")

lines.append("")
lines.append("## Lake & Bundle Status")
lines.append("")

lake_dir = repo / "data" / "lake"
if lake_dir.exists():
    try:
        from mta_delay_insights.lake import Lake
        cov = Lake(lake_dir).coverage()
        sp = cov.get("span") or {}
        gaps = cov.get("arrival_gaps") or []
        lines.append(f"- **Lake span:** {sp.get('first', '–')} .. {sp.get('last', '–')} ({sp.get('days', 0)}d, {cov.get('archive_days', 0)} archive days, {len(gaps)} gaps)")
    except Exception as exc:
        lines.append(f"- **Lake span:** unavailable ({exc})")
else:
    lines.append("- **Lake span:** no `data/lake` directory")

manifest_p = repo / "data" / "bundle" / "model_manifest.json"
if manifest_p.exists():
    try:
        from pipeline import bundle as bd
        m = json.loads(manifest_p.read_text())
        age_days = max(0.0, (time.time() - float(m.get("built_ts", 0))) / 86400.0)
        age_st, age_warn = bd.bundle_age_status(age_days)
        cm = (m.get("models") or {}).get("client_model") or {}
        am = (m.get("models") or {}).get("arrival_model") or {}
        gb = (m.get("models") or {}).get("client_gbdt") or {}
        lines.append(f"- **Local bundle:** `{m.get('version')}` ({age_days:.1f}d old, `{age_st}`{'; ' + age_warn if age_warn else ''})")
        lines.append(f"- **Client model:** {cm.get('routes_carry', 0)} routes carry, {cm.get('eta_samples', 0)} ETA samples, {cm.get('holds', 0)} holds, {cm.get('segment_excess_routes', 0)} segment-excess routes")
        if am:
            lines.append(f"- **Arrival card:** status=`{am.get('status')}`, MAE={am.get('mae_model')}, coverage={am.get('coverage_p10_p90')}")
        if gb:
            lines.append(f"- **Compact GBDT:** {gb.get('n_trees')} trees, {gb.get('gzip_bytes', 0) // 1024} KB gz")
    except Exception as exc:
        lines.append(f"- **Local bundle:** unreadable ({exc})")
else:
    lines.append("- **Local bundle:** none (`data/bundle/model_manifest.json` absent)")

digest_path.parent.mkdir(parents=True, exist_ok=True)
digest_path.write_text("\n".join(lines) + "\n")
print(f"wrote {digest_path}")
PY

log "=== nightly_ops finished (rc=$OVERALL_RC, digest=$DIGEST_PATH) ==="
exit "$OVERALL_RC"
