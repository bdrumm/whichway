"""The Cloudflare engine's day files against pipeline/lib.py's own writers, on the parity fixtures.

engine/scripts/compact_fixture.mjs replays a fixture through the engine's trackers, D1 fake and compactor and
writes the R2 objects to a directory; here pandas reads them back and compares them with what lib.save_* writes
from the Python trackers' rows (engine/test/fixtures/parity/<case>/expected.json). Skipped without node.
"""
from __future__ import annotations

import gzip
import json
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

from pipeline import lib

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "engine"
FIXTURES = ENGINE / "test" / "fixtures" / "parity"
NODE = shutil.which("node")


def _node_has_sqlite() -> bool:
    if NODE is None:
        return False
    r = subprocess.run([NODE, "-e", "require('node:sqlite')"], capture_output=True)
    return r.returncode == 0


pytestmark = pytest.mark.skipif(not _node_has_sqlite(), reason="node 24+ with node:sqlite is not installed")

SAVERS = {
    "arrivals_all": ("arrivals", lib.save_network_arrivals),
    "eta_samples": ("eta_samples", lib.save_eta_samples),
    "dwells_all": ("dwells", lambda d, df: lib._save_daily(d, "dwells_all", df, lib.DWELL_COLUMNS, "stopped_from_ts", ["trip_key", "stop_id"])),
    "segment_runs": ("segment_runs", lib.save_segment_runs),
    "snapshots": ("snapshots", lambda d, df: lib._save_daily(d, "snapshots", df, ["feed", "fetched_at", "feed_ts", "n_trip_updates", "n_vehicles", "n_arrivals_emitted"], "fetched_at", ["feed", "fetched_at"])),
}


def _python_files(case: str, out: Path, sample_stops: list[str] | None) -> Path:
    exp = json.loads((FIXTURES / case / "expected.json").read_text())
    stops = set(sample_stops or [])
    for sub, (table, saver) in SAVERS.items():
        rows = exp[table]
        if table == "arrivals":
            rows = rows + exp["flush"]
        df = pd.DataFrame(rows)
        if df.empty:
            continue
        saver(out, df)
        if table == "arrivals" and stops:
            lib.save_arrivals(out, df[df["stop_id"].isin(stops)])
        if table == "dwells":
            if stops:
                lib.save_dwells(out, df[df["stop_id"].isin(stops)])
            lib.save_holds(out, df[df["dwell_sec"] >= 150])
    return out


def _frames(d: Path) -> dict[str, pd.DataFrame]:
    out = {}
    for f in sorted(d.rglob("*.csv.gz")):
        out[str(f.relative_to(d))] = pd.read_csv(f, dtype={"start_date": str})
    return out


@pytest.mark.parametrize("case,sample_stops", [("synthetic-corridor", ["631N", "632N", "633N"]), ("handmade", None), ("midnight-dst", None)])
def test_engine_day_files_match_the_python_writers(tmp_path, case, sample_stops):
    if not (FIXTURES / case / "polls.json").exists():
        pytest.skip(f"fixture {case} missing (python -m pipeline.record_polls)")
    engine_dir = tmp_path / "engine"
    cmd = [NODE, str(ENGINE / "scripts" / "compact_fixture.mjs"), case, str(engine_dir)]
    if sample_stops:
        cmd += ["--sample-stops", ",".join(sample_stops)]
    subprocess.run(cmd, check=True, cwd=ENGINE, capture_output=True, text=True)
    summary = json.loads((engine_dir / "_summary.json").read_text())
    assert summary["errors"] == []
    py_dir = _python_files(case, tmp_path / "python", sample_stops)
    got, want = _frames(engine_dir), _frames(py_dir)
    assert set(got) == set(want), f"files differ: engine {sorted(set(got) - set(want))}, python {sorted(set(want) - set(got))}"
    for name in want:
        g, w = got[name], want[name]
        assert list(g.columns) == list(w.columns), name
        key = [c for c in ("trip_key", "stop_id", "at_stop", "to_stop", "feed", "fetched_at") if c in w.columns]
        if "to_stop" in key and "stop_id" in key:
            key = ["trip_key", "to_stop"]
        g = g.sort_values(key).reset_index(drop=True)
        w = w.sort_values(key).reset_index(drop=True)
        assert len(g) == len(w), f"{name}: {len(g)} engine rows, {len(w)} python rows"
        for c in w.columns:
            if pd.api.types.is_numeric_dtype(w[c]):
                pd.testing.assert_series_equal(g[c].astype(float), w[c].astype(float), check_names=False, obj=f"{name}.{c}", atol=1e-6)
            else:
                pd.testing.assert_series_equal(g[c].fillna("").astype(str), w[c].fillna("").astype(str), check_names=False, obj=f"{name}.{c}")
    manifest = json.loads((engine_dir / "manifest.json").read_text())
    assert all(entry["final"] for day in manifest["days"].values() for entry in day.values())
    runs = json.loads((engine_dir / "runs.json").read_text())
    assert runs[-1]["kind"] == "collect" and runs[-1]["source"] == "engine"


def test_engine_unit_tests_pass():
    """node --test in engine/ (the ports' own suite) as part of pytest, so one command covers both halves."""
    r = subprocess.run([NODE, "--test"], cwd=ENGINE, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]


def test_seed_d1_schema_is_the_engine_schema(tmp_path):
    """engine/scripts/seed_d1.py and engine/src/d1.js must create the same day tables, the same indexes and the same
    alerts table: whichever runs first wins the CREATE ... IF NOT EXISTS, and a second index name doubles the writes."""
    import importlib.util
    import sqlite3

    spec = importlib.util.spec_from_file_location("seed_d1", ENGINE / "scripts" / "seed_d1.py")
    seed = importlib.util.module_from_spec(spec)
    import sys
    sys.modules["seed_d1"] = seed          # dataclasses look their module up there
    spec.loader.exec_module(seed)
    day = "2026-10-31"
    script = (
        "import('./src/d1.js').then(m => { const out = [...m.GLOBAL_DDL];"
        f" for (const k of m.DAY_TABLE_KINDS) out.push(...m.ddl(k, '{day}'));"
        " console.log(JSON.stringify(out)); })"
    )
    engine_sql = json.loads(subprocess.run([NODE, "--input-type=module", "-e", script], cwd=ENGINE, check=True, capture_output=True, text=True).stdout)
    a = sqlite3.connect(":memory:")
    for s in engine_sql:
        a.execute(s)
    b = sqlite3.connect(":memory:")
    b.executescript(seed.ALERTS_DDL)
    for t in seed.DAY_TABLES:
        b.executescript(seed.ddl(t, day))

    def shape(con):
        out = {}
        for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND (name = 'alerts' OR name LIKE '%_2026_10_31')"):
            cols = [(r[1], r[2], r[5]) for r in con.execute(f"PRAGMA table_info({name})")]
            idx = sorted((r[1], r[2]) for r in con.execute(f"PRAGMA index_list({name})") if r[3] == "c")
            idx_cols = {i: [r[2] for r in con.execute(f"PRAGMA index_info({i})")] for i, _ in idx}
            out[name] = (cols, idx, idx_cols)
        return out

    sa, sb = shape(a), shape(b)
    assert set(sb) <= set(sa), f"seed creates tables the engine does not: {set(sb) - set(sa)}"
    for name in sb:
        assert sb[name] == sa[name], f"{name}: seed {sb[name]} vs engine {sa[name]}"
