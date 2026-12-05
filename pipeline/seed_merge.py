"""Merge the Mac's export with the ``data`` branch into one directory laid out like the R2 bucket (the seed).

    python -m pipeline.seed_merge --export data/engine-seed/export --branch origin/data --repo . --out data/engine-seed/merged

The branch is read straight from git (``git show <ref>:<path>``), no worktree needed; ``--branch-dir`` takes a
directory in the same layout instead (a checkout, or a test fixture). Rules, per (table, day):

* ``arrivals_all/``: one source per whole day — the branch's file where the branch has the day (the archive
  convention it was built on), else the export's. Never mixed row by row: the archive and the 30-s poller key
  overnight trips differently, so a row-level fill counted ~5 % of a day's trains twice (2026-10-30: 11.5 k of the
  17.6 k export-only rows had a branch row at the same stop and route within 60 s, mostly 00:00–04:00).
* every other day table (``arrivals``, ``dwells``, ``dwells_all``, ``holds``, ``eta_samples``,
  ``segment_runs``, ``snapshots``, ``forecast_eval``): the export wins — dedupe on the table's key keeping the
  last (export) row.
* ``alerts/<day>.json.gz``: merged on (alert_id, active_start) keeping the row with the later ``last_seen_ts``.

Everything else on the branch (``context/``, ``README.md``, ``runs.json``, ``arrivals_all/backfill_manifest.json``)
is copied through, so the output is a complete bucket image. ``manifest.json`` records every day written
(``{days: {day: {table: {rows, written_ts, final: true, rewrites: 0}}}, version: 1}``) and ``runs.json`` gets
a ``{kind: "seed"}`` record via ``lib.append_run``. Idempotent: a rerun rewrites the same files.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd

from mta_delay_insights.collect.dwells import SEGMENT_RUN_COLUMNS
from mta_delay_insights.storage.db import ARRIVAL_COLUMNS, DWELL_COLUMNS, ETA_SAMPLE_COLUMNS

from . import lib
from .export_store_days import SNAPSHOT_COLUMNS

# table -> (dedupe keys, column order or None for "as found")
DAY_TABLES: dict[str, tuple[list[str], list[str] | None]] = {
    "arrivals_all": (["trip_key", "stop_id"], ARRIVAL_COLUMNS),
    "arrivals": (["trip_key", "stop_id"], ARRIVAL_COLUMNS),
    "dwells": (["trip_key", "stop_id"], DWELL_COLUMNS),
    "dwells_all": (["trip_key", "stop_id"], DWELL_COLUMNS),
    "holds": (["trip_key", "stop_id"], DWELL_COLUMNS),
    "eta_samples": (["trip_key", "stop_id", "at_stop"], ETA_SAMPLE_COLUMNS),
    "segment_runs": (["trip_key", "to_stop"], SEGMENT_RUN_COLUMNS),
    "snapshots": (["feed", "fetched_at"], SNAPSHOT_COLUMNS),
    "forecast_eval": (["made_ts", "trip_id", "stop_id"], None),
}
WHOLE_DAY_BRANCH_FIRST = {"arrivals_all"}   # the branch's day file whole, else the export's (see the docstring)
# read as text so a track "2" or a start_date stays what the feed had (a float column would write "2.0")
STRING_COLUMNS = {"trip_key", "trip_id", "route_id", "start_date", "direction", "stop_id", "source", "train_id",
                  "sched_track", "actual_track", "at_stop", "from_stop", "to_stop", "feed", "target_id", "model_source",
                  "corroboration"}


class GitSource:
    """A branch's files straight from the repository's objects."""

    def __init__(self, repo: str | Path, ref: str):
        self.repo, self.ref = str(repo), ref

    def fetch(self) -> None:
        remote, _, branch = self.ref.partition("/")
        if branch:
            subprocess.run(["git", "-C", self.repo, "fetch", "-q", remote, branch], check=True, capture_output=True)

    def files(self) -> list[str]:
        out = subprocess.run(["git", "-C", self.repo, "ls-tree", "-r", "--name-only", self.ref], check=True, capture_output=True).stdout
        return out.decode().splitlines()

    def read(self, path: str) -> bytes:
        return subprocess.run(["git", "-C", self.repo, "show", f"{self.ref}:{path}"], check=True, capture_output=True).stdout


class DirSource:
    """The same over a directory laid out like the branch."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def fetch(self) -> None:
        return None

    def files(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")
                      if p.is_file() and ".git" not in p.parts and p.name != ".seeded.json")

    def read(self, path: str) -> bytes:
        return (self.root / path).read_bytes()


def day_of(path: str) -> tuple[str, str] | None:
    """('arrivals_all', '2026-10-30') for a day file path, else None."""
    parts = path.split("/")
    if len(parts) != 2:
        return None
    table, name = parts
    for suffix in (".csv.gz", ".json.gz"):
        if name.endswith(suffix):
            day = name[: -len(suffix)]
            if len(day) == 10 and day[:4].isdigit() and day[4] == "-":
                return table, day
    return None


def read_csv(data: bytes, columns: list[str] | None) -> pd.DataFrame:
    head = pd.read_csv(io.BytesIO(data), compression="gzip", nrows=0)
    dtype = {c: str for c in head.columns if c in STRING_COLUMNS}
    df = pd.read_csv(io.BytesIO(data), compression="gzip", dtype=dtype)
    return df.reindex(columns=columns) if columns else df


def read_alerts(data: bytes) -> list[dict]:
    return json.loads(gzip.decompress(data))


def merge_csv(table: str, branch: pd.DataFrame | None, export: pd.DataFrame | None) -> pd.DataFrame:
    keys, columns = DAY_TABLES[table]
    frames = [f for f in (branch, export) if f is not None and not f.empty]
    if not frames:
        return pd.DataFrame(columns=columns or [])
    if table in WHOLE_DAY_BRANCH_FIRST:
        frames = frames[:1]                      # the branch's day when it has one, else the export's
    df = pd.concat(frames, ignore_index=True)
    if columns is None:
        columns = list(dict.fromkeys(c for f in frames for c in f.columns))
        df = df.reindex(columns=columns)
    keys = [k for k in keys if k in df.columns]
    return df.drop_duplicates(keys, keep="last").reset_index(drop=True)


def merge_alerts(branch: list[dict] | None, export: list[dict] | None) -> list[dict]:
    out: dict[tuple, dict] = {}
    for row in (branch or []) + (export or []):
        k = (row["alert_id"], row.get("active_start"))
        prev = out.get(k)
        if prev is None or (row.get("last_seen_ts") or 0) >= (prev.get("last_seen_ts") or 0):
            out[k] = row
    return list(out.values())


def write_csv(out: Path, table: str, day: str, df: pd.DataFrame) -> int:
    f = out / table / f"{day}.csv.gz"
    f.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(f, index=False, compression="gzip")
    return int(len(df))


def write_alerts(out: Path, day: str, rows: list[dict]) -> int:
    f = out / "alerts" / f"{day}.json.gz"
    f.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(f, "wt") as fh:
        json.dump(rows, fh)
    return len(rows)


def merge(export: DirSource, branch, out: Path, tables: set[str] | None = None, log=None) -> dict:
    """Merge the two sources into ``out``; returns the manifest's ``days`` plus what was passed through."""
    log = log or (lambda *a: None)
    ex_files, br_files = export.files(), branch.files() if branch else []
    days: dict[str, dict[str, dict]] = {}
    passthrough: list[str] = []
    keyed: dict[tuple[str, str], dict[str, str]] = {}
    for src_name, files in (("branch", br_files), ("export", ex_files)):
        for path in files:
            td = day_of(path)
            if td is None:
                if src_name == "branch" and path != "manifest.json":
                    passthrough.append(path)
                continue
            if td[0] in DAY_TABLES or td[0] == "alerts":
                if tables is None or td[0] in tables:
                    keyed.setdefault(td, {})[src_name] = path
    now = time.time()
    for (table, day), srcs in sorted(keyed.items()):
        if table == "alerts":
            br = read_alerts(branch.read(srcs["branch"])) if "branch" in srcs else None
            ex = read_alerts(export.read(srcs["export"])) if "export" in srcs else None
            n = write_alerts(out, day, merge_alerts(br, ex))
        else:
            columns = DAY_TABLES[table][1]
            br = read_csv(branch.read(srcs["branch"]), columns) if "branch" in srcs else None
            ex = read_csv(export.read(srcs["export"]), columns) if "export" in srcs else None
            n = write_csv(out, table, day, merge_csv(table, br, ex))
        days.setdefault(day, {})[table] = {"rows": n, "written_ts": now, "final": True, "rewrites": 0,
                                            "sources": sorted(srcs)}
        log(f"  {table}/{day}: {n} rows from {'+'.join(sorted(srcs))}")
    for path in passthrough:
        f = out / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(branch.read(path))
    return {"days": days, "passthrough": passthrough}


def write_manifest(out: Path, days: dict) -> Path:
    f = out / "manifest.json"
    manifest = {"version": 1, "generated_at": time.time(), "days": days}
    f.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    return f


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--export", required=True, help="the export directory (pipeline/export_store_days.py)")
    ap.add_argument("--branch", default="origin/data", help="git ref of the data branch ('' to skip)")
    ap.add_argument("--branch-dir", default=None, help="a directory in the branch layout instead of git")
    ap.add_argument("--repo", default=".", help="the repository holding --branch")
    ap.add_argument("--fetch", action="store_true", help="git fetch the branch first")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tables", default=None, help="comma-separated subset of day tables (default: all)")
    args = ap.parse_args(argv)

    if args.branch_dir:
        branch = DirSource(args.branch_dir)
    elif args.branch:
        branch = GitSource(args.repo, args.branch)
        if args.fetch:
            branch.fetch()
    else:
        branch = None
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tables = {t.strip() for t in args.tables.split(",") if t.strip()} if args.tables else None
    log = lambda s: print(s, file=sys.stderr)  # noqa: E731
    log(f"merging export {args.export} + branch {args.branch_dir or args.branch or '(none)'} -> {out}")
    rep = merge(DirSource(args.export), branch, out, tables, log)
    write_manifest(out, rep["days"])
    per_table: dict[str, int] = {}
    for d in rep["days"].values():
        for t, info in d.items():
            per_table[t] = per_table.get(t, 0) + info["rows"]
    lib.append_run(out, {"kind": "seed", "export": str(args.export), "branch": args.branch_dir or args.branch or None,
                         "days": len(rep["days"]), "rows": per_table, "passthrough": len(rep["passthrough"])})
    days = sorted(rep["days"])
    print(f"{len(days)} days ({days[0] if days else '-'} .. {days[-1] if days else '-'}), rows per table: "
          + ", ".join(f"{t}={n}" for t, n in sorted(per_table.items()))
          + f"; {len(rep['passthrough'])} branch files copied through; manifest.json + runs.json written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
