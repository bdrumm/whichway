#!/usr/bin/env bash
# Smoke the engine against a running Worker: BASE=https://whichway-engine.<acct>.workers.dev scripts/smoke.sh
# or against `npm run dev` (BASE=http://localhost:8787). ADMIN_KEY runs a tick and a compaction too.
set -euo pipefail
BASE="${BASE:-http://localhost:8787}"
ADMIN_KEY="${ADMIN_KEY:-}"
pass=0; fail=0
check() {  # check <label> <path> <expected-status-regex> [grep-in-body] [method]
  local label="$1" path="$2" want="$3" body="${4:-}" method="${5:-GET}"
  local out; out=$(curl -sS -X "$method" -o /tmp/smoke.body -w '%{http_code} %{content_type}' "$BASE$path" || echo "000")
  local code="${out%% *}"
  if [[ "$code" =~ ^($want)$ ]] && { [[ -z "$body" ]] || grep -q -- "$body" /tmp/smoke.body; }; then
    echo "ok   $label  ($out)"; pass=$((pass+1))
  else
    echo "FAIL $label  ($out)"; head -c 300 /tmp/smoke.body; echo; fail=$((fail+1))
  fi
}
check "index" "/" "200" "whichway-engine"
check "health" "/v1/health" "200|503" '"tick"'
check "cors preflight" "/data/live.json" "204" "" "OPTIONS"
if [[ -n "$ADMIN_KEY" ]]; then
  echo "-- admin: start + tick"
  curl -sS -X POST -H "x-admin-key: $ADMIN_KEY" "$BASE/admin/start" | head -c 200; echo
  curl -sS -X POST -H "x-admin-key: $ADMIN_KEY" "$BASE/admin/tick" | head -c 400; echo
fi
check "live.json" "/data/live.json" "200|503" '"source"'
check "alerts.json" "/data/alerts.json" "200|503" '"alerts"'
check "feed ace" "/feeds/ace" "200" ""
check "feed alerts" "/feeds/alerts.json" "200" "entity"
check "unknown feed" "/feeds/nope" "404" ""
check "station A31N" "/api/station/A31N?hours=2" "200" '"headways"'
check "line A_N" "/api/line/A_N?minutes=30" "200" '"trips"'
check "manifest" "/data/manifest.json" "200|404" ""
check "runs" "/data/runs.json" "200|404" ""
check "day file (yesterday)" "/data/day/arrivals_all/$(date -v-1d +%F 2>/dev/null || date -d yesterday +%F).csv.gz" "200|404" ""
check "report" "/data/reports/A31N.json" "200|404" ""
check "admin without key" "/admin/state" "401" ""
if [[ -n "$ADMIN_KEY" ]]; then
  echo "-- admin: compact"
  curl -sS -X POST -H "x-admin-key: $ADMIN_KEY" "$BASE/admin/compact?max=4" | head -c 600; echo
fi
echo "$pass ok, $fail failed"
[[ $fail -eq 0 ]]
