"""The R2 bucket as a directory laid out like the data branch (the batch's input; the lake's ``DirTree`` reads it too).

    python -m pipeline.mirror sync   --dest mirror [--prune] [--days N] [--prefix arrivals_all --prefix alerts ...]
    python -m pipeline.mirror push   --src mirror --prefix context/ --key runs.json [--remote-prefix gtfs/] [--force]
    python -m pipeline.mirror pull   --dest mirror --key stations.json
    python -m pipeline.mirror status [--dest mirror]

The engine (engine/) writes the bucket: ``<table>/<YYYY-MM-DD>.csv.gz`` per New York day (``alerts/<day>.json.gz``),
``manifest.json`` (rows per table and day), ``runs.json``, ``config/``; the Action adds ``context/``, ``gtfs/``,
``stations.json``. ``sync`` brings the last N days of each table down (``WINDOWS``), unchanged files (same ETag and
size as ``mirror_manifest.json`` remembers) are not fetched again, files are written whole (tmp + rename) and
``--prune`` removes what fell out of the windows. ``push`` uploads files that changed since the manifest's ``pushed``
record (sha256 and size). Only public, feed-derived files travel this way; nothing from ``data/trips`` ever does.

Credentials from the environment: ``R2_ACCOUNT_ID``, ``R2_ACCESS_KEY_ID``, ``R2_SECRET_ACCESS_KEY``, ``R2_BUCKET``
(``R2_ENDPOINT_URL`` overrides the endpoint; on the Mac, ``.local/r2.env``).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import mimetypes
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("mirror")

NY_TZ = ZoneInfo("America/New_York")
MANIFEST = "mirror_manifest.json"
# table -> days kept locally (None: everything under the prefix)
WINDOWS: dict[str, int | None] = {
    "arrivals_all": 45, "eta_samples": 45, "dwells": 45, "dwells_all": 45, "alerts": 45,
    "arrivals": 120, "holds": 30, "segment_runs": 14, "forecast_eval": 14, "snapshots": 7,
    "context": None, "gtfs": None, "config": None,
}
FILES = ("manifest.json", "stations.json", "runs.json")       # top-level files mirrored as they are
FULL_DAY_ROWS = 50_000                                        # arrivals_all rows that make a day count as fully collected
SNAPSHOT_GAP_SEC = 180.0                                      # polls further apart than this split a coverage interval
DEFAULT_THREADS = 8
_DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.")
_CONTENT_TYPES = {".gz": "application/gzip", ".json": "application/json", ".zip": "application/zip", ".csv": "text/csv", ".md": "text/markdown"}


# ---- the bucket ------------------------------------------------------------ #
def client(env: dict | None = None):
    """A boto3 S3 client for the R2 bucket, from the environment (boto3 is the ``cloud`` extra)."""
    env = os.environ if env is None else env
    account, key, secret = env.get("R2_ACCOUNT_ID"), env.get("R2_ACCESS_KEY_ID"), env.get("R2_SECRET_ACCESS_KEY")
    endpoint = env.get("R2_ENDPOINT_URL") or (f"https://{account}.r2.cloudflarestorage.com" if account else None)
    if not (endpoint and key and secret):
        raise SystemExit("R2 credentials missing: set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY (and R2_BUCKET)")
    import boto3
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=key, aws_secret_access_key=secret, region_name="auto",
                        config=Config(request_checksum_calculation="when_required", response_checksum_validation="when_required",
                                      retries={"max_attempts": 5, "mode": "standard"}, max_pool_connections=16))


def bucket_name(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    b = env.get("R2_BUCKET")
    if not b:
        raise SystemExit("R2_BUCKET is not set")
    return b


def _etag(v) -> str | None:
    return v.strip('"') if isinstance(v, str) else None


def key_parts(key: str) -> tuple[str, str | None]:
    """(table, day) of a key: ``arrivals_all/2026-10-30.csv.gz`` -> ("arrivals_all", "2026-10-30"); a top-level file
    is its own table with no day; ``context/events.csv.gz`` -> ("context", None)."""
    table, _, rest = key.partition("/")
    if not rest:
        return key, None
    m = _DAY_RE.match(rest.rsplit("/", 1)[-1])
    return table, (m.group(1) if m else None)


def remote_index(s3, bucket: str, prefixes: list[str] | None = None, files: tuple[str, ...] = FILES) -> dict[str, dict]:
    """Every object the mirror may want: ``{key: {etag, size, last_modified, rows, final}}``. The engine's
    ``manifest.json`` (``{days: {day: {table: {rows, written_ts, final, rewrites, etag}}}}``) is read first for the
    row counts, then each prefix is listed (the listing is what says an object exists)."""
    rows: dict[tuple[str, str], dict] = {}
    try:
        body = s3.get_object(Bucket=bucket, Key="manifest.json")["Body"].read()
        for day, tables in (json.loads(body).get("days") or {}).items():
            for table, meta in (tables or {}).items():
                if isinstance(meta, dict):
                    rows[(table, day)] = {"rows": meta.get("rows"), "final": meta.get("final"), "manifest_etag": _etag(meta.get("etag"))}
    except Exception as exc:        # a bucket without a manifest yet, or a manifest being rewritten: the listing still rules
        log.info("manifest.json not read (%s); row counts come from the files", getattr(exc, "response", {}).get("Error", {}).get("Code") or exc)
    out: dict[str, dict] = {}
    paginator = s3.get_paginator("list_objects_v2")
    tables = list(prefixes) if prefixes else list(WINDOWS)
    for table in tables:
        prefix = table if table.endswith("/") else table + "/"
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []) or []:
                key = obj["Key"]
                if key.endswith("/"):
                    continue
                t, day = key_parts(key)
                meta = rows.get((t, day), {}) if day else {}
                out[key] = {"etag": _etag(obj.get("ETag")), "size": int(obj.get("Size") or 0),
                            "last_modified": obj["LastModified"].timestamp() if obj.get("LastModified") else None,
                            "rows": meta.get("rows"), "final": meta.get("final")}
    for name in files if not prefixes else [f for f in files if f in prefixes]:
        for page in paginator.paginate(Bucket=bucket, Prefix=name):
            for obj in page.get("Contents", []) or []:
                if obj["Key"] == name:
                    out[name] = {"etag": _etag(obj.get("ETag")), "size": int(obj.get("Size") or 0),
                                 "last_modified": obj["LastModified"].timestamp() if obj.get("LastModified") else None, "rows": None, "final": None}
    return out


# ---- the plan (pure) --------------------------------------------------------- #
def in_window(key: str, windows: dict[str, int | None], today: date, files: tuple[str, ...] = FILES) -> bool:
    """Whether a key belongs in the mirror today: a day file inside its table's window (the last N days, today
    included), anything under a prefix without a window, or one of the top-level files."""
    table, day = key_parts(key)
    if day is None:
        if table == key:
            return key in files
        return table in windows and windows[table] is None
    if table not in windows:
        return False
    n = windows[table]
    if n is None:
        return True
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return False
    return d >= today - timedelta(days=n - 1)


def plan(remote: dict[str, dict], local: dict[str, dict], windows: dict[str, int | None] = WINDOWS, today: date | None = None,
         files: tuple[str, ...] = FILES) -> dict[str, list[str]]:
    """What a sync does, from the remote index and the local manifest alone (``local`` lists the files that exist):
    ``download`` (inside the windows, new or changed: a different ETag or size), ``keep`` (unchanged), ``prune``
    (local files outside the windows or gone from the bucket). Lists are sorted so runs are reproducible."""
    today = today or datetime.now(NY_TZ).date()
    download, keep, prune = [], [], []
    wanted = {k for k in remote if in_window(k, windows, today, files)}
    for key in sorted(wanted):
        r, l = remote[key], local.get(key)
        if l and l.get("etag") == r.get("etag") and int(l.get("size") or -1) == int(r.get("size") or -2):
            keep.append(key)
        else:
            download.append(key)
    for key in sorted(local):
        if key not in wanted:
            prune.append(key)
    return {"download": download, "keep": keep, "prune": prune}


def windows_capped(days: int | None, windows: dict[str, int | None] = WINDOWS) -> dict[str, int | None]:
    """The windows with every day-bucketed table capped at ``days`` (``--days``)."""
    if not days:
        return dict(windows)
    return {t: (min(n, days) if n else n) for t, n in windows.items()}


# ---- the manifest ------------------------------------------------------------ #
def load_manifest(dest: Path) -> dict:
    p = Path(dest) / MANIFEST
    m = json.loads(p.read_text()) if p.exists() else {}
    m.setdefault("version", 1)
    m.setdefault("files", {})       # key -> {etag, size, rows, at}
    m.setdefault("pushed", {})      # key -> {sha256, size, at, etag}
    return m


def save_manifest(dest: Path, m: dict) -> None:
    p = Path(dest) / MANIFEST
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(m, indent=0, sort_keys=True))
    os.replace(tmp, p)


def _present(dest: Path, files: dict[str, dict]) -> dict[str, dict]:
    """The manifest entries whose files are still on disk (a deleted file is fetched again)."""
    return {k: v for k, v in files.items() if (Path(dest) / k).is_file()}


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---- transfers --------------------------------------------------------------- #
def download_file(s3, bucket: str, key: str, path: Path) -> dict:
    """Fetch one object whole: a temporary file next to the target, renamed when complete."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    h = hashlib.sha256()
    try:
        resp = s3.get_object(Bucket=bucket, Key=key)
        with open(tmp, "wb") as fh:
            for chunk in iter(lambda: resp["Body"].read(1 << 20), b""):
                fh.write(chunk)
                h.update(chunk)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return {"etag": _etag(resp.get("ETag")), "size": int(resp.get("ContentLength") or path.stat().st_size), "sha256": h.hexdigest()}


def upload_file(s3, bucket: str, key: str, path: Path) -> str:
    ctype = _CONTENT_TYPES.get(Path(path).suffix) or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    with open(path, "rb") as fh:
        resp = s3.put_object(Bucket=bucket, Key=key, Body=fh, ContentType=ctype)
    return _etag(resp.get("ETag")) or ""


def sync(dest: Path, s3=None, bucket: str | None = None, prefixes: list[str] | None = None, prune: bool = False, days: int | None = None,
         threads: int = DEFAULT_THREADS, today: date | None = None, windows: dict[str, int | None] = WINDOWS) -> dict:
    """Bring the bucket's current windows down to ``dest``; returns what happened. Failed downloads are retried by
    botocore; what still fails is reported after the rest, with the manifest saved for what succeeded, so a rerun
    resumes."""
    dest = Path(dest)
    s3 = s3 or client()
    bucket = bucket or bucket_name()
    t0 = time.time()
    m = load_manifest(dest)
    m["files"] = _present(dest, m["files"])
    remote = remote_index(s3, bucket, prefixes)
    w = windows_capped(days, windows)
    p = plan(remote, m["files"], w, today, FILES if not prefixes else tuple(f for f in FILES if f in prefixes))
    if prefixes:        # a partial sync judges only what it looked at
        scope = {x.rstrip("/") for x in prefixes}
        p["prune"] = [k for k in p["prune"] if key_parts(k)[0] in scope]
    errors: dict[str, str] = {}
    nbytes = 0
    lock = threading.Lock()

    def one(key: str):
        nonlocal nbytes
        try:
            got = download_file(s3, bucket, key, dest / key)
        except Exception as exc:
            with lock:
                errors[key] = str(exc)[:300]
            return
        with lock:
            nbytes += got["size"]
            m["files"][key] = {"etag": got["etag"], "size": got["size"], "sha256": got["sha256"], "rows": remote[key].get("rows"), "at": time.time()}

    with ThreadPoolExecutor(max_workers=max(1, threads)) as ex:
        list(ex.map(one, p["download"]))
    for key in p["keep"]:        # the engine's row counts may have arrived since the file did
        if remote[key].get("rows") is not None:
            m["files"][key]["rows"] = remote[key]["rows"]
    pruned = []
    if prune:
        for key in p["prune"]:
            f = dest / key
            if f.is_file():
                f.unlink()
            m["files"].pop(key, None)
            pruned.append(key)
    m["synced_at"] = time.time()
    m["bucket"] = bucket
    m["windows"] = w
    save_manifest(dest, m)
    out = {"downloaded": len(p["download"]) - len(errors), "kept": len(p["keep"]), "pruned": len(pruned), "prunable": len(p["prune"]),
           "bytes": nbytes, "seconds": round(time.time() - t0, 1), "errors": errors, "remote_objects": len(remote)}
    log.info("sync %s: %s", dest, {k: v for k, v in out.items() if k != "errors"})
    if errors:
        raise RuntimeError(f"{len(errors)} of {len(p['download'])} downloads failed: " + "; ".join(f"{k}: {v}" for k, v in list(errors.items())[:5]))
    return out


RUNS_KEY = "runs.json"
RUNS_KEEP = 500


def merge_runs(remote: list[dict], local: list[dict], keep: int = RUNS_KEEP) -> list[dict]:
    """runs.json is appended to by two writers (the engine's compactor every hour, the Action's steps): the union of
    both, one record per (ts, kind, source), in time order, the newest ``keep``."""
    seen: dict[tuple, dict] = {}
    for r in list(remote or []) + list(local or []):
        if isinstance(r, dict):
            seen[(r.get("ts"), r.get("kind"), r.get("source"))] = r
    return sorted(seen.values(), key=lambda r: (r.get("ts") or 0))[-keep:]


def _merge_runs_before_push(s3, bucket: str, path: Path) -> None:
    """Rewrite the local runs.json as the union with the bucket's copy, so a record the engine wrote after our sync
    is not overwritten."""
    try:
        remote = json.loads(s3.get_object(Bucket=bucket, Key=RUNS_KEY)["Body"].read())
    except Exception as exc:  # absent (first push) or unreadable: push ours as it is
        log.info("runs.json: no remote copy to merge (%s)", str(exc)[:120])
        return
    local = json.loads(path.read_text()) if path.exists() else []
    merged = merge_runs(remote if isinstance(remote, list) else [], local if isinstance(local, list) else [])
    tmp = path.with_name(path.name + ".tmp-merge")
    tmp.write_text(json.dumps(merged, indent=0))
    os.replace(tmp, path)


def push(src: Path, prefixes: list[str] | None = None, keys: list[str] | None = None, s3=None, bucket: str | None = None,
         remote_prefix: str = "", force: bool = False, threads: int = DEFAULT_THREADS) -> dict:
    """Upload the files under ``src/<prefix>`` and the named ``src/<key>`` files whose sha256 or size changed since
    they were last pushed (the manifest's ``pushed`` section); ``remote_prefix`` goes in front of every key."""
    src = Path(src)
    s3 = s3 or client()
    bucket = bucket or bucket_name()
    m = load_manifest(src)
    local: list[tuple[str, Path]] = []
    for prefix in prefixes or []:
        d = src / prefix
        if d.is_dir():
            local += [(p.relative_to(src).as_posix(), p) for p in sorted(d.rglob("*")) if p.is_file() and not p.name.startswith(".") and ".tmp-" not in p.name]
        elif d.is_file():
            local.append((d.relative_to(src).as_posix(), d))
    for key in keys or []:
        p = src / key
        if key == RUNS_KEY and p.is_file() and not remote_prefix:
            _merge_runs_before_push(s3, bucket, p)
        if p.is_file():
            local.append((key, p))
        else:
            log.warning("push: %s is not in %s", key, src)
    todo, skipped = [], []
    for rel, path in local:
        rkey = remote_prefix + rel
        digest, size = sha256_of(path), path.stat().st_size
        # unchanged since we last pushed it, or since sync brought it down (a synced file the build did not touch)
        prev = [m["pushed"].get(rkey)] + ([m["files"].get(rel)] if not remote_prefix else [])
        if not force and any(p and p.get("sha256") == digest and int(p.get("size") or -1) == size for p in prev):
            skipped.append(rkey)
            continue
        todo.append((rkey, path, digest, size))
    errors: dict[str, str] = {}
    lock = threading.Lock()

    def one(item):
        rkey, path, digest, size = item
        try:
            etag = upload_file(s3, bucket, rkey, path)
        except Exception as exc:
            with lock:
                errors[rkey] = str(exc)[:300]
            return
        with lock:
            m["pushed"][rkey] = {"sha256": digest, "size": size, "at": time.time(), "etag": etag}
            if rkey in m["files"] or (not remote_prefix and in_window(rkey, WINDOWS, datetime.now(NY_TZ).date())):
                # what sync mirrors is marked as already current, so the next sync does not fetch our own upload
                m["files"][rkey] = {**m["files"].get(rkey, {"rows": None}), "etag": etag, "size": size, "sha256": digest, "at": time.time()}

    with ThreadPoolExecutor(max_workers=max(1, threads)) as ex:
        list(ex.map(one, todo))
    save_manifest(src, m)
    out = {"pushed": [k for k, *_ in todo if k not in errors], "skipped": skipped, "errors": errors}
    log.info("push from %s: %d uploaded, %d unchanged, %d failed", src, len(out["pushed"]), len(skipped), len(errors))
    if errors:
        raise RuntimeError(f"{len(errors)} uploads failed: " + "; ".join(f"{k}: {v}" for k, v in list(errors.items())[:5]))
    return out


def pull(dest: Path, key: str, s3=None, bucket: str | None = None) -> Path:
    """One object into ``dest/<key>``, recorded in the manifest (``stations.json`` before a build, for instance)."""
    dest = Path(dest)
    s3 = s3 or client()
    bucket = bucket or bucket_name()
    got = download_file(s3, bucket, key, dest / key)
    m = load_manifest(dest)
    m["files"][key] = {"etag": got["etag"], "size": got["size"], "sha256": got["sha256"], "rows": m["files"].get(key, {}).get("rows"), "at": time.time()}
    save_manifest(dest, m)
    return dest / key


# ---- coverage ---------------------------------------------------------------- #
def _gz_rows(path: Path) -> int:
    n = 0
    with gzip.open(path, "rb") as fh:
        for _ in fh:
            n += 1
    return max(0, n - 1)


def coverage_days(dest: Path, min_rows: int = FULL_DAY_ROWS) -> list[str]:
    """Days whose ``arrivals_all`` file holds at least ``min_rows`` rows (a full day of every stop is ~250 k): the
    engine's row count from the manifest when it has one, else the file's own. These count as fully observed days
    for the station reports' coverage (the way the archive's backfilled days did)."""
    dest = Path(dest)
    d = dest / "arrivals_all"
    if not d.exists():
        return []
    files = load_manifest(dest)["files"]
    out = []
    for f in sorted(d.glob("*.csv.gz")):
        day = f.name[:10]
        if not _DAY_RE.match(f.name):
            continue
        rows = (files.get(f"arrivals_all/{f.name}") or {}).get("rows")
        if rows is None:
            try:
                rows = _gz_rows(f)
            except Exception as exc:
                log.warning("coverage: %s unreadable (%s)", f, exc)
                continue
        if int(rows) >= min_rows:
            out.append(day)
    return out


def coverage_intervals(dest: Path, days: int | None = 7, max_gap_sec: float = SNAPSHOT_GAP_SEC) -> list[tuple[float, float]]:
    """Contiguous polling intervals from ``snapshots/<day>.csv.gz`` (columns feed, fetched_at, feed_ts, ...): the
    last ``days`` files, any feed, split where polls are further apart than ``max_gap_sec`` — the rule of
    ``Store.coverage_intervals``, applied to the engine's poll log instead of the local store."""
    import pandas as pd
    d = Path(dest) / "snapshots"
    if not d.exists():
        return []
    files = sorted(f for f in d.glob("*.csv.gz") if _DAY_RE.match(f.name))
    if days:
        files = files[-days:]
    ts: set[float] = set()
    for f in files:
        try:
            col = pd.read_csv(f, usecols=["fetched_at"])["fetched_at"]
        except Exception as exc:
            log.warning("coverage: %s unreadable (%s)", f, exc)
            continue
        ts |= set(float(x) for x in col.dropna().tolist())
    out: list[tuple[float, float]] = []
    for t in sorted(ts):
        if out and t - out[-1][1] <= max_gap_sec:
            out[-1] = (out[-1][0], t)
        else:
            out.append((t, t))
    return [(a, b) for a, b in out if b > a]


def day_intervals(days: list[str]) -> list[tuple[float, float]]:
    """A full New York day per date, as (start_ts, end_ts)."""
    out = []
    for day in days:
        try:
            d0 = datetime.fromisoformat(day).replace(tzinfo=NY_TZ)
        except ValueError:
            continue
        out.append((d0.timestamp(), (d0 + timedelta(days=1)).timestamp()))
    return out


def merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Overlapping intervals joined, so coverage fractions never count a minute twice."""
    out: list[tuple[float, float]] = []
    for a, b in sorted((float(a), float(b)) for a, b in intervals if b > a):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def build_coverage(dest: Path, snapshot_days: int | None = 7) -> list[tuple[float, float]]:
    """What the site build passes to the analyses when it reads a mirror: the fully observed days as whole-day
    intervals, plus the exact polling intervals of the last days from the poll log, merged."""
    return merge_intervals(day_intervals(coverage_days(dest)) + coverage_intervals(dest, snapshot_days))


# ---- status ------------------------------------------------------------------ #
def status(dest: Path | None = None, s3=None, bucket: str | None = None) -> dict:
    out: dict = {}
    if s3 is not None or os.environ.get("R2_ACCESS_KEY_ID"):
        s3 = s3 or client()
        bucket = bucket or bucket_name()
        remote = remote_index(s3, bucket)
        tables: dict[str, dict] = {}
        for key, meta in remote.items():
            t, day = key_parts(key)
            e = tables.setdefault(t, {"objects": 0, "bytes": 0, "days": 0, "first": None, "last": None, "rows": 0})
            e["objects"] += 1
            e["bytes"] += meta["size"]
            if day:
                e["days"] += 1
                e["first"] = day if e["first"] is None or day < e["first"] else e["first"]
                e["last"] = day if e["last"] is None or day > e["last"] else e["last"]
                e["rows"] += int(meta.get("rows") or 0)
        out["remote"] = {"bucket": bucket, "objects": len(remote), "bytes": sum(v["size"] for v in remote.values()), "tables": tables}
    if dest is not None and (Path(dest) / MANIFEST).exists():
        m = load_manifest(Path(dest))
        files = _present(Path(dest), m["files"])
        cov = coverage_days(Path(dest))
        out["local"] = {"dest": str(dest), "files": len(files), "bytes": sum(int(v.get("size") or 0) for v in files.values()),
                        "synced_at": datetime.fromtimestamp(m["synced_at"], NY_TZ).isoformat() if m.get("synced_at") else None,
                        "pushed": len(m["pushed"]), "full_days": len(cov), "first_full_day": cov[0] if cov else None, "last_full_day": cov[-1] if cov else None,
                        "tables": sorted({key_parts(k)[0] for k in files})}
    return out


# ---- CLI --------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="bring the bucket's windows down to a directory")
    s.add_argument("--dest", default="mirror")
    s.add_argument("--prefix", action="append", help="only these tables / top-level files (default: every table with a window)")
    s.add_argument("--days", type=int, default=None, help="cap every table's window at this many days")
    s.add_argument("--prune", action="store_true", help="delete local files outside the windows or gone from the bucket")
    s.add_argument("--threads", type=int, default=DEFAULT_THREADS)
    p = sub.add_parser("push", help="upload changed files")
    p.add_argument("--src", default="mirror")
    p.add_argument("--prefix", action="append", default=[], help="a directory under --src, every file in it")
    p.add_argument("--key", action="append", default=[], help="a single file under --src")
    p.add_argument("--remote-prefix", default="", help="put in front of every key in the bucket")
    p.add_argument("--force", action="store_true", help="upload even when unchanged since the last push")
    u = sub.add_parser("pull", help="fetch one object")
    u.add_argument("--dest", default="mirror")
    u.add_argument("--key", required=True)
    t = sub.add_parser("status", help="what the bucket and the local mirror hold")
    t.add_argument("--dest", default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if args.cmd == "sync":
        out = sync(Path(args.dest), prefixes=args.prefix, prune=args.prune, days=args.days, threads=args.threads)
    elif args.cmd == "push":
        if not args.prefix and not args.key:
            ap.error("push needs --prefix or --key")
        out = push(Path(args.src), prefixes=args.prefix, keys=args.key, remote_prefix=args.remote_prefix, force=args.force)
    elif args.cmd == "pull":
        out = {"path": str(pull(Path(args.dest), args.key))}
    else:
        out = status(Path(args.dest) if args.dest else None)
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
