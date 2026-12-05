"""The static schedule that covers the service date: fetched when it changed, cached by version, selected.

    python -m pipeline.gtfs ensure --cache data/gtfs [--service-date YYYY-MM-DD] [--push] [--link data/gtfs_subway.zip]
    python -m pipeline.gtfs list   --cache data/gtfs

The MTA publishes the next period's ``gtfs_subway.zip`` a day or more before it starts; a build that downloads
"the" schedule on the last day of the old period gets a timetable with no service for today (Oct 31 2026: an empty
timetable and a failed model). ``ensure`` keeps every version it has seen in ``<cache>/<feed_version>.zip`` with
its calendar span in ``index.json``, fetches the published file only when its ETag or Last-Modified changed
(conditional GET), and picks, among the versions whose span covers the service date (now - 3 h, the way
``client_export`` computes it), the most recently fetched one. When none covers it, ``gtfs_supplemented.zip`` is
tried the same way; failing that, the newest version by start date is used and the warning goes to
``<cache>/status.json`` for the site build's status. The chosen path is printed, so a shell can take it.
``--push`` uploads versions the bucket does not have yet to ``gtfs/<version>.zip`` (``pipeline.mirror.push``);
``--link`` keeps ``data/gtfs_subway.zip`` pointing at the selection for anything that still reads that path.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from mta_delay_insights import config
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS

log = logging.getLogger("gtfs")

INDEX = "index.json"
STATUS = "status.json"
SOURCES = ("subway", "subway_supplemented")
SERVICE_DAY_LAG_H = 3           # the service date rolls over at 03:00, as the client export's does
_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def service_date(now: datetime | None = None) -> date:
    now = now or datetime.now(NY_TZ)
    return (now.astimezone(NY_TZ) - timedelta(hours=SERVICE_DAY_LAG_H)).date()


def load_index(cache: Path) -> dict:
    p = Path(cache) / INDEX
    idx = json.loads(p.read_text()) if p.exists() else {}
    idx.setdefault("versions", {})      # name -> {file, feed_version, start, end, fetched_at, source, sha256, size, etag, last_modified, pushed}
    idx.setdefault("sources", {})       # source key -> {etag, last_modified, checked_at, version, url}
    return idx


def save_index(cache: Path, idx: dict) -> None:
    p = Path(cache) / INDEX
    tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(idx, indent=1, sort_keys=True))
    os.replace(tmp, p)


def version_name(zip_bytes: bytes, span: tuple[date, date]) -> str:
    """``feed_version`` from feed_info.txt (made safe for a file name), else ``<start>_<end>``."""
    try:
        fi = StaticGTFS._read_tables(zip_bytes, ["feed_info.txt"]).get("feed_info.txt")
        if fi is not None and len(fi) and "feed_version" in fi.columns:
            v = str(fi.iloc[0]["feed_version"]).strip()
            if v and v.lower() != "nan":
                return _NAME_RE.sub("-", v).strip("-.") or f"{span[0]}_{span[1]}"
    except Exception as exc:
        log.info("feed_info not read: %s", exc)
    return f"{span[0]}_{span[1]}"


def fetch(source: str, cache: Path, idx: dict, timeout: int = 180, session: requests.Session | None = None) -> dict | None:
    """Conditional GET of one published feed. Returns the version record of a new file, None when the published file
    is the one already cached (304, or the same bytes). Network failures raise."""
    cache = Path(cache)
    url = config.STATIC_GTFS_URLS[source]
    prev = idx["sources"].get(source) or {}
    headers = {}
    if prev.get("etag"):
        headers["If-None-Match"] = prev["etag"]
    if prev.get("last_modified"):
        headers["If-Modified-Since"] = prev["last_modified"]
    resp = (session or requests).get(url, headers=headers, timeout=timeout)
    checked = datetime.now(NY_TZ).isoformat()
    if resp.status_code == 304:
        idx["sources"][source] = {**prev, "checked_at": checked, "url": url}
        log.info("%s unchanged (304)", source)
        return None
    resp.raise_for_status()
    data = resp.content
    digest = hashlib.sha256(data).hexdigest()
    src_rec = {"etag": resp.headers.get("ETag"), "last_modified": resp.headers.get("Last-Modified"), "checked_at": checked, "url": url,
               "version": prev.get("version")}
    same = next((n for n, v in idx["versions"].items() if v.get("sha256") == digest), None)
    if same:
        src_rec["version"] = same
        idx["sources"][source] = src_rec
        log.info("%s: the published file is version %s, already cached", source, same)
        return None
    span = StaticGTFS.calendar_span(data)
    name = version_name(data, span)
    prev_v = idx["versions"].get(name)
    if prev_v and (prev_v.get("start"), prev_v.get("end")) != (span[0].isoformat(), span[1].isoformat()):
        name = f"{name}_{digest[:8]}"       # a republished version string over a different period keeps both
    f = cache / f"{name}.zip"
    tmp = f.with_name(f.name + f".tmp-{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, f)
    rec = {"file": f.name, "feed_version": name, "start": span[0].isoformat(), "end": span[1].isoformat(), "fetched_at": time.time(),
           "fetched_iso": checked, "source": source, "sha256": digest, "size": len(data), "etag": resp.headers.get("ETag"),
           "last_modified": resp.headers.get("Last-Modified"), "pushed": False}
    idx["versions"][name] = rec
    src_rec["version"] = name
    idx["sources"][source] = src_rec
    log.info("%s: new version %s (%s..%s, %.1f MB)", source, name, rec["start"], rec["end"], len(data) / 1e6)
    return rec


def select(versions: dict[str, dict], sd: date, cache: Path | None = None) -> tuple[str | None, str | None]:
    """(version name, warning): the most recently fetched version whose span covers ``sd`` and, when ``cache`` is given
    so the files can be read, whose calendar has service that day (a stray early row in a next period's calendar.txt
    must not pass it off as today's); else the newest by start date with a warning; (None, warning) with nothing."""
    covering = [(n, v) for n, v in versions.items() if v.get("start") and v.get("end") and v["start"] <= sd.isoformat() <= v["end"]]
    covering.sort(key=lambda nv: (float(nv[1].get("fetched_at") or 0), nv[0]), reverse=True)
    for name, v in covering:
        if cache is None:
            return name, None
        try:
            if StaticGTFS.calendar_covers(Path(cache) / v.get("file", f"{name}.zip"), sd):
                return name, None
            log.info("%s spans %s..%s but has no service on %s", name, v["start"], v["end"], sd)
        except Exception as exc:
            log.warning("%s not checked for service on %s: %s", name, sd, exc)
    if not versions:
        return None, f"no cached schedule covers {sd} and none could be fetched"
    name = max(versions.items(), key=lambda nv: (nv[1].get("start") or "", float(nv[1].get("fetched_at") or 0)))[0]
    v = versions[name]
    return name, f"no cached schedule covers {sd}: using {name} ({v.get('start')}..{v.get('end')}); its timetable may be empty for today"


def ensure(cache: Path, sd: date | None = None, push: bool = False, link: Path | None = None, sources: tuple[str, ...] = SOURCES,
           session: requests.Session | None = None, offline_ok: bool = True) -> dict:
    """Fetch what changed, pick the version for the service date, write ``status.json``; returns the selection
    (``path``, ``version``, ``start``, ``end``, ``warning``, ``fetched``). Offline with a cache, the cache decides."""
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    sd = sd or service_date()
    idx = load_index(cache)
    for name, v in list(idx["versions"].items()):      # a version whose file went away is forgotten
        if not (cache / v.get("file", f"{name}.zip")).exists():
            idx["versions"].pop(name)
    if link and Path(link).is_file() and not Path(link).is_symlink():
        adopt(cache, idx, Path(link))
    fetched: list[str] = []
    errors: dict[str, str] = {}
    try:
        rec = fetch(sources[0], cache, idx, session=session)
        if rec:
            fetched.append(rec["feed_version"])
    except Exception as exc:
        errors[sources[0]] = str(exc)[:300]
        log.warning("%s not fetched: %s", sources[0], exc)
        if not idx["versions"] or not offline_ok:
            raise
    name, warning = select(idx["versions"], sd, cache)
    if warning and len(sources) > 1:
        # the regular feed has no version for today: the supplemented one (planned changes for the coming weeks) may
        try:
            rec = fetch(sources[1], cache, idx, session=session)
            if rec:
                fetched.append(rec["feed_version"])
        except Exception as exc:
            errors[sources[1]] = str(exc)[:300]
            log.warning("%s not fetched: %s", sources[1], exc)
        name, warning = select(idx["versions"], sd, cache)
    if name is None:
        save_index(cache, idx)
        raise SystemExit(f"no static GTFS available: {warning}; errors: {errors}")
    v = idx["versions"][name]
    path = cache / v["file"]
    sel = {"path": str(path), "version": name, "start": v["start"], "end": v["end"], "source": v.get("source"), "service_date": sd.isoformat(),
           "selected_at": datetime.now(NY_TZ).isoformat(), "fetched": fetched, "warning": warning, "errors": errors,
           "versions": {n: {k: x.get(k) for k in ("start", "end", "source", "fetched_iso", "pushed")} for n, x in sorted(idx["versions"].items())}}
    if warning:
        log.warning(warning)
    if push:
        sel["pushed"] = push_versions(cache, idx)
    idx["selected"] = {k: sel[k] for k in ("path", "version", "start", "end", "service_date", "selected_at", "warning")}
    save_index(cache, idx)
    status_path = cache / STATUS
    status_path.write_text(json.dumps(sel, indent=1, default=str))
    if link:
        link_selected(path, Path(link))
    return sel


def adopt(cache: Path, idx: dict, path: Path) -> str | None:
    """A schedule file already in use (``data/gtfs_subway.zip`` before the cache existed) becomes a cached version,
    dated by its modification time, so the selection can still prefer it; returns the version name."""
    try:
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if any(v.get("sha256") == digest for v in idx["versions"].values()):
            return None
        span = StaticGTFS.calendar_span(data)
        name = version_name(data, span)
        if name in idx["versions"]:
            name = f"{name}_{digest[:8]}"
        f = cache / f"{name}.zip"
        shutil.copyfile(path, f)
        mtime = path.stat().st_mtime
        idx["versions"][name] = {"file": f.name, "feed_version": name, "start": span[0].isoformat(), "end": span[1].isoformat(), "fetched_at": mtime,
                                 "fetched_iso": datetime.fromtimestamp(mtime, NY_TZ).isoformat(), "source": "adopted", "sha256": digest,
                                 "size": len(data), "etag": None, "last_modified": None, "pushed": False}
        log.info("adopted %s as version %s (%s..%s)", path, name, span[0], span[1])
        return name
    except Exception as exc:
        log.warning("%s not adopted into the cache: %s", path, exc)
        return None


def push_versions(cache: Path, idx: dict) -> list[str]:
    """Upload the cached versions the bucket does not have yet, as ``gtfs/<version>.zip``."""
    from . import mirror
    todo = [n for n, v in idx["versions"].items() if not v.get("pushed")]
    if not todo:
        return []
    out = mirror.push(Path(cache), keys=[idx["versions"][n]["file"] for n in todo], remote_prefix="gtfs/")
    done = []
    for n in todo:
        if "gtfs/" + idx["versions"][n]["file"] in out["pushed"] or "gtfs/" + idx["versions"][n]["file"] in out["skipped"]:
            idx["versions"][n]["pushed"] = True
            done.append(n)
    return done


def link_selected(path: Path, link: Path) -> None:
    """``data/gtfs_subway.zip`` -> the selected version: a symlink, or a copy where links are not an option."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(os.path.relpath(path.resolve(), link.resolve().parent))
    except OSError:
        shutil.copyfile(path, link)


def list_versions(cache: Path) -> list[dict]:
    idx = load_index(Path(cache))
    sel = (idx.get("selected") or {}).get("version")
    return [{"version": n, **{k: v.get(k) for k in ("start", "end", "source", "fetched_iso", "size", "pushed")}, "selected": n == sel}
            for n, v in sorted(idx["versions"].items(), key=lambda nv: (nv[1].get("start") or "", nv[0]))]


class GTFSCache:
    """Resolve and cache ``StaticGTFS`` schedules per service date from a multi-pick ``cache_dir``.

    Uses :func:`select` to pick the covering GTFS zip for each ``service_date`` (reading ``index.json`` plus any
    unindexed ``*.zip`` files in ``cache_dir``), and keeps an in-memory LRU cache of loaded ``StaticGTFS`` instances
    so multi-month training and bundling load each pick once. Callable directly as ``cache(sd) -> StaticGTFS``.
    """

    def __init__(self, cache_dir: str | Path | None, fallback_zip: str | Path | StaticGTFS | None = None,
                 max_cached: int | None = None):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.fallback_zip = fallback_zip
        self.max_cached = max_cached
        self._lock = threading.RLock()
        self._versions: dict[str, dict] = {}
        self._loaded: OrderedDict[Path, StaticGTFS] = OrderedDict()
        self._fallback_static: StaticGTFS | None = fallback_zip if isinstance(fallback_zip, StaticGTFS) else None
        self._date_to_path: dict[date, Path | None] = {}
        self.warnings: dict[date, str] = {}
        self._scan()

    def _scan(self) -> None:
        self._versions = {}
        if self.cache_dir is None or not self.cache_dir.exists():
            return
        idx = load_index(self.cache_dir)
        known_files: set[str] = set()
        for name, v in idx.get("versions", {}).items():
            fname = v.get("file", f"{name}.zip")
            if (self.cache_dir / fname).exists():
                self._versions[name] = dict(v, file=fname)
                known_files.add(fname)
        # Also discover any zip files placed in cache_dir that are not yet listed in index.json
        for p in sorted(self.cache_dir.glob("*.zip")):
            if p.name in known_files:
                continue
            try:
                span = StaticGTFS.calendar_span(p)
            except Exception as exc:
                log.warning("skipping unindexed %s: %s", p, exc)
                continue
            name = p.stem
            while name in self._versions:
                name = f"{name}_file"
            self._versions[name] = {
                "file": p.name, "feed_version": name,
                "start": span[0].isoformat(), "end": span[1].isoformat(),
                "fetched_at": p.stat().st_mtime, "source": "local",
            }
            known_files.add(p.name)

    def _load_path(self, path: Path) -> StaticGTFS:
        key = path.resolve()
        hit = self._loaded.get(key)
        if hit is not None:
            self._loaded.move_to_end(key)
            return hit
        static = StaticGTFS.load(key)
        self._loaded[key] = static
        if self.max_cached is not None and len(self._loaded) > self.max_cached:
            self._loaded.popitem(last=False)
        return static

    def _select_for_date(self, sd: date) -> tuple[Path | None, str | None]:
        """Choose the path covering ``sd``, using already-loaded ``StaticGTFS`` objects before touching disk."""
        if not self._versions or self.cache_dir is None:
            return None, f"no cached schedule covers {sd}"
        # Fast path: check candidates in select() order using loaded StaticGTFS when available
        iso = sd.isoformat()
        covering = [(n, v) for n, v in self._versions.items()
                    if v.get("start") and v.get("end") and v["start"] <= iso <= v["end"]]
        covering.sort(key=lambda nv: (float(nv[1].get("fetched_at") or 0), nv[0]), reverse=True)
        for name, v in covering:
            p = (self.cache_dir / v.get("file", f"{name}.zip")).resolve()
            loaded = self._loaded.get(p)
            if loaded is not None:
                if loaded.covers(sd):
                    return p, None
                continue
            try:
                if StaticGTFS.calendar_covers(p, sd):
                    return p, None
            except Exception as exc:
                log.warning("%s not checked for service on %s: %s", name, sd, exc)
        # Fall back to select() for the standard fallback choice and warning message
        name, warning = select(self._versions, sd, cache=self.cache_dir)
        if name is None:
            return None, warning
        return (self.cache_dir / self._versions[name].get("file", f"{name}.zip")).resolve(), warning

    def path_for(self, sd: date) -> Path | None:
        """Resolved zip path chosen for ``sd`` (or None when falling back to an in-memory ``StaticGTFS``)."""
        with self._lock:
            if sd in self._date_to_path:
                return self._date_to_path[sd]
            p, warning = self._select_for_date(sd)
            if warning and self.fallback_zip is not None:
                if isinstance(self.fallback_zip, StaticGTFS):
                    if p is None or self.fallback_zip.covers(sd):
                        self._date_to_path[sd] = None
                        if not self.fallback_zip.covers(sd):
                            self.warnings[sd] = warning
                        return None
                else:
                    fb = Path(self.fallback_zip).resolve()
                    if fb.exists():
                        fb_loaded = self._loaded.get(fb)
                        fb_covers = fb_loaded.covers(sd) if fb_loaded is not None else StaticGTFS.calendar_covers(fb, sd)
                        if p is None or fb_covers:
                            self._date_to_path[sd] = fb
                            if not fb_covers:
                                self.warnings[sd] = warning
                            return fb
            if warning:
                self.warnings[sd] = warning
            self._date_to_path[sd] = p
            return p

    def static_for(self, sd: date) -> StaticGTFS:
        """Return the loaded ``StaticGTFS`` covering ``sd``, loading each underlying zip at most once."""
        with self._lock:
            p = self.path_for(sd)
            if p is not None:
                return self._load_path(p)
            if self._fallback_static is not None:
                return self._fallback_static
            if self.fallback_zip is not None and not isinstance(self.fallback_zip, StaticGTFS):
                fb = Path(self.fallback_zip).resolve()
                if fb.exists():
                    return self._load_path(fb)
            raise FileNotFoundError(f"no GTFS schedule available in {self.cache_dir} for {sd}")

    def __call__(self, sd: date) -> StaticGTFS:
        return self.static_for(sd)

    @property
    def loaded_count(self) -> int:
        with self._lock:
            return len(self._loaded)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("ensure", help="fetch what changed and print the path of the version covering the service date")
    e.add_argument("--cache", default="data/gtfs")
    e.add_argument("--service-date", default=None, help="YYYY-MM-DD (default: now - 3 h, New York)")
    e.add_argument("--push", action="store_true", help="upload new versions to the bucket as gtfs/<version>.zip")
    e.add_argument("--link", default=None, help="keep this path (data/gtfs_subway.zip) pointing at the selection")
    e.add_argument("--no-supplemented", action="store_true", help="do not fall back to gtfs_supplemented.zip")
    ls = sub.add_parser("list", help="the cached versions")
    ls.add_argument("--cache", default="data/gtfs")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if args.cmd == "list":
        print(json.dumps(list_versions(Path(args.cache)), indent=1))
        return 0
    sd = date.fromisoformat(args.service_date) if args.service_date else None
    sel = ensure(Path(args.cache), sd, push=args.push, link=Path(args.link) if args.link else None,
                 sources=SOURCES[:1] if args.no_supplemented else SOURCES)
    print(sel["path"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
