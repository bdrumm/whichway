"""The parallel-run report: the engine (cloud) against this Mac's store and the ``data`` branch, per day and table.

    python -m pipeline.compare_sources --cloud https://whichway-engine.<acct>.workers.dev --db data/mta.sqlite \\
        --branch origin/data --days 7 --out docs/engine_compare.md
    python -m pipeline.compare_sources --cloud-dir data/cloud --db data/mta.sqlite --days 7 --criteria

The cloud is read from the Worker (``<URL>/data/day/<table>/<day>.csv.gz``, ``<URL>/data/alerts/<day>.json.gz``,
``<URL>/data/manifest.json``) or from a local directory in the bucket's layout (``--cloud-dir``, e.g. a mirror).
The Mac is the store, bucketed per New York day like the export (``pipeline/export_store_days.py``); the branch
is read from git (``--branch``) or a directory (``--branch-dir``). Per day: row counts per table for the three
sources; polls per feed (cloud ``snapshots/`` vs the store); at shared (trip_key, stop_id) keys of
``arrivals_all`` the ``arrival_ts`` delta cloud − Mac (median, p90 of |delta|, share within 30 s) and the keys
on one side only, for every stop and for the stops of interest; the dwells and holds key overlap; alerts rows;
the compaction lag (``manifest.written_ts − day end``). ``--criteria`` prints PASS/FAIL against the cutover
criteria (polls ≥ 2,800/feed/day; arrivals_all within 3 % of the Mac; ≥ 99 % of shared keys within 30 s and
median |delta| ≤ 5 s; dwells within 5 %; holds ≥ 95 % overlap; a day final by 05:30 the next morning) and
exits 1 on a FAIL. One dated section is appended to ``--out`` per run.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from mta_delay_insights.collect.dwells import HOLD_SEC
from mta_delay_insights.sources.gtfs_static import NY_TZ

from . import lib
from .export_store_days import day_bounds, open_store, read_day
from .seed_merge import DirSource, GitSource, read_csv

TABLES = ["arrivals_all", "arrivals", "dwells_all", "dwells", "holds", "eta_samples", "segment_runs", "snapshots", "alerts"]
CRITERIA = {"polls_per_feed": 2800, "arrivals_pct": 3.0, "within_30_share": 0.99, "median_abs_sec": 5.0,
            "dwells_pct": 5.0, "holds_overlap": 0.95, "final_by_sec": 5.5 * 3600}
KEY = ["trip_key", "stop_id"]


# ---- sources ------------------------------------------------------------------ #
class DayFiles:
    """Day files from a bucket-layout directory or a branch (seed_merge's DirSource/GitSource)."""

    def __init__(self, src, label: str):
        self.src, self.label = src, label
        self._files: set[str] | None = None

    def files(self) -> set[str]:
        if self._files is None:
            self._files = set(self.src.files())
        return self._files

    def _read(self, path: str) -> bytes | None:
        return self.src.read(path) if path in self.files() else None

    def day_csv(self, table: str, day: str) -> pd.DataFrame | None:
        data = self._read(f"{table}/{day}.csv.gz")
        return None if data is None else read_csv(data, None)

    def day_alerts(self, day: str) -> list[dict] | None:
        data = self._read(f"alerts/{day}.json.gz")
        return None if data is None else json.loads(gzip.decompress(data))

    def manifest(self) -> dict | None:
        data = self._read("manifest.json")
        return None if data is None else json.loads(data)


class CloudHTTP:
    """Day files served by the engine Worker."""

    def __init__(self, base: str, timeout: float = 60.0):
        self.base, self.timeout, self.label = base.rstrip("/"), timeout, base

    def _get(self, path: str) -> bytes | None:
        try:
            with urllib.request.urlopen(f"{self.base}{path}", timeout=self.timeout) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def day_csv(self, table: str, day: str) -> pd.DataFrame | None:
        data = self._get(f"/data/day/{table}/{day}.csv.gz")
        return None if data is None else read_csv(data, None)

    def day_alerts(self, day: str) -> list[dict] | None:
        data = self._get(f"/data/alerts/{day}.json.gz")
        return None if data is None else json.loads(gzip.decompress(data))

    def manifest(self) -> dict | None:
        data = self._get("/data/manifest.json")
        return None if data is None else json.loads(data)


class MacStore:
    """The store, bucketed per New York day and derived into the branch's tables like the export."""

    def __init__(self, db: str | Path, stops: set[str] | None):
        self.con, self.stops, self.label = open_store(db), stops, str(db)
        self._cache: dict[tuple[str, str], pd.DataFrame] = {}

    def _base(self, table: str, day: str) -> pd.DataFrame:
        k = (table, day)
        if k not in self._cache:
            self._cache[k] = read_day(self.con, table, day)
        return self._cache[k]

    def day_csv(self, table: str, day: str) -> pd.DataFrame | None:
        if table == "arrivals_all":
            return self._base("arrivals", day)
        if table == "arrivals":
            a = self._base("arrivals", day)
            return None if self.stops is None or a.empty else a[a["stop_id"].isin(self.stops)]
        if table == "dwells_all":
            return self._base("dwells", day)
        if table == "dwells":
            d = self._base("dwells", day)
            return None if self.stops is None or d.empty else d[d["stop_id"].isin(self.stops)]
        if table == "holds":
            d = self._base("dwells", day)
            return d if d.empty else d[d["dwell_sec"] >= HOLD_SEC]
        if table in ("eta_samples", "snapshots"):
            return self._base(table, day)
        return None  # the store keeps no segment runs

    def day_alerts(self, day: str) -> list[dict] | None:
        a = self._base("alerts", day)
        return a.to_dict(orient="records")

    def manifest(self) -> dict | None:
        return None

    def forget(self, day: str) -> None:
        for k in [k for k in self._cache if k[1] == day]:
            del self._cache[k]


# ---- the comparison ------------------------------------------------------------ #
def _n(df) -> int | None:
    if df is None:
        return None
    return len(df)


def _polls(df: pd.DataFrame | None) -> dict[str, int]:
    if df is None or df.empty or "feed" not in df.columns:
        return {}
    return {str(k): int(v) for k, v in df.groupby("feed").size().items()}


def arrival_deltas(cloud: pd.DataFrame | None, mac: pd.DataFrame | None, stops: set[str] | None = None) -> dict:
    """arrival_ts cloud − Mac at shared (trip_key, stop_id) keys, and the keys on one side only."""
    if cloud is None or mac is None:
        return {"shared": 0, "only_cloud": _n(cloud), "only_mac": _n(mac), "median": None, "median_abs": None, "p90_abs": None, "within_30": None}
    c, m = cloud[KEY + ["arrival_ts"]], mac[KEY + ["arrival_ts"]]
    if stops is not None:
        c, m = c[c["stop_id"].isin(stops)], m[m["stop_id"].isin(stops)]
    j = c.merge(m, on=KEY, how="outer", suffixes=("_cloud", "_mac"), indicator=True)
    both = j[j["_merge"] == "both"]
    delta = (both["arrival_ts_cloud"].astype(float) - both["arrival_ts_mac"].astype(float))
    out = {"shared": int(len(both)), "only_cloud": int((j["_merge"] == "left_only").sum()), "only_mac": int((j["_merge"] == "right_only").sum())}
    if len(both):
        out.update({"median": round(float(delta.median()), 1), "median_abs": round(float(delta.abs().median()), 1),
                    "p90_abs": round(float(delta.abs().quantile(0.9)), 1), "within_30": round(float((delta.abs() <= 30).mean()), 4)})
    else:
        out.update({"median": None, "median_abs": None, "p90_abs": None, "within_30": None})
    return out


def key_overlap(cloud: pd.DataFrame | None, mac: pd.DataFrame | None) -> dict:
    if cloud is None or mac is None:
        return {"cloud": _n(cloud), "mac": _n(mac), "shared": 0, "overlap": None}
    ck = set(map(tuple, cloud[KEY].astype(str).values.tolist())) if len(cloud) else set()
    mk = set(map(tuple, mac[KEY].astype(str).values.tolist())) if len(mac) else set()
    shared = len(ck & mk)
    return {"cloud": len(ck), "mac": len(mk), "shared": shared, "overlap": round(shared / len(mk), 4) if mk else None}


def compaction_lag(manifest: dict | None, day: str) -> dict:
    out = {}
    if not manifest:
        return out
    _, end = day_bounds(day)
    for table, info in (manifest.get("days") or {}).get(day, {}).items():
        wt = info.get("written_ts")
        out[table] = {"written_ts": wt, "lag_sec": None if wt is None else round(float(wt) - end), "final": bool(info.get("final"))}
    return out


def compare(cloud, mac, branch, days: list[str], stops: set[str] | None) -> dict:
    rep = {"days": days, "counts": {}, "polls": {}, "arrivals": {}, "overlap": {}, "lag": {},
           "labels": {"cloud": getattr(cloud, "label", "?"), "mac": getattr(mac, "label", "?") if mac else None,
                      "branch": getattr(branch, "label", "?") if branch else None}}
    manifest = cloud.manifest()
    for day in days:
        frames = {}
        counts = {}
        for table in TABLES:
            row = {}
            for name, src in (("cloud", cloud), ("mac", mac), ("branch", branch)):
                if src is None:
                    row[name] = None
                    continue
                if table == "alerts":
                    rows = src.day_alerts(day)
                    row[name] = None if rows is None else len(rows)
                else:
                    df = src.day_csv(table, day)
                    frames[(name, table)] = df
                    row[name] = _n(df)
            counts[table] = row
        rep["counts"][day] = counts
        feeds = sorted(set(_polls(frames.get(("cloud", "snapshots")))) | set(_polls(frames.get(("mac", "snapshots")))))
        cp, mp = _polls(frames.get(("cloud", "snapshots"))), _polls(frames.get(("mac", "snapshots")))
        rep["polls"][day] = {f: {"cloud": cp.get(f), "mac": mp.get(f)} for f in feeds}
        ca, ma = frames.get(("cloud", "arrivals_all")), frames.get(("mac", "arrivals_all"))
        rep["arrivals"][day] = {"all": arrival_deltas(ca, ma), "interest": arrival_deltas(ca, ma, stops) if stops else None}
        rep["overlap"][day] = {"dwells": key_overlap(frames.get(("cloud", "dwells_all")), frames.get(("mac", "dwells_all"))),
                               "holds": key_overlap(frames.get(("cloud", "holds")), frames.get(("mac", "holds")))}
        rep["lag"][day] = compaction_lag(manifest, day)
        if mac is not None and hasattr(mac, "forget"):
            mac.forget(day)
    return rep


# ---- criteria ---------------------------------------------------------------- #
def _pct(a: int | None, b: int | None) -> float | None:
    if a is None or not b:
        return None
    return abs(a - b) / b * 100


def criteria(rep: dict) -> list[tuple[str, bool, str]]:
    """(name, pass, detail) per criterion over every day of the report; a day the cloud lacks fails."""
    out = []
    days = rep["days"]
    # polls
    bad = []
    for day in days:
        feeds = rep["polls"][day]
        if not feeds:
            bad.append(f"{day}: no cloud snapshots")
            continue
        low = {f: v["cloud"] for f, v in feeds.items() if (v["cloud"] or 0) < CRITERIA["polls_per_feed"]}
        if low:
            bad.append(f"{day}: " + ", ".join(f"{f}={n or 0}" for f, n in sorted(low.items())))
    out.append(("polls ≥ %d per feed per day" % CRITERIA["polls_per_feed"], not bad, "; ".join(bad) or "every feed, every day"))
    # arrivals_all within 3 %
    bad, worst = [], 0.0
    for day in days:
        c = rep["counts"][day]["arrivals_all"]
        p = _pct(c["cloud"], c["mac"])
        if p is None:
            bad.append(f"{day}: cloud={c['cloud']} mac={c['mac']}")
        else:
            worst = max(worst, p)
            if p > CRITERIA["arrivals_pct"]:
                bad.append(f"{day}: {p:.1f} % off ({c['cloud']} vs {c['mac']})")
    out.append((f"arrivals_all within {CRITERIA['arrivals_pct']:.0f} % of the Mac", not bad, "; ".join(bad) or f"worst day {worst:.1f} %"))
    # shared keys
    bad = []
    for day in days:
        a = rep["arrivals"][day]["all"]
        if not a["shared"]:
            bad.append(f"{day}: no shared keys")
        elif a["within_30"] < CRITERIA["within_30_share"] or a["median_abs"] > CRITERIA["median_abs_sec"]:
            bad.append(f"{day}: within 30 s {a['within_30']:.3f}, median |delta| {a['median_abs']} s")
    out.append((f"≥ {CRITERIA['within_30_share']:.0%} of shared keys within 30 s and median |delta| ≤ {CRITERIA['median_abs_sec']:.0f} s",
                not bad, "; ".join(bad) or "every day"))
    # dwells within 5 %
    bad = []
    for day in days:
        c = rep["counts"][day]["dwells_all"]
        p = _pct(c["cloud"], c["mac"])
        if p is None:
            bad.append(f"{day}: cloud={c['cloud']} mac={c['mac']}")
        elif p > CRITERIA["dwells_pct"]:
            bad.append(f"{day}: {p:.1f} % off ({c['cloud']} vs {c['mac']})")
    out.append((f"dwells within {CRITERIA['dwells_pct']:.0f} % of the Mac", not bad, "; ".join(bad) or "every day"))
    # holds overlap
    bad = []
    for day in days:
        h = rep["overlap"][day]["holds"]
        if h["overlap"] is None:
            if h["mac"]:
                bad.append(f"{day}: cloud holds missing")
        elif h["overlap"] < CRITERIA["holds_overlap"]:
            bad.append(f"{day}: {h['overlap']:.1%} of the Mac's {h['mac']} holds")
    out.append((f"holds ≥ {CRITERIA['holds_overlap']:.0%} overlap", not bad, "; ".join(bad) or "every day"))
    # final by 05:30
    bad = []
    for day in days:
        lag = rep["lag"][day]
        if not lag:
            bad.append(f"{day}: not in the manifest")
            continue
        late = {t: v for t, v in lag.items() if not v["final"] or v["lag_sec"] is None or v["lag_sec"] > CRITERIA["final_by_sec"]}
        if late:
            bad.append(f"{day}: " + ", ".join(f"{t} {'not final' if not v['final'] else f'+{(v['lag_sec'] or 0) / 3600:.1f} h'}" for t, v in sorted(late.items())))
    out.append(("each day final by 05:30 NY the next morning", not bad, "; ".join(bad) or "every day"))
    return out


# ---- rendering --------------------------------------------------------------- #
def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def render(rep: dict, crit: list[tuple[str, bool, str]] | None = None, now: datetime | None = None) -> str:
    now = now or datetime.now(NY_TZ)
    L = rep["labels"]
    days = rep["days"]
    s = [f"## {now.isoformat(timespec='minutes')} — days {days[0]} .. {days[-1]}", "",
         f"cloud `{L['cloud']}` · Mac `{L['mac'] or '-'}` · branch `{L['branch'] or '-'}`", ""]
    s += ["### Rows per day and table (cloud / Mac / branch)", "", "| day | " + " | ".join(TABLES) + " |", "|---|" + "---|" * len(TABLES)]
    for day in days:
        cells = ["/".join(_fmt(rep["counts"][day][t][k]) for k in ("cloud", "mac", "branch")) for t in TABLES]
        s.append(f"| {day} | " + " | ".join(cells) + " |")
    s += ["", "### Polls per feed per day (cloud / Mac)", ""]
    feeds = sorted({f for day in days for f in rep["polls"][day]})
    if feeds:
        s += ["| day | " + " | ".join(feeds) + " |", "|---|" + "---|" * len(feeds)]
        for day in days:
            s.append(f"| {day} | " + " | ".join(f"{_fmt(rep['polls'][day].get(f, {}).get('cloud'))}/{_fmt(rep['polls'][day].get(f, {}).get('mac'))}" for f in feeds) + " |")
    else:
        s.append("no snapshots on either side")
    s += ["", "### arrival_ts at shared (trip_key, stop_id) keys, cloud − Mac", "",
          "| day | stops | shared | only cloud | only Mac | median | median abs | p90 abs | within 30 s |", "|---|---|---|---|---|---|---|---|---|"]
    for day in days:
        for scope in ("all", "interest"):
            a = rep["arrivals"][day].get(scope)
            if a is None:
                continue
            s.append(f"| {day} | {scope} | {a['shared']} | {_fmt(a['only_cloud'])} | {_fmt(a['only_mac'])} | {_fmt(a['median'])} | {_fmt(a['median_abs'])} | {_fmt(a['p90_abs'])} | {_fmt(a['within_30'])} |")
    s += ["", "### Dwells and holds: key overlap (cloud / Mac / shared / share of the Mac's)", "", "| day | dwells | holds |", "|---|---|---|"]
    for day in days:
        o = rep["overlap"][day]
        cell = lambda h: f"{_fmt(h['cloud'])} / {_fmt(h['mac'])} / {h['shared']} / {_fmt(h['overlap'])}"  # noqa: E731
        s.append(f"| {day} | {cell(o['dwells'])} | {cell(o['holds'])} |")
    s += ["", "### Compaction lag (manifest written_ts − day end)", "", "| day | table | lag | final |", "|---|---|---|---|"]
    any_lag = False
    for day in days:
        for t, v in sorted(rep["lag"][day].items()):
            any_lag = True
            lag = "-" if v["lag_sec"] is None else f"{v['lag_sec'] / 3600:+.1f} h"
            s.append(f"| {day} | {t} | {lag} | {'yes' if v['final'] else 'no'} |")
    if not any_lag:
        s.append("| - | no manifest | - | - |")
    if crit is not None:
        s += ["", "### Cutover criteria", "", "| criterion | result | detail |", "|---|---|---|"]
        for name, ok, detail in crit:
            s.append(f"| {name} | {'PASS' if ok else 'FAIL'} | {detail} |")
        s.append(f"\n**{'PASS' if all(ok for _, ok, _ in crit) else 'FAIL'}** overall")
    return "\n".join(s) + "\n"


def default_days(n: int, end: str | None) -> list[str]:
    last = date.fromisoformat(end) if end else (datetime.now(NY_TZ).date() - timedelta(days=1))
    return [(last - timedelta(days=i)).isoformat() for i in range(n - 1, -1, -1)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--cloud", default=None, help="the engine Worker base URL")
    g.add_argument("--cloud-dir", default=None, help="a local directory in the bucket's layout instead")
    ap.add_argument("--db", default="data/mta.sqlite", help="the Mac's store ('' to skip)")
    ap.add_argument("--branch", default="origin/data", help="git ref of the data branch ('' to skip)")
    ap.add_argument("--branch-dir", default=None, help="a directory in the branch layout instead of git")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--end", default=None, help="last day to compare (default: yesterday, New York)")
    ap.add_argument("--out", default=None, help="markdown report to append to (e.g. docs/engine_compare.md)")
    ap.add_argument("--criteria", action="store_true", help="also judge the cutover criteria; exit 1 on a FAIL")
    ap.add_argument("--gtfs", default="data/gtfs_subway.zip")
    ap.add_argument("--targets", default=None)
    ap.add_argument("--stops-file", default=None, help="stops of interest (engine_config.py's JSON) instead of GTFS + targets")
    ap.add_argument("--no-subsets", action="store_true", help="skip the stops-of-interest views")
    args = ap.parse_args(argv)

    from .export_store_days import load_stops
    stops = load_stops(args) if not args.no_subsets else None
    cloud = CloudHTTP(args.cloud) if args.cloud else DayFiles(DirSource(args.cloud_dir), args.cloud_dir)
    mac = MacStore(args.db, stops) if args.db else None
    if args.branch_dir:
        branch = DayFiles(DirSource(args.branch_dir), args.branch_dir)
    elif args.branch:
        branch = DayFiles(GitSource(args.repo, args.branch), args.branch)
    else:
        branch = None
    days = default_days(args.days, args.end)
    rep = compare(cloud, mac, branch, days, stops)
    crit = criteria(rep) if args.criteria else None
    text = render(rep, crit)
    print(text)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        head = "" if out.exists() else "# Engine parallel run: cloud vs Mac vs branch\n\nAppended by `pipeline/compare_sources.py`, one section per run.\n\n"
        with out.open("a") as fh:
            fh.write(head + text + "\n")
    if crit is not None and not all(ok for _, ok, _ in crit):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
