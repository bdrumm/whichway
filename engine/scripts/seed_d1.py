#!/usr/bin/env python3
"""Day files -> SQL for the engine's D1 store (per-day tables), applied with ``wrangler d1 execute --remote``.

    python engine/scripts/seed_d1.py data/engine-seed/merged --out data/engine-seed/d1 --days 7
    bash data/engine-seed/d1/run.sh          # applies every file in order; resumable (applied.txt)

Reads a directory laid out like the data branch (the seed merge's output) and writes files of multi-row
``INSERT OR REPLACE`` statements. Every statement stays under D1's 100 KB statement limit and every file
under ``--max-bytes`` (100 KB by default; raise it to apply fewer, larger files — wrangler splits a file into
its statements). Each file starts with the ``CREATE TABLE IF NOT EXISTS`` for its table, so it is
self-contained.

    arrivals_all/<day>   -> arrivals_<YYYY_MM_DD>      PK (trip_key, stop_id) WITHOUT ROWID, index (stop_id, arrival_ts)
    dwells_all/<day>     -> dwells_<YYYY_MM_DD>        PK (trip_key, stop_id), index (stop_id, stopped_from_ts)
                            (dwells/ + holds/ stand in when a day has no dwells_all/, e.g. a branch-only day)
    eta_samples/<day>    -> eta_samples_<YYYY_MM_DD>   PK (trip_key, stop_id, at_stop)
    segment_runs/<day>   -> segment_runs_<YYYY_MM_DD>  PK (trip_key, to_stop)
    snapshots/<day>      -> snapshots_<YYYY_MM_DD>     PK (feed, fetched_at)
    alerts/<day>.json.gz -> alerts (global)            PK (alert_id, active_start_key)

Every day table has the day file's columns plus ``feed TEXT`` (from the route via config.feed_for_route) and
``ingested_ts REAL`` (this run's time); all keys ``ON CONFLICT REPLACE``. The global alerts table has
ALERT_COLUMNS plus ``active_start_key`` (active_start as text, '' when null), ``first_seen_ts`` (the Mac never
kept a first-seen: created_at, else active_start, else last_seen_ts) and ``row_hash`` (sha256 of the content
fields; if the engine hashes differently it rewrites the row on first sight, which is harmless). Strings are
quoted with single quotes doubled; empty values are NULL. Public feed-derived rows only.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mta_delay_insights import config  # noqa: E402
from mta_delay_insights.collect.dwells import SEGMENT_RUN_COLUMNS  # noqa: E402
from mta_delay_insights.storage.db import ALERT_COLUMNS, ARRIVAL_COLUMNS, DWELL_COLUMNS, ETA_SAMPLE_COLUMNS  # noqa: E402

SNAPSHOT_COLUMNS = ["feed", "fetched_at", "feed_ts", "n_trip_updates", "n_vehicles", "n_arrivals_emitted"]
STATEMENT_BYTES = 100_000          # D1's limit on one statement
DEFAULT_DATABASE = "whichway-engine"

TYPES = {
    "trip_key": "TEXT NOT NULL", "trip_id": "TEXT", "route_id": "TEXT", "start_date": "TEXT", "direction": "TEXT",
    "stop_id": "TEXT NOT NULL", "arrival_ts": "REAL", "departure_ts": "REAL", "source": "TEXT", "first_seen_ts": "REAL",
    "last_seen_ts": "REAL", "first_pred_ts": "REAL", "n_predictions": "INTEGER", "pred_drift_sec": "REAL",
    "confidence": "REAL", "train_id": "TEXT", "sched_track": "TEXT", "actual_track": "TEXT",
    "stopped_from_ts": "REAL", "stopped_to_ts": "REAL", "dwell_sec": "REAL", "polls": "INTEGER",
    "at_stop": "TEXT NOT NULL", "at_ts": "REAL", "stops_ahead": "INTEGER", "eta_ts": "REAL",
    "from_stop": "TEXT", "to_stop": "TEXT NOT NULL", "depart_ts": "REAL", "arrive_ts": "REAL", "run_sec": "REAL",
    "feed": "TEXT", "fetched_at": "REAL", "feed_ts": "REAL", "n_trip_updates": "INTEGER", "n_vehicles": "INTEGER",
    "n_arrivals_emitted": "INTEGER", "ingested_ts": "REAL",
    # alerts
    "alert_id": "TEXT NOT NULL", "alert_type": "TEXT", "planned": "INTEGER", "cause_category": "TEXT", "created_at": "REAL",
    "updated_at": "REAL", "active_start": "REAL", "active_end": "REAL", "routes": "TEXT", "stops": "TEXT", "header": "TEXT",
    "description": "TEXT", "active_start_key": "TEXT NOT NULL DEFAULT ''", "row_hash": "TEXT",
}
INT_COLUMNS = {c for c, t in TYPES.items() if t.startswith("INTEGER")}
TEXT_COLUMNS = {c for c, t in TYPES.items() if t.startswith("TEXT")}
EXTRA = ["feed", "ingested_ts"]


@dataclass(frozen=True)
class DayTable:
    source: str                 # the day-file directory
    name: str                   # the D1 table prefix
    columns: list[str]
    pk: list[str]
    index: list[str] | None
    without_rowid: bool
    extra_indexes: tuple[tuple[str, list[str]], ...] = ()


DAY_TABLES = [
    DayTable("arrivals_all", "arrivals", ARRIVAL_COLUMNS, ["trip_key", "stop_id"], ["stop_id", "arrival_ts"], True,
             (("route_ix", ["route_id", "direction", "arrival_ts"]),)),
    DayTable("dwells_all", "dwells", DWELL_COLUMNS, ["trip_key", "stop_id"], ["stop_id", "stopped_from_ts"], True,
             (("ts_ix", ["stopped_from_ts"]),)),
    DayTable("eta_samples", "eta_samples", ETA_SAMPLE_COLUMNS, ["trip_key", "stop_id", "at_stop"], None, True),
    DayTable("segment_runs", "segment_runs", SEGMENT_RUN_COLUMNS, ["trip_key", "to_stop"], None, True),
    DayTable("snapshots", "snapshots", SNAPSHOT_COLUMNS, ["feed", "fetched_at"], None, True),
]
ALERT_EXTRA = ["active_start_key", "first_seen_ts", "row_hash"]
ALERT_HASH_FIELDS = ["alert_type", "planned", "cause_category", "created_at", "updated_at", "active_start", "active_end",
                     "routes", "stops", "header", "description"]


# ---- SQL text -------------------------------------------------------------- #
def quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def sql_value(v, col: str) -> str:
    """A SQL literal for a CSV string or a JSON value: NULL for empty, numbers bare, text quoted."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (list, dict)):
        return quote(json.dumps(v, separators=(",", ":")))
    if isinstance(v, (int, float)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return "NULL"
        if col in INT_COLUMNS:
            return str(int(v))
        return repr(float(v)) if isinstance(v, float) else str(v)
    s = str(v)
    if s == "" or s.lower() in ("nan", "none", "null"):
        return "NULL"
    if col in TEXT_COLUMNS:
        return quote(s)
    try:
        f = float(s)
    except ValueError:
        return quote(s)
    if math.isnan(f) or math.isinf(f):
        return "NULL"
    if col in INT_COLUMNS:
        return str(int(f))
    return s


def table_name(t: DayTable, day: str) -> str:
    return f"{t.name}_{day.replace('-', '_')}"


def all_columns(t: DayTable) -> list[str]:
    return list(t.columns) + [c for c in EXTRA if c not in t.columns]


def ddl(t: DayTable, day: str) -> str:
    tn = table_name(t, day)
    cols = []
    for c in all_columns(t):
        typ = TYPES[c]
        if c in t.pk and "NOT NULL" not in typ:
            typ += " NOT NULL"
        cols.append(f"{c} {typ}")
    s = (f"CREATE TABLE IF NOT EXISTS {tn} (\n  " + ",\n  ".join(cols)
         + f",\n  PRIMARY KEY ({', '.join(t.pk)}) ON CONFLICT REPLACE\n)" + (" WITHOUT ROWID" if t.without_rowid else "") + ";\n")
    if t.index:
        # the engine's name (engine/src/d1.js ddl): a different name would give the table a second index
        s += f"CREATE INDEX IF NOT EXISTS {tn}_ix ON {tn} ({', '.join(t.index)});\n"
    for suffix, idx_cols in t.extra_indexes:
        s += f"CREATE INDEX IF NOT EXISTS {tn}_{suffix} ON {tn} ({', '.join(idx_cols)});\n"
    return s


ALERT_TABLE_COLUMNS = list(ALERT_COLUMNS) + ALERT_EXTRA
ALERTS_DDL = ("CREATE TABLE IF NOT EXISTS alerts (\n  "
              + ",\n  ".join(f"{c} {TYPES[c]}" for c in ALERT_TABLE_COLUMNS)
              + ",\n  PRIMARY KEY (alert_id, active_start_key) ON CONFLICT REPLACE\n) WITHOUT ROWID;\n"
              "CREATE INDEX IF NOT EXISTS alerts_seen ON alerts (last_seen_ts);\n")   # as engine/migrations/0001_global.sql


class SqlFiles:
    """Files of INSERT statements: one table per file, statements ≤ STATEMENT_BYTES, files ≤ max_bytes."""

    def __init__(self, out: Path, max_bytes: int, write: bool = True):
        self.out, self.max_bytes, self.write = out, max_bytes, write
        self.stmt_bytes = min(STATEMENT_BYTES, max_bytes)
        self.seq = 0
        self.files: list[tuple[str, int, int]] = []     # (name, bytes, rows)
        self._label = self._header = self._prefix = ""
        self._parts: list[str] = []                      # closed statements in the current file
        self._rows: list[str] = []                       # rows of the open statement
        self._file_rows = 0

    def start_table(self, label: str, header: str, table: str, columns: list[str]) -> None:
        self.flush_file()
        self._label, self._header = label, header
        self._prefix = f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES\n"

    def _stmt_text(self, rows: list[str]) -> str:
        return self._prefix + ",\n".join(rows) + ";\n"

    def _file_text(self, parts: list[str]) -> str:
        return self._header + "".join(parts)

    def add_row(self, values: str) -> None:
        row = f"({values})"
        if self._rows and len(self._stmt_text(self._rows + [row])) > self.stmt_bytes:
            self._close_statement()
        if self._rows is not None and not self._rows and self._parts:
            # a new statement: does it still fit the file alongside the closed ones?
            if len(self._file_text(self._parts + [self._stmt_text([row])])) > self.max_bytes:
                self.flush_file()
        self._rows.append(row)
        self._file_rows += 1

    def _close_statement(self) -> None:
        if self._rows:
            self._parts.append(self._stmt_text(self._rows))
            self._rows = []

    def flush_file(self) -> None:
        self._close_statement()
        if not self._parts:
            return
        self.seq += 1
        name = f"{self.seq:05d}_{self._label}.sql"
        text = self._file_text(self._parts)
        if self.write:
            (self.out / name).write_text(text)
        self.files.append((name, len(text), self._file_rows))
        self._parts, self._file_rows = [], 0


# ---- inputs ------------------------------------------------------------------ #
def day_files(root: Path, sub: str, suffix: str) -> dict[str, Path]:
    d = root / sub
    if not d.exists():
        return {}
    return {p.name[: -len(suffix)]: p for p in sorted(d.glob(f"*{suffix}")) if p.name[:4].isdigit()}


def read_rows(path: Path) -> list[dict]:
    with gzip.open(path, "rt", newline="") as fh:
        return list(csv.DictReader(fh))


def feed_of(row: dict) -> str | None:
    if row.get("feed"):
        return row["feed"]
    route = row.get("route_id")
    if not route:
        return None
    try:
        return config.feed_for_route(str(route))
    except Exception:
        return None


def alert_row(a: dict) -> dict:
    row = {c: a.get(c) for c in ALERT_COLUMNS}
    start = a.get("active_start")
    row["active_start_key"] = "" if start in (None, "") else (str(int(start)) if float(start) == int(float(start)) else str(start))
    row["first_seen_ts"] = a.get("first_seen_ts") or a.get("created_at") or a.get("active_start") or a.get("last_seen_ts")
    content = json.dumps([a.get(k) for k in ALERT_HASH_FIELDS], separators=(",", ":"), sort_keys=True, default=str)
    row["row_hash"] = hashlib.sha256(content.encode()).hexdigest()[:32]
    return row


def select_days(root: Path, tables: list[str], days: int | None) -> list[str]:
    found: set[str] = set()
    for sub in tables:
        found |= set(day_files(root, sub, ".json.gz" if sub == "alerts" else ".csv.gz"))
        if sub == "dwells_all":                      # the dwells/ + holds/ stand-in for a branch-only day
            found |= set(day_files(root, "dwells", ".csv.gz")) | set(day_files(root, "holds", ".csv.gz"))
    out = sorted(found)
    return out[-days:] if days else out


def generate(root: Path, out: Path, days: list[str], tables: list[str], max_bytes: int, write: bool,
             ingested_ts: float, log=None) -> SqlFiles:
    log = log or (lambda *a: None)
    files = SqlFiles(out, max_bytes, write)
    for t in DAY_TABLES:
        if t.source not in tables:
            continue
        have = day_files(root, t.source, ".csv.gz")
        fallback = (day_files(root, "dwells", ".csv.gz"), day_files(root, "holds", ".csv.gz")) if t.source == "dwells_all" else None
        for day in days:
            if day in have:
                rows = read_rows(have[day])
            elif fallback and (day in fallback[0] or day in fallback[1]):
                seen: dict[tuple, dict] = {}
                for src in fallback:
                    for r in read_rows(src[day]) if day in src else []:
                        seen[(r.get("trip_key"), r.get("stop_id"))] = r
                rows = list(seen.values())
                log(f"  {t.source}/{day}: no file, using dwells/ + holds/ ({len(rows)} rows)")
            else:
                continue
            cols = all_columns(t)
            files.start_table(f"{t.name}_{day}", ddl(t, day), table_name(t, day), cols)
            for r in rows:
                r = dict(r)
                r.setdefault("feed", feed_of(r)) if "feed" in cols else None
                if not r.get("feed"):
                    r["feed"] = feed_of(r)
                r["ingested_ts"] = ingested_ts
                files.add_row(", ".join(sql_value(r.get(c), c) for c in cols))
            log(f"  {t.source}/{day}: {len(rows)} rows -> {table_name(t, day)}")
    if "alerts" in tables:
        merged: dict[tuple, dict] = {}
        have = day_files(root, "alerts", ".json.gz")
        for day in days:
            if day not in have:
                continue
            with gzip.open(have[day], "rt") as fh:
                for a in json.load(fh):
                    k = (a.get("alert_id"), a.get("active_start"))
                    prev = merged.get(k)
                    if prev is None or (a.get("last_seen_ts") or 0) >= (prev.get("last_seen_ts") or 0):
                        merged[k] = a
        if merged:
            files.start_table("alerts", ALERTS_DDL, "alerts", ALERT_TABLE_COLUMNS)
            for a in merged.values():
                row = alert_row(a)
                files.add_row(", ".join(sql_value(row.get(c), c) for c in ALERT_TABLE_COLUMNS))
            log(f"  alerts: {len(merged)} rows -> alerts")
    files.flush_file()
    return files


def write_run_sh(out: Path, database: str, files: SqlFiles) -> Path:
    engine = ROOT / "engine"
    rows = sum(f[2] for f in files.files)
    text = f"""#!/usr/bin/env bash
# generated by engine/scripts/seed_d1.py at {datetime.now().isoformat(timespec='seconds')}: {len(files.files)} files, {rows} rows
# -> D1 "{database}" (DB=... overrides). Applies every *.sql here in order; resumable: applied files are listed in applied.txt.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ENGINE="{engine}"
DB="${{DB:-{database}}}"
touch "$HERE/applied.txt"
n=0
for f in "$HERE"/*.sql; do
  name="$(basename "$f")"
  grep -qx "$name" "$HERE/applied.txt" && continue
  n=$((n + 1)); echo "$name"
  (cd "$ENGINE" && npx wrangler d1 execute "$DB" --remote --yes --file "$f")
  echo "$name" >> "$HERE/applied.txt"
done
echo "applied $n files to $DB"
"""
    p = out / "run.sh"
    p.write_text(text)
    p.chmod(0o755)
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("root", help="directory laid out like the data branch (the seed merge's output)")
    ap.add_argument("--out", default="data/engine-seed/d1", help="where the SQL files and run.sh go")
    ap.add_argument("--days", type=int, default=None, help="only the newest N days")
    ap.add_argument("--tables", default="arrivals_all,dwells_all,eta_samples,segment_runs,snapshots,alerts")
    ap.add_argument("--max-bytes", type=int, default=STATEMENT_BYTES, help="file size cap (statements always stay ≤ 100 KB)")
    ap.add_argument("--database", default=DEFAULT_DATABASE, help="the D1 database name for run.sh")
    ap.add_argument("--dry-run", action="store_true", help="plan only: count files and rows, write nothing")
    args = ap.parse_args(argv)

    root = Path(args.root)
    tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    days = select_days(root, tables, args.days)
    if not days:
        print(f"no day files under {root} for {tables}", file=sys.stderr)
        return 1
    out = Path(args.out)
    if not args.dry_run:
        out.mkdir(parents=True, exist_ok=True)
        for old in list(out.glob("*.sql")) + [out / "applied.txt", out / "run.sh"]:
            if old.exists():
                old.unlink()
    log = lambda s: print(s, file=sys.stderr)  # noqa: E731
    log(f"{'planning' if args.dry_run else 'writing'} D1 seed for {len(days)} days ({days[0]} .. {days[-1]}) from {root}")
    files = generate(root, out, days, tables, args.max_bytes, not args.dry_run, time.time(), log)
    rows = sum(f[2] for f in files.files)
    size = sum(f[1] for f in files.files)
    if args.dry_run:
        print(f"dry run: {len(files.files)} files, {rows} rows, {size / 1e6:.1f} MB of SQL for {len(days)} days")
        return 0
    run = write_run_sh(out, args.database, files)
    print(f"{len(files.files)} files, {rows} rows, {size / 1e6:.1f} MB in {out}; apply with: bash {run}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
