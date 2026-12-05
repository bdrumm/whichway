"""SQLite store for realtime snapshots, observed arrivals, alerts and context data.

SQLite keeps the framework dependency-free and portable; the schema is small and
every analysis query is a range scan on ``(stop_id, arrival_ts)``.
"""
from __future__ import annotations

import functools
import json
import sqlite3
import threading
from pathlib import Path
from typing import Iterable

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    feed TEXT NOT NULL, fetched_at REAL NOT NULL, feed_ts REAL,
    n_trip_updates INTEGER, n_vehicles INTEGER, n_arrivals_emitted INTEGER
);
CREATE INDEX IF NOT EXISTS ix_snap_ts ON snapshots(fetched_at);
CREATE TABLE IF NOT EXISTS predictions (
    snapshot_ts REAL NOT NULL, feed TEXT, trip_id TEXT NOT NULL, route_id TEXT, start_date TEXT,
    direction TEXT, stop_id TEXT NOT NULL, stop_sequence INTEGER, arrival_ts REAL, departure_ts REAL
);
CREATE INDEX IF NOT EXISTS ix_pred_stop_ts ON predictions(stop_id, arrival_ts);
CREATE TABLE IF NOT EXISTS arrivals (
    trip_key TEXT NOT NULL, trip_id TEXT NOT NULL, route_id TEXT, start_date TEXT, direction TEXT,
    stop_id TEXT NOT NULL, arrival_ts REAL NOT NULL, departure_ts REAL, source TEXT,
    first_seen_ts REAL, last_seen_ts REAL, first_pred_ts REAL, n_predictions INTEGER,
    pred_drift_sec REAL, confidence REAL, train_id TEXT, sched_track TEXT, actual_track TEXT,
    UNIQUE(trip_key, stop_id) ON CONFLICT REPLACE
);
CREATE INDEX IF NOT EXISTS ix_arr_stop_ts ON arrivals(stop_id, arrival_ts);
CREATE INDEX IF NOT EXISTS ix_arr_ts ON arrivals(arrival_ts);
CREATE INDEX IF NOT EXISTS ix_arr_trip ON arrivals(trip_key);
CREATE TABLE IF NOT EXISTS eta_samples (
    trip_key TEXT NOT NULL, route_id TEXT, stop_id TEXT NOT NULL, at_stop TEXT NOT NULL, at_ts REAL NOT NULL,
    stops_ahead INTEGER, eta_ts REAL NOT NULL,
    UNIQUE(trip_key, stop_id, at_stop) ON CONFLICT REPLACE
);
CREATE INDEX IF NOT EXISTS ix_eta_stop ON eta_samples(stop_id, at_ts);
CREATE INDEX IF NOT EXISTS ix_eta_ts ON eta_samples(at_ts);
CREATE TABLE IF NOT EXISTS dwells (
    trip_key TEXT NOT NULL, route_id TEXT, direction TEXT, stop_id TEXT NOT NULL,
    stopped_from_ts REAL NOT NULL, stopped_to_ts REAL NOT NULL, dwell_sec REAL, polls INTEGER,
    UNIQUE(trip_key, stop_id) ON CONFLICT REPLACE
);
CREATE INDEX IF NOT EXISTS ix_dwell_stop ON dwells(stop_id, stopped_from_ts);
CREATE INDEX IF NOT EXISTS ix_dwell_ts ON dwells(stopped_from_ts);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT NOT NULL, alert_type TEXT, planned INTEGER, cause_category TEXT,
    created_at REAL, updated_at REAL, active_start REAL, active_end REAL,
    routes TEXT, stops TEXT, header TEXT, description TEXT, last_seen_ts REAL,
    UNIQUE(alert_id, active_start) ON CONFLICT REPLACE
);
CREATE INDEX IF NOT EXISTS ix_alerts_start ON alerts(active_start);
CREATE TABLE IF NOT EXISTS telemetry (
    id TEXT NOT NULL, received_ts REAL NOT NULL, install_id TEXT, created_ts REAL, body TEXT NOT NULL,
    UNIQUE(id) ON CONFLICT REPLACE
);
CREATE INDEX IF NOT EXISTS ix_telemetry_received ON telemetry(received_ts);
"""

ARRIVAL_COLUMNS = [
    "trip_key", "trip_id", "route_id", "start_date", "direction", "stop_id", "arrival_ts",
    "departure_ts", "source", "first_seen_ts", "last_seen_ts", "first_pred_ts", "n_predictions",
    "pred_drift_sec", "confidence", "train_id", "sched_track", "actual_track",
]
ETA_SAMPLE_COLUMNS = ["trip_key", "route_id", "stop_id", "at_stop", "at_ts", "stops_ahead", "eta_ts"]
DWELL_COLUMNS = ["trip_key", "route_id", "direction", "stop_id", "stopped_from_ts", "stopped_to_ts", "dwell_sec", "polls"]
ALERT_COLUMNS = [
    "alert_id", "alert_type", "planned", "cause_category", "created_at", "updated_at",
    "active_start", "active_end", "routes", "stops", "header", "description", "last_seen_ts",
]


def _serialized(fn):
    """Run the method under the store's lock: one connection is shared by the collector thread and the HTTP handlers."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class Store:
    def _migrate(self) -> None:
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(arrivals)")}
        for c in ("train_id", "sched_track", "actual_track"):
            if c not in cols:
                self.conn.execute(f"ALTER TABLE arrivals ADD COLUMN {c} TEXT")
        self.conn.commit()

    def __init__(self, path: str | Path = ":memory:", read_only: bool = False):
        self.path = str(path)
        self.read_only = read_only
        self._lock = threading.RLock()
        if read_only:
            # a reader of an existing file (the workers of a parallel site build share one snapshot): no schema, no WAL switch
            self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False, timeout=30.0)
            return
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        self.conn.execute("PRAGMA journal_mode=WAL") if self.path != ":memory:" else None
        self.conn.executescript(SCHEMA)
        self._migrate()

    # ---- writes ----------------------------------------------------------- #
    @_serialized
    def insert_snapshot(self, feed: str, fetched_at: float, feed_ts: float | None,
                        n_trip_updates: int, n_vehicles: int, n_arrivals: int) -> None:
        self.conn.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?)",
                          (feed, fetched_at, feed_ts, n_trip_updates, n_vehicles, n_arrivals))
        self.conn.commit()

    @_serialized
    def insert_predictions(self, df: pd.DataFrame) -> int:
        if df.empty:
            return 0
        cols = ["snapshot_ts", "feed", "trip_id", "route_id", "start_date", "direction", "stop_id",
                "stop_sequence", "arrival_ts", "departure_ts"]
        rows = df[cols].astype(object).where(df[cols].notna(), None).values.tolist()
        self.conn.executemany(f"INSERT INTO predictions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", rows)
        self.conn.commit()
        return len(rows)

    @_serialized
    def insert_arrivals(self, df: pd.DataFrame) -> int:
        if df.empty:
            return 0
        d = df.reindex(columns=ARRIVAL_COLUMNS)
        rows = d.astype(object).where(d.notna(), None).values.tolist()
        self.conn.executemany(
            f"INSERT INTO arrivals ({','.join(ARRIVAL_COLUMNS)}) VALUES ({','.join('?' * len(ARRIVAL_COLUMNS))})", rows)
        self.conn.commit()
        return len(rows)

    @_serialized
    def upsert_alerts(self, df: pd.DataFrame, seen_ts: float | None = None) -> int:
        if df.empty:
            return 0
        d = df.copy()
        d["routes"] = d["routes"].map(json.dumps)
        d["stops"] = d["stops"].map(json.dumps)
        d["planned"] = d["planned"].astype(int)
        d["last_seen_ts"] = seen_ts
        d = d.reindex(columns=ALERT_COLUMNS)
        rows = d.astype(object).where(d.notna(), None).values.tolist()
        self.conn.executemany(
            f"INSERT INTO alerts ({','.join(ALERT_COLUMNS)}) VALUES ({','.join('?' * len(ALERT_COLUMNS))})", rows)
        self.conn.commit()
        return len(rows)

    @_serialized
    def insert_eta_samples(self, df: pd.DataFrame) -> int:
        if df is None or df.empty:
            return 0
        d = df.reindex(columns=ETA_SAMPLE_COLUMNS)
        rows = d.astype(object).where(d.notna(), None).values.tolist()
        self.conn.executemany(f"INSERT INTO eta_samples ({','.join(ETA_SAMPLE_COLUMNS)}) VALUES ({','.join('?' * len(ETA_SAMPLE_COLUMNS))})", rows)
        self.conn.commit()
        return len(rows)

    @_serialized
    def eta_samples(self, stop_ids=None, start_ts: float | None = None, end_ts: float | None = None) -> pd.DataFrame:
        q = "SELECT * FROM eta_samples WHERE 1=1"; args: list = []
        if stop_ids:
            ids = [stop_ids] if isinstance(stop_ids, str) else list(stop_ids)
            q += f" AND stop_id IN ({','.join('?' * len(ids))})"; args += ids
        if start_ts is not None:
            q += " AND at_ts >= ?"; args.append(start_ts)
        if end_ts is not None:
            q += " AND at_ts < ?"; args.append(end_ts)
        return pd.read_sql(q + " ORDER BY at_ts", self.conn, params=args)

    @_serialized
    def insert_dwells(self, df: pd.DataFrame) -> int:
        if df is None or df.empty:
            return 0
        d = df.reindex(columns=DWELL_COLUMNS)
        rows = d.astype(object).where(d.notna(), None).values.tolist()
        self.conn.executemany(f"INSERT INTO dwells ({','.join(DWELL_COLUMNS)}) VALUES ({','.join('?' * len(DWELL_COLUMNS))})", rows)
        self.conn.commit()
        return len(rows)

    @_serialized
    def dwells(self, stop_ids=None, start_ts: float | None = None, end_ts: float | None = None) -> pd.DataFrame:
        q = "SELECT * FROM dwells WHERE 1=1"; args: list = []
        if stop_ids:
            ids = [stop_ids] if isinstance(stop_ids, str) else list(stop_ids)
            q += f" AND stop_id IN ({','.join('?' * len(ids))})"; args += ids
        if start_ts is not None:
            q += " AND stopped_from_ts >= ?"; args.append(start_ts)
        if end_ts is not None:
            q += " AND stopped_from_ts < ?"; args.append(end_ts)
        return pd.read_sql(q + " ORDER BY stopped_from_ts", self.conn, params=args)

    @_serialized
    def put_frame(self, name: str, df: pd.DataFrame, replace: bool = True) -> None:
        """Persist a context DataFrame (incidents, ridership, weather...) as its own table."""
        d = df.copy()
        for c in d.columns:
            if d[c].dtype == object and d[c].map(lambda v: isinstance(v, (list, dict))).any():
                d[c] = d[c].map(json.dumps)
            elif str(d[c].dtype).startswith("datetime"):
                d[c] = d[c].astype(str)
            elif d[c].dtype == object:
                d[c] = d[c].map(lambda v: str(v) if v is not None and not isinstance(v, (str, float, int)) else v)
        d.to_sql(f"ctx_{name}", self.conn, if_exists="replace" if replace else "append", index=False)
        self.conn.commit()

    # ---- reads ------------------------------------------------------------ #
    @_serialized
    def get_frame(self, name: str) -> pd.DataFrame:
        try:
            return pd.read_sql(f"SELECT * FROM ctx_{name}", self.conn)
        except Exception:
            return pd.DataFrame()

    @_serialized
    def arrivals(self, stop_ids: Iterable[str] | str | None = None, start_ts: float | None = None,
                 end_ts: float | None = None, route_ids: Iterable[str] | None = None,
                 min_confidence: float = 0.0) -> pd.DataFrame:
        q = "SELECT * FROM arrivals WHERE confidence >= ?"
        args: list = [min_confidence]
        if stop_ids:
            ids = [stop_ids] if isinstance(stop_ids, str) else list(stop_ids)
            q += f" AND stop_id IN ({','.join('?' * len(ids))})"
            args += ids
        if start_ts is not None:
            q += " AND arrival_ts >= ?"
            args.append(start_ts)
        if end_ts is not None:
            q += " AND arrival_ts < ?"
            args.append(end_ts)
        if route_ids:
            rs = list(route_ids)
            q += f" AND route_id IN ({','.join('?' * len(rs))})"
            args += rs
        q += " ORDER BY arrival_ts"
        return pd.read_sql(q, self.conn, params=args)

    @_serialized
    def arrivals_count(self, start_ts: float | None = None, end_ts: float | None = None) -> int:
        q = "SELECT COUNT(*) FROM arrivals WHERE 1=1"
        args: list = []
        if start_ts is not None:
            q += " AND arrival_ts >= ?"
            args.append(start_ts)
        if end_ts is not None:
            q += " AND arrival_ts < ?"
            args.append(end_ts)
        row = self.conn.execute(q, args).fetchone()
        return int(row[0]) if row else 0

    @_serialized
    def arrivals_for_trips(self, trip_keys: Iterable[str]) -> pd.DataFrame:
        keys = list(trip_keys)
        if not keys:
            return pd.DataFrame(columns=ARRIVAL_COLUMNS)
        out = []
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            out.append(pd.read_sql(
                f"SELECT * FROM arrivals WHERE trip_key IN ({','.join('?' * len(chunk))}) ORDER BY arrival_ts",
                self.conn, params=chunk))
        return pd.concat(out, ignore_index=True)

    @_serialized
    def alerts(self, start_ts: float | None = None, end_ts: float | None = None) -> pd.DataFrame:
        df = pd.read_sql("SELECT * FROM alerts", self.conn)
        if df.empty:
            return df
        df["routes"] = df["routes"].map(lambda s: json.loads(s) if s else [])
        df["stops"] = df["stops"].map(lambda s: json.loads(s) if s else [])
        df["planned"] = df["planned"].astype(bool)
        if start_ts is not None:
            end = df["active_end"].fillna(df["updated_at"].fillna(df["active_start"]) + 3 * 3600)
            df = df[end >= start_ts]
        if end_ts is not None:
            df = df[df["active_start"].fillna(0) <= end_ts]
        return df.reset_index(drop=True)

    @_serialized
    def coverage_intervals(self, max_gap_sec: float = 180.0) -> list[tuple[float, float]]:
        """Contiguous polling intervals (any feed), split where polls are further apart than ``max_gap_sec``."""
        ts = pd.read_sql("SELECT DISTINCT fetched_at FROM snapshots ORDER BY fetched_at", self.conn)["fetched_at"].tolist()
        out: list[tuple[float, float]] = []
        for t in ts:
            if out and t - out[-1][1] <= max_gap_sec:
                out[-1] = (out[-1][0], t)
            else:
                out.append((t, t))
        return [(a, b) for a, b in out if b > a]

    @_serialized
    def snapshot_stats(self) -> pd.DataFrame:
        return pd.read_sql("SELECT feed, COUNT(*) AS polls, MIN(fetched_at) AS first_ts, MAX(fetched_at) AS last_ts, "
                           "SUM(n_arrivals_emitted) AS arrivals FROM snapshots GROUP BY feed", self.conn)

    # ---- opt-in trip telemetry from the app --------------------------------- #
    @_serialized
    def insert_telemetry(self, items: list[dict], received_ts: float) -> int:
        """Store trip observations posted by opted-in phones, keyed by their own id (a repeat replaces)."""
        rows = [(str(x["id"]), received_ts, x.get("installId"), x.get("createdTs"), json.dumps(x, separators=(",", ":"))) for x in items]
        self.conn.executemany("INSERT INTO telemetry (id, received_ts, install_id, created_ts, body) VALUES (?,?,?,?,?)", rows)
        self.conn.commit()
        return len(rows)

    @_serialized
    def telemetry(self, start_ts: float | None = None) -> list[dict]:
        q, args = "SELECT body FROM telemetry", []
        if start_ts is not None:
            q += " WHERE received_ts >= ?"; args.append(start_ts)
        return [json.loads(b) for (b,) in self.conn.execute(q + " ORDER BY received_ts", args)]

    @_serialized
    def telemetry_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0])

    @_serialized
    def snapshot(self, path: str | Path) -> Path:
        """Copy the database (an in-memory one included) to a file other processes can open read-only."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            p.unlink()
        dst = sqlite3.connect(str(p))
        try:
            self.conn.backup(dst)
        finally:
            dst.close()
        return p

    @_serialized
    def close(self) -> None:
        self.conn.close()
