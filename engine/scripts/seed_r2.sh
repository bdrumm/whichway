#!/usr/bin/env bash
# Upload a directory laid out like the data branch to the engine's R2 bucket: one object per file, the key is
# the path relative to the directory (so the bucket mirrors the branch byte for byte). Idempotent: the ledger
# <dir>/.seeded.json holds the sha256 of every key uploaded, and a file whose sha256 matches is skipped.
#
#   engine/scripts/seed_r2.sh DIR [--dry-run] [--bucket NAME] [--only PREFIX]
#
# The bucket is --bucket, else $BUCKET, else the first bucket_name under [[r2_buckets]] in engine/wrangler.toml
# (whichway-lake). wrangler runs from engine/ so it finds wrangler.toml and the account login. Public
# feed-derived files only: never point this at data/trips or data/corpus.
set -euo pipefail

ENGINE="$(cd "$(dirname "$0")/.." && pwd)"
DIR=""; DRY=0; BUCKET="${BUCKET:-}"; ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --bucket) BUCKET="$2"; shift ;;
    --only) ONLY="$2"; shift ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "unknown option $1" >&2; exit 2 ;;
    *) DIR="$1" ;;
  esac
  shift
done
if [ -z "$DIR" ] || [ ! -d "$DIR" ]; then
  echo "usage: $0 DIR [--dry-run] [--bucket NAME] [--only PREFIX]" >&2; exit 2
fi
DIR="$(cd "$DIR" && pwd)"
case "$DIR" in */data/trips*|*/data/corpus*) echo "refusing to upload rider data ($DIR)" >&2; exit 2 ;; esac
if [ -z "$BUCKET" ] && [ -f "$ENGINE/wrangler.toml" ]; then
  BUCKET="$(sed -n 's/^[[:space:]]*bucket_name[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$ENGINE/wrangler.toml" | head -1)"
fi
BUCKET="${BUCKET:-whichway-lake}"
LEDGER="$DIR/.seeded.json"
PLAN="$(mktemp)"; DONE="$(mktemp)"

merge_ledger() {
  if [ -s "$DONE" ]; then
    python3 - "$LEDGER" "$DONE" <<'EOF'
import json, sys
ledger, done = sys.argv[1], sys.argv[2]
try:
    have = json.load(open(ledger))
except Exception:
    have = {}
for line in open(done):
    key, _, sha = line.rstrip("\n").partition("\t")
    if key:
        have[key] = sha
json.dump(dict(sorted(have.items())), open(ledger, "w"), indent=0)
EOF
  fi
  rm -f "$PLAN" "$DONE"
}
trap merge_ledger EXIT

# the plan: key, sha256 and path of every file whose sha256 is not in the ledger
python3 - "$DIR" "$LEDGER" "$ONLY" > "$PLAN" <<'EOF'
import hashlib, json, os, sys
root, ledger, only = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    have = json.load(open(ledger))
except Exception:
    have = {}
total = skipped = 0
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(d for d in dirnames if d != ".git")
    for name in sorted(filenames):
        if name in (".seeded.json", ".DS_Store"):
            continue
        path = os.path.join(dirpath, name)
        key = os.path.relpath(path, root)
        if only and not key.startswith(only):
            continue
        total += 1
        sha = hashlib.sha256(open(path, "rb").read()).hexdigest()
        if have.get(key) == sha:
            skipped += 1
            continue
        print(f"{key}\t{sha}\t{path}")
print(f"{total} files under {root}: {skipped} already in the ledger, {total - skipped} to upload", file=sys.stderr)
EOF

n=0; total=$(wc -l < "$PLAN" | tr -d ' ')
while IFS=$'\t' read -r key sha path; do
  n=$((n + 1))
  case "$key" in
    *.gz) ct="application/gzip" ;;
    *.json) ct="application/json" ;;
    *.md) ct="text/markdown" ;;
    *.csv) ct="text/csv" ;;
    *) ct="application/octet-stream" ;;
  esac
  size=$(wc -c < "$path" | tr -d ' ')
  if [ "$DRY" = 1 ]; then
    echo "would put $BUCKET/$key ($size bytes, $ct)"
    continue
  fi
  echo "[$n/$total] $BUCKET/$key ($size bytes)"
  (cd "$ENGINE" && npx wrangler r2 object put "$BUCKET/$key" --file "$path" --content-type "$ct" --remote > /dev/null)
  printf '%s\t%s\n' "$key" "$sha" >> "$DONE"
done < "$PLAN"
if [ "$DRY" = 1 ]; then
  echo "dry run: $total files would be uploaded to $BUCKET"
else
  echo "uploaded $n files to $BUCKET; ledger $LEDGER"
fi
