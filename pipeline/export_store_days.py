"""Export this Mac's SQLite store to day files laid out like the ``data`` branch (the engine's R2 seed).

    python -m pipeline.export_store_days --db data/mta.sqlite --out data/engine-seed/export --since 2026-10-01

One file per New York local day of each row's own timestamp column, written with the same functions the
collector uses (``pipeline/lib.py``), so the output merges into the branch byte for byte in layout:

    arrivals_all/<day>.csv.gz   every stop (the store's ``arrivals`` table, bucketed on ``arrival_ts``)
    arrivals/<day>.csv.gz       the stops of interest (``lib.stops_and_feeds``, or ``--stops-file``)
    dwells_all/<day>.csv.gz     every stop (``dwells``, on ``stopped_from_ts``);  dwells/ = the subset
    holds/<day>.csv.gz          every dwell of HOLD_SEC (150 s) or longer, anywhere
    eta_samples/<day>.csv.gz    on ``at_ts`` (the Mac samples at the stops of interest already)
    snapshots/<day>.csv.gz      feed, fetched_at, feed_ts, n_trip_updates, n_vehicles, n_arrivals_emitted
    alerts/<day>.json.gz        the store's alerts on ``last_seen_ts`` (the last poll that carried the alert)

The store has no segment runs (the collector keeps them in memory), so ``segment_runs/`` is not produced.
Rows keep their own ``source`` (``rt_dropoff``, ``trip_vanished``). A rerun rewrites the same files: a day's
file is removed before it is written, so each file is exactly the store's rows for that day. The store is
opened read-only; the server can keep polling into it. Public feed-derived rows only — no rider data.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from mta_delay_insights.collect.dwells import HOLD_SEC
from mta_delay_insights.sources.gtfs_static import NY_TZ
from mta_delay_insights.storage.db import DWELL_COLUMNS

from . import lib

SNAPSHOT_COLUMNS = ["feed", "fetched_at", "feed_ts", "n_trip_updates", "n_vehicles", "n_arrivals_emitted"]
# store table -> (its timestamp column, the day-file directories it produces)
TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "arrivals": ("arrival_ts", ("arrivals_all", "arrivals")),
    "dwells": ("stopped_from_ts", ("dwells_all", "dwells", "holds")),
    "eta_samples": ("at_ts", ("eta_samples",)),
    "snapshots": ("fetched_at", ("snapshots",)),
    "alerts": ("last_seen_ts", ("alerts",)),
}
OUTPUTS = [sub for _, subs in TABLES.values() for sub in subs]


def day_bounds(day: date | str) -> tuple[float, float]:
    """[start, end) of a New York local day as epoch seconds (DST-safe: the next midnight, not +86400)."""
    if isinstance(day, str):
        day = date.fromisoformat(day)
    start = datetime(day.year, day.month, day.day, tzinfo=NY_TZ).timestamp()
    nxt = day + timedelta(days=1)
    return start, datetime(nxt.year, nxt.month, nxt.day, tzinfo=NY_TZ).timestamp()


def day_range(since: str | None, until: str | None, lo_ts: float | None, hi_ts: float | None) -> list[str]:
    """The days to export: ``--since``/``--until`` (inclusive) clipped to what the store holds."""
    if lo_ts is None or hi_ts is None:
        return []
    first = date.fromisoformat(since) if since else date.fromisoformat(lib.local_date(lo_ts))
    last = date.fromisoformat(until) if until else date.fromisoformat(lib.local_date(hi_ts))
    out = []
    d = first
    while d <= last:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def open_store(db: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True)


def span(con: sqlite3.Connection, table: str) -> tuple[float | None, float | None]:
    col = TABLES[table][0]
    try:
        lo, hi = con.execute(f"SELECT MIN({col}), MAX({col}) FROM {table}").fetchone()
    except sqlite3.OperationalError:
        return None, None
    return lo, hi


def read_day(con: sqlite3.Connection, table: str, day: str) -> pd.DataFrame:
    """The store's rows whose own timestamp falls on the New York day."""
    col = TABLES[table][0]
    lo, hi = day_bounds(day)
    try:
        df = pd.read_sql(f"SELECT * FROM {table} WHERE {col} >= ? AND {col} < ?", con, params=(lo, hi))
    except Exception:  # the table is missing in an older store
        return pd.DataFrame()
    if table == "alerts" and not df.empty:
        df["routes"] = df["routes"].map(lambda s: json.loads(s) if isinstance(s, str) and s else [])
        df["stops"] = df["stops"].map(lambda s: json.loads(s) if isinstance(s, str) and s else [])
        df["planned"] = df["planned"].fillna(0).astype(int).astype(bool)
    return df


def _remove(out: Path, sub: str, day: str) -> None:
    for name in (f"{day}.csv.gz", f"{day}.json.gz"):
        f = out / sub / name
        if f.exists():
            f.unlink()


def export_day(con: sqlite3.Connection, out: Path, day: str, tables: list[str], stops: set[str] | None) -> dict[str, int]:
    """Write one day's files for ``tables``; returns rows per output directory (0 = nothing written)."""
    counts: dict[str, int] = {}
    for table in tables:
        for sub in TABLES[table][1]:
            _remove(out, sub, day)
            counts[sub] = 0
        df = read_day(con, table, day)
        if df.empty:
            continue
        if table == "arrivals":
            counts["arrivals_all"] = lib.save_network_arrivals(out, df).get(day, 0)
            if stops:
                counts["arrivals"] = lib.save_arrivals(out, df[df["stop_id"].isin(stops)]).get(day, 0)
        elif table == "dwells":
            counts["dwells_all"] = lib._save_daily(out, "dwells_all", df, DWELL_COLUMNS, "stopped_from_ts", ["trip_key", "stop_id"]).get(day, 0)
            if stops:
                counts["dwells"] = lib.save_dwells(out, df[df["stop_id"].isin(stops)]).get(day, 0)
            counts["holds"] = lib.save_holds(out, df[df["dwell_sec"] >= HOLD_SEC]).get(day, 0)
        elif table == "eta_samples":
            counts["eta_samples"] = lib.save_eta_samples(out, df).get(day, 0)
        elif table == "snapshots":
            counts["snapshots"] = lib._save_daily(out, "snapshots", df, SNAPSHOT_COLUMNS, "fetched_at", ["feed", "fetched_at"]).get(day, 0)
        elif table == "alerts":
            counts["alerts"] = lib.save_alerts(out, df, float(df["last_seen_ts"].max()))
    return counts


def load_stops(args, con: sqlite3.Connection | None = None) -> set[str] | None:
    """The stops of interest: a stops file (engine_config.py's JSON, or one id per line), else GTFS + targets."""
    if args.stops_file:
        p = Path(args.stops_file)
        if p.suffix == ".json":
            d = json.loads(p.read_text())
            return set(d["stops"] if isinstance(d, dict) else d)
        return {ln.strip() for ln in p.read_text().splitlines() if ln.strip()}
    if args.no_subsets:
        return None
    static = lib.load_static(args.gtfs)
    stops, _, _ = lib.stops_and_feeds(static, lib.load_targets(args.targets))
    return stops


def format_table(rows: list[dict], columns: list[str]) -> str:
    widths = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in columns} if rows else {c: len(c) for c in columns}
    line = lambda r: "  ".join(str(r.get(c, "")).rjust(widths[c]) for c in columns)  # noqa: E731
    return "\n".join([line({c: c for c in columns})] + [line(r) for r in rows])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default="data/mta.sqlite")
    ap.add_argument("--out", required=True, help="directory to write, laid out like the data branch")
    ap.add_argument("--since", default=None, help="first New York day (YYYY-MM-DD; default: the store's first)")
    ap.add_argument("--until", default=None, help="last day, inclusive (default: the store's last)")
    ap.add_argument("--tables", default=",".join(TABLES), help=f"store tables to export (default: {','.join(TABLES)})")
    ap.add_argument("--gtfs", default="data/gtfs_subway.zip")
    ap.add_argument("--targets", default=None, help="targets.json (default: pipeline/targets.json)")
    ap.add_argument("--stops-file", default=None, help="stops of interest as JSON ({stops: [...]} or a list) or one id per line, instead of GTFS + targets")
    ap.add_argument("--no-subsets", action="store_true", help="skip arrivals/ and dwells/ (no stops of interest needed)")
    args = ap.parse_args(argv)

    tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    unknown = [t for t in tables if t not in TABLES]
    if unknown:
        ap.error(f"unknown tables {unknown}; choose from {list(TABLES)}")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    con = open_store(args.db)
    try:
        stops = load_stops(args, con) if any(t in ("arrivals", "dwells") for t in tables) else None
        spans = {t: span(con, t) for t in tables}
        lo = min((s[0] for s in spans.values() if s[0] is not None), default=None)
        hi = max((s[1] for s in spans.values() if s[1] is not None), default=None)
        days = day_range(args.since, args.until, lo, hi)
        if not days:
            print("nothing to export: the store is empty for those tables", file=sys.stderr)
            return 0
        print(f"exporting {len(days)} days ({days[0]} .. {days[-1]}) of {tables} from {args.db} to {out}"
              f"{'' if stops is None else f'; {len(stops)} stops of interest'}", file=sys.stderr)
        rows = []
        for day in days:
            counts = export_day(con, out, day, tables, stops)
            rows.append({"day": day, **counts})
            print(f"  {day}: " + " ".join(f"{k}={v}" for k, v in counts.items()), file=sys.stderr)
    finally:
        con.close()
    cols = ["day"] + [sub for sub in OUTPUTS if any(sub in r for r in rows)]
    print(format_table(rows, cols))
    return 0


if __name__ == "__main__":
    sys.exit(main())
