"""The engine seed and parallel-run tooling, on synthetic data only: the export's day bucketing and derived
subsets, the seed merge rules, seed_d1's SQL against SQLite, engine_config's contents, compare_sources' counts,
deltas and criteria."""
from __future__ import annotations

import gzip
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from mta_delay_insights import synthetic
from mta_delay_insights.collect.collector import Collector
from mta_delay_insights.sources.gtfs_static import service_midnight
from mta_delay_insights.storage.db import ARRIVAL_COLUMNS, Store
from pipeline import compare_sources, export_store_days, lib, seed_merge
from pipeline.compare_sources import DayFiles, MacStore
from pipeline.export_store_days import day_bounds
from pipeline.seed_merge import DirSource

ROOT = Path(__file__).resolve().parent.parent


def _script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "engine" / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod                       # dataclasses resolve the module through sys.modules
    spec.loader.exec_module(mod)
    return mod


seed_d1 = _script("seed_d1")
engine_config = _script("engine_config")

DAY = date(2026, 9, 9)
D1, D2 = "2026-09-09", "2026-09-10"
STOPS = {"631N", "632N", "633N"}
KEY = ["trip_key", "stop_id"]


def _alerts(m: float) -> pd.DataFrame:
    base = {"alert_type": "Delays", "planned": False, "cause_category": "signal", "routes": ["6"], "stops": [], "description": ""}
    return pd.DataFrame([
        {**base, "alert_id": "lmm:1", "created_at": m - 3000, "updated_at": m - 2000, "active_start": m - 3000, "active_end": m + 600,
         "header": "Northbound [6] trains are delayed because of signal problems at O'Brien's \"stop\""},
        {**base, "alert_id": "lmm:2", "created_at": m - 2500, "updated_at": m - 2500, "active_start": m - 2500, "active_end": None, "header": "two"},
        {**base, "alert_id": "lmm:3", "planned": True, "alert_type": "Planned - Part Suspended", "cause_category": "planned_work",
         "created_at": m - 86400, "updated_at": m, "active_start": m, "active_end": m + 7200, "routes": ["4"], "header": "three"},
    ])


@pytest.fixture(scope="module")
def world(static, tmp_path_factory):
    """A store filled by replaying an hour of synthetic feed that crosses the New York midnight, plus two
    hand-made holds and three alerts, and its export."""
    tmp = tmp_path_factory.mktemp("engine")
    sc = synthetic.Scenario("none", DAY, DAY, DAY + timedelta(days=2), issues=[], directions=("N",))
    sim = synthetic.simulate(static, sc)
    t0 = service_midnight(DAY).timestamp() + 23 * 3600 + 1800          # 23:30 -> 00:30
    snaps = synthetic.to_rt_snapshots(sim.arrivals, t0, t0 + 3600, poll_interval=30)
    store_path = tmp / "store.sqlite"
    st = Store(store_path)
    col = Collector(st, ["1234567S"], None, poll_interval_sec=30, sample_stops=STOPS)
    col.replay(snaps)
    col.flush(t0 + 3600)
    m = service_midnight(DAY + timedelta(days=1)).timestamp()
    st.insert_dwells(pd.DataFrame([
        {"trip_key": "hold-1", "route_id": "6", "direction": "N", "stop_id": "631N", "stopped_from_ts": m - 600, "stopped_to_ts": m - 400, "dwell_sec": 200.0, "polls": 7},
        {"trip_key": "hold-2", "route_id": "6", "direction": "N", "stop_id": "640N", "stopped_from_ts": m + 600, "stopped_to_ts": m + 900, "dwell_sec": 300.0, "polls": 10},
    ]))
    alerts = _alerts(m)
    st.upsert_alerts(alerts.iloc[:2], seen_ts=m - 100)                 # last seen on day 1
    st.upsert_alerts(alerts.iloc[2:], seen_ts=m + 100)                 # day 2
    st.close()
    stops_file = tmp / "stops.json"
    stops_file.write_text(json.dumps({"stops": sorted(STOPS)}))
    export = tmp / "export"
    assert export_store_days.main(["--db", str(store_path), "--out", str(export), "--stops-file", str(stops_file)]) == 0
    return {"tmp": tmp, "store": store_path, "export": export, "snaps": snaps, "stops_file": stops_file, "midnight": m}


def _days(root: Path, sub: str, suffix: str = ".csv.gz") -> list[str]:
    return sorted(p.name[: -len(suffix)] for p in (root / sub).glob(f"*{suffix}"))


def _read(root: Path, sub: str, day: str) -> pd.DataFrame:
    return pd.read_csv(root / sub / f"{day}.csv.gz", dtype={"start_date": str})


def _alerts_file(root: Path, day: str) -> list[dict]:
    with gzip.open(root / "alerts" / f"{day}.json.gz", "rt") as fh:
        return json.load(fh)


# ---- export ------------------------------------------------------------------ #
def test_export_buckets_rows_by_new_york_day_and_derives_the_subsets(world):
    export = world["export"]
    assert _days(export, "arrivals_all") == [D1, D2]
    con = sqlite3.connect(f"file:{world['store']}?mode=ro", uri=True)
    for day in (D1, D2):
        lo, hi = day_bounds(day)
        n = con.execute("SELECT COUNT(*) FROM arrivals WHERE arrival_ts >= ? AND arrival_ts < ?", (lo, hi)).fetchone()[0]
        a = _read(export, "arrivals_all", day)
        assert len(a) == n > 0 and list(a.columns) == ARRIVAL_COLUMNS
        assert a["arrival_ts"].map(lib.local_date).eq(day).all()
        assert set(a["source"]) <= {"rt_dropoff", "trip_vanished"}          # the Mac's own labels, not relabelled
        sub = _read(export, "arrivals", day)
        assert set(sub["stop_id"]) <= STOPS and len(sub) == int(a["stop_id"].isin(STOPS).sum()) > 0
    snaps = pd.concat([_read(export, "snapshots", d) for d in (D1, D2)])
    assert list(snaps.columns) == export_store_days.SNAPSHOT_COLUMNS and len(snaps) == len(world["snaps"])
    for day in (D1, D2):
        dw, h = _read(export, "dwells_all", day), _read(export, "holds", day)
        assert len(h) == int((dw["dwell_sec"] >= 150).sum()) == 1
        assert set(_read(export, "dwells", day)["stop_id"]) <= STOPS
    assert _read(export, "holds", D2)["stop_id"].tolist() == ["640N"]       # a hold outside the stops of interest is kept
    es = pd.concat([_read(export, "eta_samples", d) for d in _days(export, "eta_samples")])
    assert len(es) > 0 and set(es["stop_id"]) <= STOPS
    assert _days(export, "alerts", ".json.gz") == [D1, D2]
    a1 = _alerts_file(export, D1)
    assert {a["alert_id"] for a in a1} == {"lmm:1", "lmm:2"} and a1[0]["routes"] == ["6"] and a1[0]["planned"] is False
    assert [a["alert_id"] for a in _alerts_file(export, D2)] == ["lmm:3"]


def test_export_rerun_rewrites_the_same_files(world, tmp_path):
    out = tmp_path / "again"
    args = ["--db", str(world["store"]), "--out", str(out), "--stops-file", str(world["stops_file"])]
    export_store_days.main(args)
    before = {p.relative_to(out): gzip.decompress(p.read_bytes()) for p in out.rglob("*.gz")}
    export_store_days.main(args)
    after = {p.relative_to(out): gzip.decompress(p.read_bytes()) for p in out.rglob("*.gz")}
    assert before == after and len(before) >= 12
    part = tmp_path / "part"
    export_store_days.main(["--db", str(world["store"]), "--out", str(part), "--tables", "snapshots", "--since", D2])
    assert [p.name for p in part.iterdir()] == ["snapshots"] and _days(part, "snapshots") == [D2]


# ---- seed merge -------------------------------------------------------------- #
def _branch_dir(world, tmp_path: Path):
    """A branch-layout directory overlapping day 1 of the export: the archive's version of half the arrivals
    plus one of its own, a changed hold plus one of its own, two alerts, a context file, a run and a README."""
    export, m = world["export"], world["midnight"]
    branch = tmp_path / "branch"
    a = _read(export, "arrivals_all", D1)
    half = a.iloc[: len(a) // 2].copy()
    half["arrival_ts"] = half["arrival_ts"] + 40.0
    half["source"] = "subwaydata"
    extra = a.iloc[[-1]].copy()
    extra["trip_key"], extra["source"] = "branch-only", "subwaydata"
    lib.save_network_arrivals(branch, pd.concat([half, extra]))
    h = _read(export, "holds", D1).copy()
    h["dwell_sec"], h["polls"] = 999.0, 99
    own = h.iloc[[0]].copy()
    own["trip_key"], own["dwell_sec"] = "branch-hold", 400.0
    lib.save_holds(branch, pd.concat([h, own]))
    al = _alerts(m).iloc[:2].copy()
    al["last_seen_ts"] = [m - 50, m - 500]                                  # later than the store for lmm:1, earlier for lmm:2
    nine = al.iloc[[0]].copy()
    nine["alert_id"], nine["last_seen_ts"] = "lmm:9", m - 50
    lib.save_alerts(branch, pd.concat([al, nine]), seen_ts=m - 50)
    lib.save_context(branch, "weather_daily", pd.DataFrame({"date": [D1], "precip_mm": [1.0]}))
    lib.append_run(branch, {"kind": "collect", "polls": 3})
    (branch / "README.md").write_text("the data branch\n")
    return branch, half, extra


def test_seed_merge_rules(world, tmp_path):
    branch, half, extra = _branch_dir(world, tmp_path)
    out = tmp_path / "merged"
    assert seed_merge.main(["--export", str(world["export"]), "--branch-dir", str(branch), "--out", str(out)]) == 0
    ex = _read(world["export"], "arrivals_all", D1)
    a = _read(out, "arrivals_all", D1)
    # arrivals_all takes the branch's day whole: never mixed with the export row by row (keys differ overnight)
    br = _read(branch, "arrivals_all", D1)
    assert list(a.columns) == ARRIVAL_COLUMNS and len(a) == len(br)
    j = a.merge(half[KEY + ["arrival_ts"]], on=KEY, suffixes=("", "_branch"))
    assert len(j) == len(half) and (j["arrival_ts"] == j["arrival_ts_branch"]).all() and (j["source"] == "subwaydata").all()
    assert (a["trip_key"] == "branch-only").sum() == 1
    export_only = set(map(tuple, ex[KEY].values)) - set(map(tuple, br[KEY].values))
    assert export_only and not export_only & set(map(tuple, a[KEY].values)), "no export row is mixed into a branch day"
    assert _read(out, "arrivals_all", D2).equals(_read(world["export"], "arrivals_all", D2))   # export-only day
    h = _read(out, "holds", D1).set_index("trip_key")
    assert h.loc["hold-1", "dwell_sec"] == 200.0 and h.loc["hold-1", "polls"] == 7       # the export wins elsewhere
    assert h.loc["branch-hold", "dwell_sec"] == 400.0 and len(h) == 2
    al = {x["alert_id"]: x for x in _alerts_file(out, D1)}
    m = world["midnight"]
    assert set(al) == {"lmm:1", "lmm:2", "lmm:9"}
    assert al["lmm:1"]["last_seen_ts"] == m - 50 and al["lmm:2"]["last_seen_ts"] == m - 100   # the later last_seen wins
    assert [x["alert_id"] for x in _alerts_file(out, D2)] == ["lmm:3"]
    assert (out / "context" / "weather_daily.csv.gz").exists() and (out / "README.md").read_text() == "the data branch\n"
    man = json.loads((out / "manifest.json").read_text())
    assert man["version"] == 1 and sorted(man["days"]) == [D1, D2]
    entry = man["days"][D1]["arrivals_all"]
    assert entry["rows"] == len(a) and entry["final"] is True and entry["rewrites"] == 0 and entry["written_ts"] > 0
    assert set(man["days"][D1]) >= {"arrivals_all", "arrivals", "dwells_all", "holds", "snapshots", "alerts"}
    runs = lib.load_runs(out)
    assert runs[0]["kind"] == "collect" and runs[-1]["kind"] == "seed" and runs[-1]["days"] == 2
    assert runs[-1]["rows"]["arrivals_all"] == len(a) + len(_read(out, "arrivals_all", D2))
    # a rerun writes the same rows
    seed_merge.main(["--export", str(world["export"]), "--branch-dir", str(branch), "--out", str(out)])
    assert _read(out, "arrivals_all", D1).equals(a)


def test_seed_merge_reads_the_branch_from_git(world, tmp_path):
    branch, _, _ = _branch_dir(world, tmp_path)
    repo = tmp_path / "repo"
    shutil.copytree(branch, repo)
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)  # noqa: E731
    run("init", "-q", "-b", "data")
    run("config", "user.email", "t@example.com"); run("config", "user.name", "t")
    run("add", "-A"); run("commit", "-q", "-m", "data")
    out_git, out_dir = tmp_path / "merged_git", tmp_path / "merged_dir"
    assert seed_merge.main(["--export", str(world["export"]), "--branch", "data", "--repo", str(repo), "--out", str(out_git)]) == 0
    seed_merge.main(["--export", str(world["export"]), "--branch-dir", str(branch), "--out", str(out_dir)])
    files = sorted(p.relative_to(out_git) for p in out_git.rglob("*.csv.gz"))
    assert files == sorted(p.relative_to(out_dir) for p in out_dir.rglob("*.csv.gz")) and len(files) >= 10
    for rel in files:
        pd.testing.assert_frame_equal(pd.read_csv(out_git / rel, dtype=str), pd.read_csv(out_dir / rel, dtype=str))
    assert (out_git / "README.md").exists() and _alerts_file(out_git, D1) == _alerts_file(out_dir, D1)


# ---- seed_d1 ----------------------------------------------------------------- #
def test_seed_d1_sql_is_valid_sqlite(world, tmp_path):
    branch, _, _ = _branch_dir(world, tmp_path)
    merged = tmp_path / "merged"
    seed_merge.main(["--export", str(world["export"]), "--branch-dir", str(branch), "--out", str(merged)])
    out = tmp_path / "d1"
    assert seed_d1.main([str(merged), "--out", str(out), "--max-bytes", "20000"]) == 0
    files = sorted(out.glob("*.sql"))
    assert len(files) > 3 and all(p.stat().st_size <= 20000 for p in files)
    con = sqlite3.connect(":memory:")
    for p in files:
        con.executescript(p.read_text())
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"arrivals_2026_09_09", "arrivals_2026_09_10", "dwells_2026_09_09", "eta_samples_2026_09_10", "snapshots_2026_09_09", "alerts"} <= tables
    idx = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"arrivals_2026_09_09_ix", "dwells_2026_09_10_ix", "alerts_seen"} <= idx
    for day in (D1, D2):
        t = day.replace("-", "_")
        a = _read(merged, "arrivals_all", day)
        assert con.execute(f"SELECT COUNT(*) FROM arrivals_{t}").fetchone()[0] == len(a)
        feed, ing, conf, train = con.execute(f"SELECT feed, ingested_ts, typeof(confidence), typeof(train_id) FROM arrivals_{t} LIMIT 1").fetchone()
        assert feed == "1234567S" and ing > 0 and conf == "real" and train == "null"              # empty -> NULL
        assert con.execute(f"SELECT COUNT(*) FROM snapshots_{t}").fetchone()[0] == len(_read(merged, "snapshots", day))
        assert con.execute(f"SELECT COUNT(*) FROM dwells_{t}").fetchone()[0] == len(_read(merged, "dwells_all", day))
        assert con.execute(f"SELECT typeof(start_date), typeof(n_predictions) FROM arrivals_{t} LIMIT 1").fetchone() == ("text", "integer")
    assert con.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 4                           # lmm:1,2,3 + the branch's lmm:9
    header, planned, routes, key, row_hash, first = con.execute(
        "SELECT header, planned, routes, active_start_key, row_hash, first_seen_ts FROM alerts WHERE alert_id='lmm:1'").fetchone()
    assert "O'Brien's \"stop\"" in header and planned == 0 and json.loads(routes) == ["6"] and key.isdigit() and len(row_hash) == 32 and first > 0
    assert con.execute("SELECT active_end, active_start_key FROM alerts WHERE alert_id='lmm:2'").fetchone()[0] is None
    for p in files:                                                                                   # idempotent
        con.executescript(p.read_text())
    assert con.execute("SELECT COUNT(*) FROM arrivals_2026_09_09").fetchone()[0] == len(_read(merged, "arrivals_all", D1))
    run = (out / "run.sh").read_text()
    assert "wrangler d1 execute" in run and "--remote" in run and "whichway-engine" in run and "applied.txt" in run
    one = tmp_path / "d1_one"
    seed_d1.main([str(merged), "--out", str(one), "--days", "1"])
    names = [p.name for p in one.glob("*.sql")]
    assert names and all(D2 in n or n.endswith("_alerts.sql") for n in names)
    dry = tmp_path / "dry"
    assert seed_d1.main([str(merged), "--out", str(dry), "--dry-run"]) == 0 and not dry.exists()


def test_seed_d1_falls_back_to_dwells_and_holds_for_a_branch_only_day(tmp_path):
    root = tmp_path / "branch"
    cols = ["trip_key", "route_id", "direction", "stop_id", "stopped_from_ts", "stopped_to_ts", "dwell_sec", "polls"]
    lo, _ = day_bounds(D1)
    dw = pd.DataFrame([["a", "6", "N", "631N", lo + 100, lo + 140, 40.0, 2], ["b", "6", "N", "632N", lo + 200, lo + 400, 200.0, 7]], columns=cols)
    hd = pd.DataFrame([["b", "6", "N", "632N", lo + 200, lo + 400, 200.0, 7], ["c", "6", "N", "640N", lo + 300, lo + 600, 300.0, 10]], columns=cols)
    lib.save_dwells(root, dw)
    lib.save_holds(root, hd)
    out = tmp_path / "sql"
    assert seed_d1.main([str(root), "--out", str(out), "--tables", "dwells_all"]) == 0
    con = sqlite3.connect(":memory:")
    for p in sorted(out.glob("*.sql")):
        con.executescript(p.read_text())
    assert con.execute("SELECT COUNT(*) FROM dwells_2026_09_09").fetchone()[0] == 3


def test_sql_values_are_escaped_and_typed():
    v = seed_d1.sql_value
    assert v("O'Hara", "header") == "'O''Hara'" and v("", "header") == "NULL" and v(None, "x") == "NULL"
    assert v("30.0", "n_predictions") == "30" and v("1793424180.0", "arrival_ts") == "1793424180.0" and v("nan", "confidence") == "NULL"
    assert v("2", "sched_track") == "'2'" and v(True, "planned") == "1" and v(["6", "4"], "routes") == "'[\"6\",\"4\"]'"
    assert v(float("nan"), "dwell_sec") == "NULL" and v(7, "polls") == "7" and v("abc", "arrival_ts") == "'abc'"


# ---- engine_config ------------------------------------------------------------ #
def test_engine_config_lists_the_stops_of_interest(static, mini_gtfs_dir, tmp_path):
    targets = {"targets": [{"id": "gc", "station": "Grand Central", "direction": "N", "routes": ["6", "4"]}], "upstream_stops": 3}
    cfg = engine_config.build(static, targets, "t.json")
    assert set(cfg) == {"generated_at", "targets", "stops", "sample_stops"} and cfg["targets"] == "t.json"
    expected, _, _ = lib.stops_and_feeds(static, targets)
    assert "631N" in cfg["stops"] and set(cfg["stops"]) == expected and cfg["stops"] == sorted(cfg["stops"])
    assert cfg["sample_stops"] == cfg["stops"]
    tf = tmp_path / "t.json"
    tf.write_text(json.dumps(targets))
    assert engine_config.main(["--out", str(tmp_path / "seed"), "--gtfs", str(mini_gtfs_dir), "--targets", str(tf)]) == 0
    got = json.loads((tmp_path / "seed" / "config" / "stops_of_interest.json").read_text())
    assert got["stops"] == cfg["stops"] and got["targets"] == str(tf)


# ---- compare_sources ----------------------------------------------------------- #
def _cloud_dir(world, tmp_path: Path, perfect: bool) -> Path:
    """The export as the engine might have written it. Perfect: the same rows, 2,810 polls per feed and a
    manifest written an hour after each day. Otherwise day 1 has half its arrivals 3 s later, one 45 s off,
    one missing and one of its own; day 2 is 10 s late everywhere, short of polls and compacted 7 h late."""
    export = world["export"]
    cloud = tmp_path / ("cloud_ok" if perfect else "cloud")
    shutil.copytree(export, cloud)
    for day in (D1, D2):
        a = _read(export, "arrivals_all", day)
        if not perfect and day == D1:
            a.loc[a.index[: len(a) // 2], "arrival_ts"] += 3.0
            a.loc[a.index[-1], "arrival_ts"] += 45.0
            a = a.iloc[1:]
            new = a.iloc[[0]].copy()
            new["trip_key"] = "cloud-only"
            a = pd.concat([a, new], ignore_index=True)
        elif not perfect:
            a["arrival_ts"] += 10.0
        a["source"] = "engine"
        a.to_csv(cloud / "arrivals_all" / f"{day}.csv.gz", index=False, compression="gzip")
        lo, _ = day_bounds(day)
        if perfect or day == D1:
            snaps = pd.DataFrame({"feed": "1234567S", "fetched_at": lo + 30.0 * np.arange(2810), "feed_ts": lo + 30.0 * np.arange(2810) - 2,
                                  "n_trip_updates": 10, "n_vehicles": 10, "n_arrivals_emitted": 1})
            snaps.to_csv(cloud / "snapshots" / f"{day}.csv.gz", index=False, compression="gzip")
    tables = ["arrivals_all", "arrivals", "dwells_all", "dwells", "holds", "eta_samples", "snapshots", "alerts"]
    manifest = {"version": 1, "days": {}}
    for day in (D1, D2):
        _, end = day_bounds(day)
        lag = 3600 if perfect or day == D1 else 7 * 3600
        manifest["days"][day] = {t: {"rows": 1, "written_ts": end + lag, "final": True, "rewrites": 0} for t in tables}
    (cloud / "manifest.json").write_text(json.dumps(manifest))
    return cloud


def test_compare_sources_counts_deltas_and_criteria(world, tmp_path):
    cloud = _cloud_dir(world, tmp_path, perfect=False)
    branch, half, _ = _branch_dir(world, tmp_path)
    mac = MacStore(world["store"], STOPS)
    rep = compare_sources.compare(DayFiles(DirSource(cloud), "cloud"), mac, DayFiles(DirSource(branch), "branch"), [D1, D2], STOPS)
    ex = _read(world["export"], "arrivals_all", D1)
    c = rep["counts"][D1]
    assert c["arrivals_all"] == {"cloud": len(ex), "mac": len(ex), "branch": len(half) + 1}
    assert c["segment_runs"] == {"cloud": None, "mac": None, "branch": None}
    assert c["alerts"] == {"cloud": 2, "mac": 2, "branch": 3} and c["holds"]["cloud"] == 1 and c["holds"]["branch"] == 2
    assert c["arrivals"]["cloud"] == c["arrivals"]["mac"] == int(ex["stop_id"].isin(STOPS).sum())
    mac_polls = len(_read(world["export"], "snapshots", D1))
    assert rep["polls"][D1] == {"1234567S": {"cloud": 2810, "mac": mac_polls}}
    a = rep["arrivals"][D1]["all"]
    assert a["shared"] == len(ex) - 1 and a["only_cloud"] == 1 and a["only_mac"] == 1
    assert a["median_abs"] in (0.0, 3.0) and a["p90_abs"] <= 45.0 and 0.9 < a["within_30"] < 1.0 and a["median"] >= 0
    i = rep["arrivals"][D1]["interest"]
    assert 0 < i["shared"] <= a["shared"]
    assert rep["arrivals"][D2]["all"]["median_abs"] == 10.0 and rep["arrivals"][D2]["all"]["within_30"] == 1.0
    assert rep["overlap"][D1]["holds"] == {"cloud": 1, "mac": 1, "shared": 1, "overlap": 1.0} and rep["overlap"][D1]["dwells"]["overlap"] == 1.0
    assert rep["lag"][D1]["arrivals_all"] == {"written_ts": day_bounds(D1)[1] + 3600, "lag_sec": 3600, "final": True}
    assert rep["lag"][D2]["arrivals_all"]["lag_sec"] == 7 * 3600
    crit = compare_sources.criteria(rep)
    verdict = {name: (ok, detail) for name, ok, detail in crit}
    polls, arrivals, keys, dwells, holds, final = crit
    assert polls[1] is False and D2 in polls[2] and D1 not in polls[2]
    assert arrivals[1] is True and dwells[1] is True and holds[1] is True
    assert keys[1] is False and D2 in keys[2] and "median |delta| 10.0" in keys[2]
    assert final[1] is False and D2 in final[2] and "+7.0 h" in final[2]
    text = compare_sources.render(rep, crit)
    assert "| 2026-09-09 |" in text and "**FAIL** overall" in text and "2810/" in text and len(verdict) == 6


def test_compare_sources_cli_appends_a_report_and_judges_the_criteria(world, tmp_path):
    cloud_ok = _cloud_dir(world, tmp_path, perfect=True)
    out = tmp_path / "engine_compare.md"
    base = ["--db", str(world["store"]), "--branch", "", "--days", "2", "--end", D2, "--out", str(out), "--criteria", "--stops-file", str(world["stops_file"])]
    assert compare_sources.main(["--cloud-dir", str(cloud_ok)] + base) == 0
    text = out.read_text()
    assert text.startswith("# Engine parallel run") and text.count("\n## ") == 1 and "**PASS** overall" in text
    assert "| polls ≥ 2800 per feed per day | PASS |" in text
    cloud = _cloud_dir(world, tmp_path, perfect=False)
    assert compare_sources.main(["--cloud-dir", str(cloud)] + base) == 1
    text = out.read_text()
    assert text.count("\n## ") == 2 and "**FAIL** overall" in text and "| - | - |" not in text.split("\n## ")[1][:200]
    assert compare_sources.main(["--cloud-dir", str(cloud), "--db", str(world["store"]), "--branch", "", "--days", "1", "--end", D1, "--no-subsets"]) == 0
