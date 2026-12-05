"""Production NYC Subway Physics & Topology Feature Builder (DuckDB + Live Serving).

Promotes the 27 physically grounded transit features from R&D into production with strict
causality (every quantity is known at time ``t`` when the ego train serves ``u``) and exact
train-serve parity between offline DuckDB Parquet enrichment and live ``LearnedContext``:

1. **Physical Track-Level Leaders (5 features):**
   ``trk_gap_ahead``, ``trk_leader_lateness``, ``trk_leader_diff_route``,
   ``trk_leader2_lateness``, ``trk_gap_ratio`` keyed on ``(stop_id, phys_track)``
   (``actual_track`` -> ``sched_track`` -> NaN when track unknown), fixing wrong-track
   express/local phantom leaders and capturing cross-route shared-track following.
2. **Auto-Discovered Merge Junctions & Competing-Branch Pressure (4 features):**
   ``n_merges_ahead``, ``merge_other_max_lateness``, ``merge_other_min_gap``,
   ``merge_pressure_score`` from auto-discovered physical merge junctions
   ``(stop_id, actual_track)`` with >= 2 incoming upstream branches.
3. **496-Station Topology x Hourly Weather + CBTC + River Crossings (10 features):**
   ``frac_outdoor_ahead``, ``frac_open_cut_ahead``, ``n_river_crossings_ahead``,
   ``cbtc_frac_ahead``, ``outdoor_x_snow``, ``outdoor_x_precip``, ``outdoor_x_precip_3h``,
   ``outdoor_x_freeze``, ``outdoor_x_autumn_wet_leaf``, ``open_cut_x_autumn_wet_leaf``.
4. **Terminal Turnaround Carry-Over (3 features, origin-gated ``pos_u <= 3``):**
   ``inbound_lateness``, ``layover_slack``, ``turnaround_excess`` via exact ``train_id``
   relay with FIFO opposite-direction terminal fallback.
5. **Newell Dwell-Headway Crowding (5 features):**
   ``recent_stop_dwell_sec``, ``dest_recent_dwell_sec``, ``headway_excess_sec``,
   ``station_activity``, ``newell_crowding_pressure``.
"""
from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from ..sources.gtfs_static import NY_TZ, StaticGTFS, rt_trip_stem, rt_trip_suffix
from .features import StaticProvider, resolve_static

log = logging.getLogger("mta_delay_insights.models.physics")

# All 27 physics features promoted to production
PHYSICS_FEATURES: list[str] = [
    # 1. Physical track-level leader (5)
    "trk_gap_ahead",
    "trk_leader_lateness",
    "trk_leader_diff_route",
    "trk_leader2_lateness",
    "trk_gap_ratio",
    # 2. Downstream physical merge-junction pressure (4)
    "n_merges_ahead",
    "merge_other_max_lateness",
    "merge_other_min_gap",
    "merge_pressure_score",
    # 3. Structure, CBTC, river crossings, and weather x outdoor interactions (10)
    "frac_outdoor_ahead",
    "frac_open_cut_ahead",
    "n_river_crossings_ahead",
    "cbtc_frac_ahead",
    "outdoor_x_snow",
    "outdoor_x_precip",
    "outdoor_x_precip_3h",
    "outdoor_x_freeze",
    "outdoor_x_autumn_wet_leaf",
    "open_cut_x_autumn_wet_leaf",
    # 4. Terminal turnaround carry-over (origin-gated pos_u <= 3) (3)
    "inbound_lateness",
    "layover_slack",
    "turnaround_excess",
    # 5. Newell dwell-headway crowding (5)
    "recent_stop_dwell_sec",
    "dest_recent_dwell_sec",
    "headway_excess_sec",
    "station_activity",
    "newell_crowding_pressure",
]

# Full-corridor CBTC routes and CBTC-equipped trunk segments (2025-2026 MTA deployment)
CBTC_FULL_ROUTES = frozenset({"L", "7", "7X"})
_CBTC_STOP_RANGES: dict[str, tuple[int, int]] = {
    "L": (1, 29),
    "7": (1, 26),
    "G": (8, 21),
    "F": (1, 7),
}
_CBTC_STOP_EXTRA_RANGES: list[tuple[str, int, int]] = [
    ("F", 20, 39),  # Culver CBTC
    ("A", 24, 34),  # 8th Av CBTC (59 St - W 4 St)
]
_STOP_NUM_RE = re.compile(r"^([A-Z0-9])(\d{2})$")

MIN_VALID_TS = 1_700_000_000.0  # Filters 1970 corrupt partitions
MAX_VALID_DWELL_SEC = 3600.0    # Filters >1h stuck-poll corrupt records
_INVALID_TRACK_TOKENS = frozenset({"", "None", "nan", "NaN", "<NA>"})


def parent_stop_id(stop_id: str | None) -> str:
    """Strip directional N/S suffix from a GTFS platform stop_id (e.g. ``F23N`` -> ``F23``)."""
    if stop_id is None or (isinstance(stop_id, float) and np.isnan(stop_id)):
        return ""
    s = str(stop_id).strip()
    if len(s) >= 2 and s[-1] in ("N", "S"):
        return s[:-1]
    return s


def clean_track_id(actual_track: object, sched_track: object = None) -> str | None:
    """Resolve clean physical track identifier: ``actual_track`` -> ``sched_track`` -> ``None``."""
    for v in (actual_track, sched_track):
        if v is None:
            continue
        if isinstance(v, float) and np.isnan(v):
            continue
        s = str(v).strip()
        if s not in _INVALID_TRACK_TOKENS:
            return s
    return None


def clean_train_id(train_id: object) -> str | None:
    if train_id is None or (isinstance(train_id, float) and np.isnan(train_id)):
        return None
    s = str(train_id).strip()
    return None if s in _INVALID_TRACK_TOKENS else s


def is_cbtc_station(gtfs_stop_id: str, daytime_routes: str = "") -> float:
    """Return 1.0 if a parent station is on an active MTA CBTC corridor, else 0.0."""
    sid = str(gtfs_stop_id).strip()
    routes = set(str(daytime_routes or "").split())
    if routes & CBTC_FULL_ROUTES:
        return 1.0
    m = _STOP_NUM_RE.match(sid)
    if not m:
        return 0.0
    prefix, num = m.group(1), int(m.group(2))
    lo_hi = _CBTC_STOP_RANGES.get(prefix)
    if lo_hi and lo_hi[0] <= num <= lo_hi[1]:
        return 1.0
    for pfx, lo, hi in _CBTC_STOP_EXTRA_RANGES:
        if prefix == pfx and lo <= num <= hi:
            return 1.0
    return 0.0


def load_station_topology(lake_or_path: str | Path | pd.DataFrame | None) -> pd.DataFrame:
    """Load station topology table (outdoor, open_cut, cbtc, borough, activity proxy).

    Accepts a DataFrame, a path to ``stations.csv.gz``, or a lake root directory.
    Returns one row per ``parent_stop_id`` with columns:
    ``parent_stop_id, outdoor, open_cut, cbtc, borough, station_activity``.
    """
    cols = ["parent_stop_id", "outdoor", "open_cut", "cbtc", "borough", "station_activity"]
    if lake_or_path is None:
        return pd.DataFrame(columns=cols)
    if isinstance(lake_or_path, pd.DataFrame):
        df = lake_or_path.copy()
        if set(cols) <= set(df.columns):
            out = df[cols].copy()
            out["parent_stop_id"] = out["parent_stop_id"].astype(str).str.strip()
            for c in ("outdoor", "open_cut", "cbtc", "station_activity"):
                out[c] = pd.to_numeric(out[c], errors="coerce").astype(np.float32)
            out["borough"] = out["borough"].fillna("UNK").astype(str).str.strip()
            return out.drop_duplicates("parent_stop_id", keep="first").reset_index(drop=True)
    else:
        p = Path(lake_or_path)
        if p.is_dir():
            cand = p / "context" / "stations.csv.gz"
            p = cand if cand.exists() else (p / "stations.csv.gz")
        if not p.exists():
            return pd.DataFrame(columns=cols)
        df = pd.read_csv(p, low_memory=False)
    if df.empty:
        return pd.DataFrame(columns=cols)

    id_col = "gtfs_stop_id" if "gtfs_stop_id" in df.columns else ("parent_stop_id" if "parent_stop_id" in df.columns else None)
    if id_col is None:
        return pd.DataFrame(columns=cols)

    out = pd.DataFrame()
    out["parent_stop_id"] = df[id_col].astype(str).str.strip()
    struct = df["structure"].fillna("Subway").astype(str).str.strip() if "structure" in df.columns else pd.Series("Subway", index=df.index)
    out["outdoor"] = (struct != "Subway").astype(np.float32)
    out["open_cut"] = (struct == "Open Cut").astype(np.float32)
    routes_s = df["daytime_routes"].fillna("").astype(str) if "daytime_routes" in df.columns else pd.Series("", index=df.index)
    out["cbtc"] = [is_cbtc_station(sid, rts) for sid, rts in zip(out["parent_stop_id"], routes_s)]
    out["cbtc"] = out["cbtc"].astype(np.float32)
    out["borough"] = df["borough"].fillna("UNK").astype(str).str.strip() if "borough" in df.columns else "UNK"

    n_routes = routes_s.map(lambda s: max(1, len(s.split()))).astype(float)
    if "complex_id" in df.columns:
        c_sizes = df["complex_id"].map(df["complex_id"].value_counts()).fillna(1.0).astype(float)
    else:
        c_sizes = pd.Series(1.0, index=df.index)
    cbd = df["cbd"].fillna(False).astype(bool).astype(float) if "cbd" in df.columns else pd.Series(0.0, index=df.index)
    out["station_activity"] = (0.5 + 0.35 * n_routes + 0.45 * np.log1p(c_sizes) + 0.85 * cbd).astype(np.float32)
    return out.drop_duplicates("parent_stop_id", keep="first").reset_index(drop=True)


@dataclass
class StationTopologyIndex:
    """O(1) dictionary-backed station topology lookup for live serving with graceful NaN fallback."""
    outdoor: dict[str, float]
    open_cut: dict[str, float]
    cbtc: dict[str, float]
    borough: dict[str, str]
    activity: dict[str, float]

    @classmethod
    def from_source(cls, lake_or_path: str | Path | pd.DataFrame | None) -> "StationTopologyIndex":
        tbl = load_station_topology(lake_or_path)
        if tbl.empty:
            return cls({}, {}, {}, {}, {})
        pids = tbl["parent_stop_id"].astype(str).tolist()
        return cls(
            outdoor=dict(zip(pids, tbl["outdoor"].astype(float).tolist())),
            open_cut=dict(zip(pids, tbl["open_cut"].astype(float).tolist())),
            cbtc=dict(zip(pids, tbl["cbtc"].astype(float).tolist())),
            borough=dict(zip(pids, tbl["borough"].astype(str).tolist())),
            activity=dict(zip(pids, tbl["station_activity"].astype(float).tolist())),
        )

    @property
    def loaded(self) -> bool:
        return bool(self.outdoor)

    def stop_activity(self, stop_id: str) -> float:
        if not self.loaded:
            return float("nan")
        return float(self.activity.get(parent_stop_id(stop_id), 1.0))

    def stop_outdoor(self, stop_id: str) -> float:
        if not self.loaded:
            return float("nan")
        return float(self.outdoor.get(parent_stop_id(stop_id), 0.0))

    def stop_cbtc(self, stop_id: str) -> float:
        if not self.loaded:
            return float("nan")
        return float(self.cbtc.get(parent_stop_id(stop_id), 0.0))

    def corridor_stats(self, path: tuple[str, ...] | list[str]) -> tuple[float, float, float, float]:
        """Compute ``(frac_outdoor, frac_open_cut, n_river_crossings, cbtc_frac)`` along ``path = (u, ..., d)``.

        Matches offline SQL cumulative-sum differences ``(d_cs - u_cs) / (d_seq - u_seq)`` identically
        when topology is loaded, and returns ``(NaN, NaN, NaN, NaN)`` when ``stations.csv.gz`` is absent.
        """
        nan = float("nan")
        if not self.loaded:
            return nan, nan, nan, nan
        if not path or len(path) < 2:
            return 0.0, 0.0, 0.0, 0.0
        n_hops = float(len(path) - 1)
        out_sum = 0.0
        oc_sum = 0.0
        cbtc_sum = 0.0
        riv = 0.0
        prev_b = self.borough.get(parent_stop_id(path[0]), "UNK")
        for sid in path[1:]:
            pid = parent_stop_id(sid)
            out_sum += self.outdoor.get(pid, 0.0)
            oc_sum += self.open_cut.get(pid, 0.0)
            cbtc_sum += self.cbtc.get(pid, 0.0)
            cur_b = self.borough.get(pid, "UNK")
            if prev_b != "UNK" and cur_b != "UNK" and prev_b != cur_b:
                riv += 1.0
            prev_b = cur_b
        return out_sum / n_hops, oc_sum / n_hops, riv, cbtc_sum / n_hops


def discover_merge_junctions(
    arrivals: pd.DataFrame,
    *,
    min_branch_count: int = 10,
    min_branch_share: float = 0.05,
    min_confidence: float = 0.6,
    con: duckdb.DuckDBPyConnection | None = None,
) -> pd.DataFrame:
    """Auto-discover physical merge junctions ``(stop_id, actual_track)`` with >= 2 incoming upstream branches.

    Returns one row per incoming branch edge of every discovered merge junction:
    ``stop_id, actual_track, prev_stop, branch_n, total_n, branch_share, n_branches``.
    """
    cols = ["stop_id", "actual_track", "prev_stop", "branch_n", "total_n", "branch_share", "n_branches"]
    if arrivals is None or arrivals.empty or "actual_track" not in arrivals.columns:
        return pd.DataFrame(columns=cols)

    a = arrivals[
        ["trip_key", "route_id", "stop_id", "actual_track", "arrival_ts"]
        + (["confidence"] if "confidence" in arrivals.columns else [])
    ].copy()
    if "confidence" in a.columns:
        a = a[pd.to_numeric(a["confidence"], errors="coerce").fillna(0.0) >= min_confidence]
    a = a[a["actual_track"].notna()].copy()
    if a.empty:
        return pd.DataFrame(columns=cols)
    a["actual_track"] = a["actual_track"].astype(str).str.strip()
    a = a[~a["actual_track"].isin(_INVALID_TRACK_TOKENS)]
    if a.empty:
        return pd.DataFrame(columns=cols)

    own_con = con is None
    if own_con:
        con = duckdb.connect(":memory:")
        con.execute(f"SET threads = {max(1, os.cpu_count() or 1)}")
    try:
        con.register("_mj_arr", a[["trip_key", "route_id", "stop_id", "actual_track", "arrival_ts"]])
        df = con.execute(f"""
            WITH dedup AS (
                SELECT trip_key, route_id, stop_id, actual_track, MIN(arrival_ts) AS arrival_ts
                FROM _mj_arr
                GROUP BY 1, 2, 3, 4
            ),
            seq AS (
                SELECT trip_key, stop_id, actual_track, arrival_ts,
                       LAG(stop_id) OVER (PARTITION BY trip_key ORDER BY arrival_ts, stop_id) AS prev_stop
                FROM dedup
            ),
            edges AS (
                SELECT stop_id, actual_track, prev_stop, COUNT(*) AS branch_n
                FROM seq
                WHERE prev_stop IS NOT NULL AND prev_stop != stop_id
                GROUP BY 1, 2, 3
                HAVING COUNT(*) >= {int(min_branch_count)}
            ),
            tot AS (
                SELECT stop_id, actual_track, SUM(branch_n) AS total_n
                FROM edges
                GROUP BY 1, 2
            ),
            valid_branches AS (
                SELECT e.stop_id, e.actual_track, e.prev_stop, e.branch_n, t.total_n,
                       CAST(e.branch_n AS DOUBLE) / GREATEST(CAST(t.total_n AS DOUBLE), 1.0) AS branch_share
                FROM edges e
                JOIN tot t USING (stop_id, actual_track)
                WHERE CAST(e.branch_n AS DOUBLE) / GREATEST(CAST(t.total_n AS DOUBLE), 1.0) >= {float(min_branch_share)}
            ),
            junctions AS (
                SELECT stop_id, actual_track, COUNT(*) AS n_branches
                FROM valid_branches
                GROUP BY 1, 2
                HAVING COUNT(*) >= 2
            )
            SELECT vb.stop_id, vb.actual_track, vb.prev_stop,
                   CAST(vb.branch_n AS BIGINT) AS branch_n,
                   CAST(vb.total_n AS BIGINT) AS total_n,
                   vb.branch_share,
                   CAST(j.n_branches AS INTEGER) AS n_branches
            FROM valid_branches vb
            JOIN junctions j USING (stop_id, actual_track)
            ORDER BY vb.total_n DESC, vb.stop_id, vb.actual_track, vb.branch_n DESC
        """).df()
    finally:
        if own_con:
            con.close()
    return df if not df.empty else pd.DataFrame(columns=cols)


def merge_junctions_to_records(mj: pd.DataFrame | None) -> list[dict]:
    """Serialize discovered merge junctions to compact JSON-safe records."""
    if mj is None or mj.empty:
        return []
    cols = [c for c in ("stop_id", "actual_track", "prev_stop", "branch_n", "total_n", "branch_share", "n_branches") if c in mj.columns]
    out = []
    for row in mj[cols].itertuples(index=False):
        d = dict(zip(cols, row))
        for k in ("branch_n", "total_n", "n_branches"):
            if k in d and d[k] is not None:
                d[k] = int(d[k])
        if "branch_share" in d and d["branch_share"] is not None:
            d["branch_share"] = round(float(d["branch_share"]), 4)
        out.append(d)
    return out


def merge_junctions_from_records(records: list[dict] | None) -> pd.DataFrame:
    cols = ["stop_id", "actual_track", "prev_stop", "branch_n", "total_n", "branch_share", "n_branches"]
    if not records:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(records)
    for c in cols:
        if c not in df.columns:
            df[c] = np.nan
    return df[cols].reset_index(drop=True)


def clean_dwells_df(dwells: pd.DataFrame | None) -> pd.DataFrame:
    """Filter corrupt 1970 timestamps, negative/extreme (>1h) dwells, and missing keys."""
    cols = ["stop_id", "stopped_to_ts", "dwell_sec"]
    if dwells is None or dwells.empty:
        return pd.DataFrame(columns=cols)
    d = dwells.copy()
    if "stopped_to_ts" not in d.columns:
        if "stopped_from_ts" in d.columns and "dwell_sec" in d.columns:
            d["stopped_to_ts"] = pd.to_numeric(d["stopped_from_ts"], errors="coerce") + pd.to_numeric(d["dwell_sec"], errors="coerce")
        else:
            return pd.DataFrame(columns=cols)
    d["stopped_to_ts"] = pd.to_numeric(d["stopped_to_ts"], errors="coerce")
    d["dwell_sec"] = pd.to_numeric(d["dwell_sec"], errors="coerce")
    mask = (
        d["stop_id"].notna()
        & d["stopped_to_ts"].notna()
        & (d["stopped_to_ts"] >= MIN_VALID_TS)
        & d["dwell_sec"].notna()
        & (d["dwell_sec"] > 0.0)
        & (d["dwell_sec"] <= MAX_VALID_DWELL_SEC)
    )
    if "stopped_from_ts" in d.columns:
        sf = pd.to_numeric(d["stopped_from_ts"], errors="coerce")
        mask &= sf.notna() & (sf >= MIN_VALID_TS)
    d = d.loc[mask, ["stop_id", "stopped_to_ts", "dwell_sec"]].copy()
    d["stop_id"] = d["stop_id"].astype(str)
    return d.reset_index(drop=True)


def _service_midnight_epoch(d: date) -> float:
    return datetime(d.year, d.month, d.day, 12, 0, tzinfo=NY_TZ).timestamp() - 43200.0


def _build_day_schedule_table(static: StaticGTFS, sd: date, cache: dict) -> pd.DataFrame:
    key = (id(static), sd)
    if key in cache:
        return cache[key]
    cols = ["service_date", "stop_id", "route_id", "trip_id", "suffix", "stem", "sched_arrival_ts", "sched_headway_sec"]
    active = static.active_services(sd)
    if not active:
        df = pd.DataFrame(columns=cols)
        cache[key] = df
        return df
    trips = static.trips[static.trips["service_id"].isin(active)][["trip_id", "route_id"]]
    if trips.empty:
        df = pd.DataFrame(columns=cols)
        cache[key] = df
        return df
    st = static.stop_times[["trip_id", "stop_id", "arrival_sec"]].merge(trips, on="trip_id", how="inner")
    if st.empty:
        df = pd.DataFrame(columns=cols)
        cache[key] = df
        return df
    midnight = _service_midnight_epoch(sd)
    st["sched_arrival_ts"] = midnight + st["arrival_sec"].astype(float)
    st = st.sort_values(["stop_id", "route_id", "sched_arrival_ts"]).reset_index(drop=True)
    st["sched_headway_sec"] = st.groupby(["stop_id", "route_id"], sort=False)["sched_arrival_ts"].diff()
    st["service_date"] = sd.isoformat()
    st["route_id"] = st["route_id"].astype(str)
    st["suffix"] = st["trip_id"].map(rt_trip_suffix)
    st["stem"] = st["trip_id"].map(rt_trip_stem)
    out = st[cols]
    cache[key] = out
    return out


def _attach_arrival_lateness(
    arrivals: pd.DataFrame,
    feature_df: pd.DataFrame,
    static: StaticProvider | None,
    con: duckdb.DuckDBPyConnection,
    match_tolerance_sec: float = 900.0,
) -> pd.DataFrame:
    """Ensure every arrival row has ``lateness_sec``, ``sched_arrival_ts``, and ``sched_headway_sec``."""
    a = arrivals.copy()
    a = a.drop_duplicates(["trip_key", "stop_id"]).reset_index(drop=True)
    for col in ("actual_track", "sched_track", "train_id"):
        if col not in a.columns:
            a[col] = None
    if "direction" not in a.columns:
        a["direction"] = a["stop_id"].astype(str).str[-1].where(a["stop_id"].astype(str).str[-1].isin(["N", "S"]), "")
    else:
        a["direction"] = a["direction"].fillna("").astype(str)
    a["route_id"] = a["route_id"].astype(str)
    a["stop_id"] = a["stop_id"].astype(str)
    a["trip_key"] = a["trip_key"].astype(str)
    a["arrival_ts"] = pd.to_numeric(a["arrival_ts"], errors="coerce")
    a = a[a["arrival_ts"].notna()].reset_index(drop=True)

    has_lat = "lateness_sec" in a.columns and a["lateness_sec"].notna().any()
    has_sched = "sched_arrival_ts" in a.columns and a["sched_arrival_ts"].notna().any()

    if not (has_lat and has_sched):
        parts = []
        if {"trip_key", "u", "t", "lateness_u"} <= set(feature_df.columns):
            u_cols = ["trip_key", "u", "t", "lateness_u"] + (
                ["sched_headway_sec"] if "sched_headway_sec" in feature_df.columns else []
            )
            u_df = feature_df[u_cols].drop_duplicates(["trip_key", "u"]).rename(columns={"u": "stop_id", "lateness_u": "_f_lat"})
            u_df["_f_sched"] = pd.to_numeric(u_df["t"], errors="coerce") - pd.to_numeric(u_df["_f_lat"], errors="coerce")
            if "sched_headway_sec" in u_df.columns:
                u_df = u_df.rename(columns={"sched_headway_sec": "_f_hw"})
            else:
                u_df["_f_hw"] = np.nan
            parts.append(u_df[["trip_key", "stop_id", "_f_lat", "_f_sched", "_f_hw"]])
        if {"trip_key", "d", "t_d", "sched_d", "lateness_u", "delta_sec"} <= set(feature_df.columns):
            d_df = feature_df[["trip_key", "d", "t_d", "sched_d", "lateness_u", "delta_sec"]].drop_duplicates(["trip_key", "d"])
            d_df = d_df.rename(columns={"d": "stop_id", "sched_d": "_f_sched"})
            d_df["_f_lat"] = pd.to_numeric(d_df["lateness_u"], errors="coerce") + pd.to_numeric(d_df["delta_sec"], errors="coerce")
            d_df["_f_hw"] = np.nan
            parts.append(d_df[["trip_key", "stop_id", "_f_lat", "_f_sched", "_f_hw"]])
        if parts:
            f_ref = pd.concat(parts, ignore_index=True).drop_duplicates(["trip_key", "stop_id"], keep="first")
            a = a.merge(f_ref, on=["trip_key", "stop_id"], how="left")
            for dst, src in (("lateness_sec", "_f_lat"), ("sched_arrival_ts", "_f_sched"), ("sched_headway_sec", "_f_hw")):
                if dst not in a.columns:
                    a[dst] = a[src]
                else:
                    a[dst] = a[dst].fillna(a[src])
            a = a.drop(columns=["_f_lat", "_f_sched", "_f_hw"])

    missing = a["lateness_sec"].isna() if "lateness_sec" in a.columns else pd.Series(True, index=a.index)
    if static is not None and missing.mean() > 0.05 and "trip_id" in a.columns:
        from ..analysis.schedule_match import service_date_of
        sub = a.loc[missing].copy()
        starts = sub["start_date"] if "start_date" in sub.columns else [None] * len(sub)
        sds = [service_date_of(float(t), s, tid) for t, s, tid in zip(sub["arrival_ts"], starts, sub["trip_id"])]
        sub["service_date"] = [d.isoformat() for d in sds]
        sub["suffix"] = sub["trip_id"].map(rt_trip_suffix)
        sub["stem"] = sub["trip_id"].map(rt_trip_stem)
        sched_cache: dict = {}
        s_frames = []
        for d in sorted(set(sds)):
            st = resolve_static(static, d)
            if st is not None:
                sf = _build_day_schedule_table(st, d, sched_cache)
                if len(sf):
                    s_frames.append(sf)
        if s_frames:
            sched_all = pd.concat(s_frames, ignore_index=True)
            con.register("_ph_sub", sub[["trip_key", "route_id", "stop_id", "arrival_ts", "service_date", "suffix", "stem"]])
            con.register("_ph_sched", sched_all)
            matched = con.execute(f"""
                WITH s_suf AS (
                    SELECT service_date, stop_id, suffix, sched_arrival_ts, sched_headway_sec
                    FROM _ph_sched
                    QUALIFY ROW_NUMBER() OVER (PARTITION BY service_date, stop_id, suffix ORDER BY sched_arrival_ts) = 1
                ),
                s_stm AS (
                    SELECT service_date, stop_id, stem, sched_arrival_ts, sched_headway_sec
                    FROM _ph_sched
                    QUALIFY ROW_NUMBER() OVER (PARTITION BY service_date, stop_id, stem ORDER BY sched_arrival_ts) = 1
                ),
                s_near AS (
                    SELECT service_date, stop_id, route_id, sched_arrival_ts, sched_headway_sec
                    FROM _ph_sched
                    ORDER BY service_date, stop_id, route_id, sched_arrival_ts
                ),
                p12 AS (
                    SELECT a.*,
                           COALESCE(s1.sched_arrival_ts, s2.sched_arrival_ts) AS s12,
                           COALESCE(s1.sched_headway_sec, s2.sched_headway_sec) AS h12
                    FROM _ph_sub a
                    LEFT JOIN s_suf s1 ON a.service_date = s1.service_date AND a.stop_id = s1.stop_id AND a.suffix = s1.suffix
                    LEFT JOIN s_stm s2 ON s1.sched_arrival_ts IS NULL AND a.service_date = s2.service_date AND a.stop_id = s2.stop_id AND a.stem = s2.stem
                ),
                unm AS (SELECT * FROM p12 WHERE s12 IS NULL),
                ub AS (
                    SELECT u.trip_key, u.stop_id, sb.sched_arrival_ts AS b_ts, sb.sched_headway_sec AS b_hw
                    FROM unm u
                    ASOF LEFT JOIN s_near sb
                      ON u.service_date = sb.service_date AND u.stop_id = sb.stop_id AND u.route_id = sb.route_id
                     AND u.arrival_ts >= sb.sched_arrival_ts
                ),
                res AS (
                    SELECT p.trip_key, p.stop_id,
                           COALESCE(p.s12, CASE WHEN ub.b_ts IS NOT NULL AND ABS(p.arrival_ts - ub.b_ts) <= {float(match_tolerance_sec)} THEN ub.b_ts END) AS _m_sched,
                           COALESCE(p.h12, ub.b_hw) AS _m_hw,
                           p.arrival_ts
                    FROM p12 p
                    LEFT JOIN ub ON p.s12 IS NULL AND p.trip_key = ub.trip_key AND p.stop_id = ub.stop_id
                )
                SELECT trip_key, stop_id, _m_sched, _m_hw, (arrival_ts - _m_sched) AS _m_lat
                FROM res
                WHERE _m_sched IS NOT NULL AND (arrival_ts - _m_sched) > -900.0 AND (arrival_ts - _m_sched) < 5400.0
            """).df()
            if len(matched):
                a = a.merge(matched, on=["trip_key", "stop_id"], how="left")
                a["lateness_sec"] = a["lateness_sec"].fillna(a["_m_lat"])
                a["sched_arrival_ts"] = a["sched_arrival_ts"].fillna(a["_m_sched"])
                a["sched_headway_sec"] = a["sched_headway_sec"].fillna(a["_m_hw"])
                a = a.drop(columns=["_m_sched", "_m_hw", "_m_lat"])

    for c in ("lateness_sec", "sched_arrival_ts", "sched_headway_sec"):
        if c not in a.columns:
            a[c] = np.nan
    return a


def attach_weather_physics_interactions(
    df: pd.DataFrame,
    *,
    weather_hourly: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Compute the 6 outdoor x weather physical interaction columns in place (returns ``df``).

    Shared identically by both offline :func:`enrich_features_duckdb` and live
    :class:`mta_delay_insights.realtime.learned.LearnedContext` for zero train-serve skew.
    Preserves NaN gracefully when ``frac_outdoor_ahead`` / ``frac_open_cut_ahead`` are NaN.
    """
    if df is None or df.empty:
        for c in (
            "outdoor_x_snow", "outdoor_x_precip", "outdoor_x_precip_3h",
            "outdoor_x_freeze", "outdoor_x_autumn_wet_leaf", "open_cut_x_autumn_wet_leaf",
        ):
            if df is not None and c not in df.columns:
                df[c] = np.array([], dtype=np.float32)
        return df

    n = len(df)
    frac_out = pd.to_numeric(df["frac_outdoor_ahead"], errors="coerce").values.astype(np.float64) if "frac_outdoor_ahead" in df.columns else np.full(n, np.nan)
    frac_oc = pd.to_numeric(df["frac_open_cut_ahead"], errors="coerce").values.astype(np.float64) if "frac_open_cut_ahead" in df.columns else np.full(n, np.nan)
    t_vals = pd.to_numeric(df["t"], errors="coerce").values.astype(np.float64)

    snow_cm = pd.to_numeric(df["snow_cm"], errors="coerce").fillna(0.0).values.astype(np.float64) if "snow_cm" in df.columns else np.zeros(n)
    if "precip_hr_mm" in df.columns and df["precip_hr_mm"].notna().any():
        precip_mm = pd.to_numeric(df["precip_hr_mm"], errors="coerce").fillna(0.0).values.astype(np.float64)
    elif "precip_mm" in df.columns:
        precip_mm = pd.to_numeric(df["precip_mm"], errors="coerce").fillna(0.0).values.astype(np.float64)
    else:
        precip_mm = np.zeros(n)
    precip_3h = pd.to_numeric(df["precip_3h_mm"], errors="coerce").fillna(0.0).values.astype(np.float64) if "precip_3h_mm" in df.columns else precip_mm
    temp_c = pd.to_numeric(df["temp_c"], errors="coerce").values.astype(np.float64) if "temp_c" in df.columns else np.full(n, np.nan)

    if weather_hourly is not None and not weather_hourly.empty and ("snow_cm" not in df.columns or df["snow_cm"].isna().all()):
        wh = weather_hourly.copy()
        ts_dt = pd.to_datetime(wh["ts"])
        if ts_dt.dt.tz is None:
            ts_dt = ts_dt.dt.tz_localize(NY_TZ, ambiguous="NaT", nonexistent="shift_forward")
        wh["_ts"] = ts_dt.astype("int64") / 1e9
        wh = wh[wh["_ts"].notna()].sort_values("_ts").reset_index(drop=True)
        wh["_p3h"] = pd.to_numeric(wh.get("precip_mm", 0.0), errors="coerce").fillna(0.0).rolling(3, min_periods=1).sum()
        idx = np.clip(np.searchsorted(wh["_ts"].values, t_vals, side="right") - 1, 0, len(wh) - 1)
        valid_w = (t_vals - wh["_ts"].values[idx]) <= 7200.0
        snow_cm = np.where(valid_w, pd.to_numeric(wh.get("snow_cm", 0.0), errors="coerce").fillna(0.0).values[idx], 0.0)
        precip_mm = np.where(valid_w, pd.to_numeric(wh.get("precip_mm", 0.0), errors="coerce").fillna(0.0).values[idx], 0.0)
        precip_3h = np.where(valid_w, wh["_p3h"].values[idx], 0.0)
        temp_c = np.where(valid_w, pd.to_numeric(wh.get("temp_c", np.nan), errors="coerce").values[idx], np.nan)

    freeze_flag = np.where(np.isfinite(temp_c) & (temp_c <= 0.0), 1.0, 0.0)
    months = pd.to_datetime(t_vals, unit="s", utc=True).tz_convert(NY_TZ).month.values
    autumn_wet_leaf = np.where(((months == 10) | (months == 11)) & (precip_3h > 0.0), 1.0, 0.0)

    df["outdoor_x_snow"] = (frac_out * snow_cm).astype(np.float32)
    df["outdoor_x_precip"] = (frac_out * precip_mm).astype(np.float32)
    df["outdoor_x_precip_3h"] = (frac_out * precip_3h).astype(np.float32)
    df["outdoor_x_freeze"] = (frac_out * freeze_flag).astype(np.float32)
    df["outdoor_x_autumn_wet_leaf"] = (frac_out * autumn_wet_leaf).astype(np.float32)
    df["open_cut_x_autumn_wet_leaf"] = (frac_oc * autumn_wet_leaf).astype(np.float32)
    return df


def enrich_features_duckdb(
    feature_df: pd.DataFrame,
    arrivals_df: pd.DataFrame,
    *,
    stations: str | Path | pd.DataFrame | None = None,
    dwells_df: pd.DataFrame | None = None,
    weather_hourly: pd.DataFrame | None = None,
    merge_junctions: pd.DataFrame | None = None,
    static: StaticProvider | None = None,
    min_branch_count: int = 10,
    min_branch_share: float = 0.05,
    threads: int | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
) -> pd.DataFrame:
    """Append all 27 NYC subway physics & topology features onto a DuckDB feature DataFrame.

    Every appended column is strictly causal (uses only observations at time ``< t``) and cast to
    ``float32``. Safe on empty inputs and preserves input row order and index.
    """
    if feature_df is None or feature_df.empty:
        out = feature_df.copy() if feature_df is not None else pd.DataFrame()
        for c in PHYSICS_FEATURES:
            out[c] = np.array([], dtype=np.float32)
        return out

    base = feature_df.copy()
    orig_index = base.index
    base = base.reset_index(drop=True)
    base["_row_id"] = np.arange(len(base), dtype=np.int64)

    own_con = con is None
    if own_con:
        con = duckdb.connect(":memory:")
        n_thr = int(threads or os.cpu_count() or 1)
        con.execute(f"SET threads = {max(1, n_thr)}")

    try:
        st_tbl = load_station_topology(stations)
        has_stations = not st_tbl.empty
        if not has_stations:
            st_tbl = pd.DataFrame({
                "parent_stop_id": pd.Series([], dtype="object"),
                "outdoor": pd.Series([], dtype="float32"),
                "open_cut": pd.Series([], dtype="float32"),
                "cbtc": pd.Series([], dtype="float32"),
                "borough": pd.Series([], dtype="object"),
                "station_activity": pd.Series([], dtype="float32"),
            })

        if arrivals_df is not None and not arrivals_df.empty:
            arr = _attach_arrival_lateness(arrivals_df, base, static, con)
        else:
            u_part = base[["trip_key", "route_id", "direction", "u", "t", "lateness_u"]].drop_duplicates(["trip_key", "u"])
            u_part = u_part.rename(columns={"u": "stop_id", "t": "arrival_ts", "lateness_u": "lateness_sec"})
            u_part["sched_arrival_ts"] = u_part["arrival_ts"] - u_part["lateness_sec"]
            u_part["sched_headway_sec"] = np.nan
            u_part["actual_track"] = None
            u_part["sched_track"] = None
            u_part["train_id"] = None
            arr = u_part.reset_index(drop=True)

        trk_a = arr["actual_track"].astype(object).where(arr["actual_track"].notna(), None)
        trk_s = arr["sched_track"].astype(object).where(arr["sched_track"].notna(), None)
        arr["phys_track"] = [clean_track_id(a_v, s_v) or "__UNK__" for a_v, s_v in zip(trk_a, trk_s)]
        arr["parent_stop_id"] = arr["stop_id"].map(parent_stop_id)
        arr["train_id_clean"] = arr["train_id"].map(clean_train_id)

        if merge_junctions is None:
            mj_df = discover_merge_junctions(
                arr, min_branch_count=min_branch_count, min_branch_share=min_branch_share, con=con
            )
        else:
            mj_df = merge_junctions.copy()
        if mj_df.empty:
            mj_df = pd.DataFrame(columns=["stop_id", "actual_track", "prev_stop", "branch_n", "total_n", "branch_share", "n_branches"])

        dw_df = clean_dwells_df(dwells_df)

        base_cols = [c for c in ["_row_id", "trip_key", "route_id", "direction", "u", "d", "t", "k",
                                 "pos_u", "gap_ahead_sec", "sched_headway_sec"] if c in base.columns]
        con.register("_ph_base", base[base_cols])
        con.register("_ph_arr", arr[["trip_key", "route_id", "direction", "stop_id", "parent_stop_id",
                                     "arrival_ts", "lateness_sec", "sched_arrival_ts", "sched_headway_sec",
                                     "phys_track", "train_id_clean"]])
        con.register("_ph_st", st_tbl)
        con.register("_ph_mj", mj_df[["stop_id", "actual_track", "prev_stop"]])
        con.register("_ph_dw", dw_df)

        pos_u_expr = "b.pos_u" if "pos_u" in base.columns else "CAST(NULL AS DOUBLE)"
        gap_ahead_expr = "b.gap_ahead_sec" if "gap_ahead_sec" in base.columns else "CAST(NULL AS DOUBLE)"
        sched_hw_expr = "b.sched_headway_sec" if "sched_headway_sec" in base.columns else "CAST(NULL AS DOUBLE)"

        phys = con.execute(f"""
            WITH arr_seq AS (
                SELECT a.*,
                       CAST(ROW_NUMBER() OVER (PARTITION BY a.trip_key ORDER BY a.arrival_ts, a.stop_id) - 1 AS INTEGER) AS seq,
                       COUNT(*) OVER (PARTITION BY a.trip_key) AS trip_len,
                       LAG(a.stop_id) OVER (PARTITION BY a.trip_key ORDER BY a.arrival_ts, a.stop_id) AS prev_stop,
                       COALESCE(st.outdoor, 0.0) AS stop_outdoor,
                       COALESCE(st.open_cut, 0.0) AS stop_open_cut,
                       COALESCE(st.cbtc, 0.0) AS stop_cbtc,
                       COALESCE(st.borough, 'UNK') AS stop_borough,
                       COALESCE(st.station_activity, 1.0) AS stop_activity
                FROM _ph_arr a
                LEFT JOIN _ph_st st ON a.parent_stop_id = st.parent_stop_id
            ),
            arr_trk AS (
                SELECT *,
                       arrival_ts - LAG(arrival_ts, 1) OVER (PARTITION BY stop_id, phys_track ORDER BY arrival_ts, trip_key) AS raw_trk_gap1,
                       LAG(lateness_sec, 1) OVER (PARTITION BY stop_id, phys_track ORDER BY arrival_ts, trip_key) AS raw_trk_lead1_lat,
                       LAG(route_id, 1) OVER (PARTITION BY stop_id, phys_track ORDER BY arrival_ts, trip_key) AS raw_trk_lead1_route,
                       arrival_ts - LAG(arrival_ts, 2) OVER (PARTITION BY stop_id, phys_track ORDER BY arrival_ts, trip_key) AS raw_trk_gap2,
                       LAG(lateness_sec, 2) OVER (PARTITION BY stop_id, phys_track ORDER BY arrival_ts, trip_key) AS raw_trk_lead2_lat,
                       LAG(stop_borough, 1) OVER (PARTITION BY trip_key ORDER BY seq) AS prev_borough
                FROM arr_seq
            ),
            arr_enriched AS (
                SELECT *,
                       CASE WHEN phys_track != '__UNK__' AND raw_trk_gap1 IS NOT NULL AND raw_trk_gap1 >= 0.0 AND raw_trk_gap1 <= 3600.0
                            THEN raw_trk_gap1 ELSE NULL END AS trk_gap_ahead,
                       CASE WHEN phys_track != '__UNK__' AND raw_trk_gap1 IS NOT NULL AND raw_trk_gap1 >= 0.0 AND raw_trk_gap1 <= 3600.0
                            THEN raw_trk_lead1_lat ELSE NULL END AS trk_leader_lateness,
                       CASE WHEN phys_track != '__UNK__' AND raw_trk_gap1 IS NOT NULL AND raw_trk_gap1 >= 0.0 AND raw_trk_gap1 <= 3600.0
                                 AND raw_trk_lead1_route IS NOT NULL
                            THEN CAST(raw_trk_lead1_route != route_id AS DOUBLE) ELSE NULL END AS trk_leader_diff_route,
                       CASE WHEN phys_track != '__UNK__' AND raw_trk_gap2 IS NOT NULL AND raw_trk_gap2 >= 0.0 AND raw_trk_gap2 <= 7200.0
                            THEN raw_trk_lead2_lat ELSE NULL END AS trk_leader2_lateness,
                       SUM(stop_outdoor) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_outdoor,
                       SUM(stop_open_cut) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_open_cut,
                       SUM(stop_cbtc) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_cbtc,
                       SUM(CASE WHEN prev_borough IS NOT NULL AND prev_borough != 'UNK' AND stop_borough != 'UNK' AND prev_borough != stop_borough
                                THEN 1.0 ELSE 0.0 END) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_river
                FROM arr_trk
            ),
            trip_ends AS (
                SELECT trip_key,
                       ANY_VALUE(route_id) AS route_id,
                       ANY_VALUE(direction) AS direction,
                       ANY_VALUE(train_id_clean) AS train_id_clean,
                       FIRST(parent_stop_id ORDER BY seq) AS origin_parent,
                       FIRST(arrival_ts ORDER BY seq) AS origin_ts,
                       FIRST(sched_arrival_ts ORDER BY seq) AS origin_sched_ts,
                       LAST(parent_stop_id ORDER BY seq) AS term_parent,
                       LAST(arrival_ts ORDER BY seq) AS term_ts,
                       LAST(sched_arrival_ts ORDER BY seq) AS term_sched_ts,
                       LAST(lateness_sec ORDER BY seq) AS term_lateness
                FROM arr_enriched
                GROUP BY trip_key
            ),
            turn_tid AS (
                SELECT o.trip_key,
                       i.term_lateness AS tid_in_lat,
                       i.term_sched_ts AS tid_in_sched
                FROM trip_ends o
                ASOF LEFT JOIN (
                    SELECT * FROM trip_ends WHERE train_id_clean IS NOT NULL AND term_lateness IS NOT NULL
                    ORDER BY train_id_clean, term_ts
                ) i
                  ON o.train_id_clean = i.train_id_clean
                 AND o.origin_ts > i.term_ts
                WHERE o.train_id_clean IS NOT NULL
                  AND i.trip_key IS NOT NULL
                  AND i.trip_key != o.trip_key
                  AND (o.origin_ts - i.term_ts) BETWEEN 60.0 AND 3600.0
            ),
            turn_fifo AS (
                SELECT o.trip_key,
                       i.term_lateness AS fifo_in_lat,
                       i.term_sched_ts AS fifo_in_sched
                FROM trip_ends o
                ASOF LEFT JOIN (
                    SELECT * FROM trip_ends WHERE term_lateness IS NOT NULL
                    ORDER BY route_id, term_parent, term_ts
                ) i
                  ON o.route_id = i.route_id
                 AND o.origin_parent = i.term_parent
                 AND o.direction != i.direction
                 AND o.origin_ts > i.term_ts
                WHERE i.trip_key IS NOT NULL
                  AND (o.origin_ts - i.term_ts) BETWEEN 90.0 AND 2400.0
            ),
            turn_combined AS (
                SELECT o.trip_key,
                       COALESCE(tt.tid_in_lat, tf.fifo_in_lat) AS raw_inbound_lateness,
                       CASE WHEN o.origin_sched_ts IS NOT NULL AND COALESCE(tt.tid_in_sched, tf.fifo_in_sched) IS NOT NULL
                            THEN GREATEST(0.0, o.origin_sched_ts - COALESCE(tt.tid_in_sched, tf.fifo_in_sched))
                            ELSE NULL END AS raw_layover_slack
                FROM trip_ends o
                LEFT JOIN turn_tid tt ON o.trip_key = tt.trip_key
                LEFT JOIN turn_fifo tf ON o.trip_key = tf.trip_key
            ),
            mj_set AS (
                SELECT DISTINCT stop_id, actual_track FROM _ph_mj
            ),
            merge_feed_events AS (
                SELECT a.stop_id AS m_stop, a.phys_track AS m_track, a.prev_stop AS branch_stop,
                       a.arrival_ts AS ev_ts, a.lateness_sec AS ev_lat
                FROM arr_enriched a
                INNER JOIN mj_set mj ON a.stop_id = mj.stop_id AND a.phys_track = mj.actual_track
                WHERE a.prev_stop IS NOT NULL AND a.lateness_sec IS NOT NULL
                UNION ALL
                SELECT mj.stop_id AS m_stop, mj.actual_track AS m_track, mj.prev_stop AS branch_stop,
                       a.arrival_ts AS ev_ts, a.lateness_sec AS ev_lat
                FROM arr_enriched a
                INNER JOIN _ph_mj mj ON a.stop_id = mj.prev_stop
                WHERE a.lateness_sec IS NOT NULL
            ),
            merge_branch_stream AS (
                SELECT m_stop, m_track, branch_stop, ev_ts,
                       MAX(ev_lat) AS ev_lat
                FROM merge_feed_events
                GROUP BY 1, 2, 3, 4
            ),
            trip_merges AS (
                SELECT a.trip_key, a.seq AS m_seq, a.stop_id AS m_stop, a.phys_track AS m_track,
                       a.prev_stop AS ego_branch
                FROM arr_enriched a
                INNER JOIN mj_set mj ON a.stop_id = mj.stop_id AND a.phys_track = mj.actual_track
            ),
            row_endpoints AS (
                SELECT b._row_id, b.trip_key, b.u, b.d, b.t, b.k,
                       {pos_u_expr} AS pos_u,
                       {gap_ahead_expr} AS gap_ahead_sec,
                       {sched_hw_expr} AS base_sched_hw,
                       au.seq AS u_seq,
                       ad.seq AS d_seq,
                       au.trk_gap_ahead, au.trk_leader_lateness, au.trk_leader_diff_route, au.trk_leader2_lateness,
                       COALESCE({sched_hw_expr}, au.sched_headway_sec) AS eff_sched_hw,
                       au.stop_activity AS u_activity,
                       au.cs_outdoor AS u_cs_out, ad.cs_outdoor AS d_cs_out,
                       au.cs_open_cut AS u_cs_oc, ad.cs_open_cut AS d_cs_oc,
                       au.cs_cbtc AS u_cs_cbtc, ad.cs_cbtc AS d_cs_cbtc,
                       au.cs_river AS u_cs_riv, ad.cs_river AS d_cs_riv,
                       tc.raw_inbound_lateness, tc.raw_layover_slack
                FROM _ph_base b
                LEFT JOIN arr_enriched au ON b.trip_key = au.trip_key AND b.u = au.stop_id
                LEFT JOIN arr_enriched ad ON b.trip_key = ad.trip_key AND b.d = ad.stop_id
                LEFT JOIN turn_combined tc ON b.trip_key = tc.trip_key
            ),
            row_merges AS (
                SELECT re._row_id, re.t, tm.m_stop, tm.m_track, tm.m_seq,
                       mj.prev_stop AS other_branch
                FROM row_endpoints re
                INNER JOIN trip_merges tm
                  ON re.trip_key = tm.trip_key
                 AND re.u_seq IS NOT NULL AND re.d_seq IS NOT NULL
                 AND tm.m_seq > re.u_seq AND tm.m_seq <= re.d_seq
                INNER JOIN _ph_mj mj
                  ON tm.m_stop = mj.stop_id AND tm.m_track = mj.actual_track
                 AND mj.prev_stop != COALESCE(tm.ego_branch, '')
            ),
            row_merge_asof AS (
                SELECT rm._row_id, rm.m_seq,
                       CASE WHEN ms.ev_ts IS NOT NULL AND (rm.t - ms.ev_ts) <= 900.0
                            THEN ms.ev_lat ELSE NULL END AS other_lat,
                       CASE WHEN ms.ev_ts IS NOT NULL AND (rm.t - ms.ev_ts) <= 900.0
                            THEN (rm.t - ms.ev_ts) ELSE NULL END AS other_gap
                FROM row_merges rm
                ASOF LEFT JOIN merge_branch_stream ms
                  ON rm.m_stop = ms.m_stop
                 AND rm.m_track = ms.m_track
                 AND rm.other_branch = ms.branch_stop
                 AND rm.t > ms.ev_ts
            ),
            row_merge_agg AS (
                SELECT _row_id,
                       CAST(COUNT(DISTINCT m_seq) AS DOUBLE) AS n_merges_ahead,
                       MAX(other_lat) AS merge_other_max_lateness,
                       MIN(other_gap) AS merge_other_min_gap,
                       SUM(CASE WHEN other_lat IS NOT NULL AND other_gap IS NOT NULL
                                THEN GREATEST(other_lat, 0.0) / GREATEST(other_gap, 30.0)
                                ELSE 0.0 END) AS merge_pressure_score
                FROM row_merge_asof
                GROUP BY _row_id
            ),
            dw_cs_raw AS (
                SELECT stop_id, stopped_to_ts,
                       SUM(dwell_sec) OVER (PARTITION BY stop_id ORDER BY stopped_to_ts ROWS UNBOUNDED PRECEDING) AS cs_sum,
                       COUNT(dwell_sec) OVER (PARTITION BY stop_id ORDER BY stopped_to_ts ROWS UNBOUNDED PRECEDING) AS cs_cnt
                FROM _ph_dw
            ),
            dw_cs AS (
                SELECT stop_id, stopped_to_ts, MAX(cs_sum) AS cs_sum, MAX(cs_cnt) AS cs_cnt
                FROM dw_cs_raw
                GROUP BY 1, 2
            )
            SELECT re._row_id,
                   re.trk_gap_ahead,
                   re.trk_leader_lateness,
                   re.trk_leader_diff_route,
                   re.trk_leader2_lateness,
                   CASE WHEN re.trk_gap_ahead IS NOT NULL AND re.eff_sched_hw IS NOT NULL
                        THEN re.trk_gap_ahead / GREATEST(re.eff_sched_hw, 60.0) ELSE NULL END AS trk_gap_ratio,
                   COALESCE(rma.n_merges_ahead, 0.0) AS n_merges_ahead,
                   rma.merge_other_max_lateness,
                   rma.merge_other_min_gap,
                   COALESCE(rma.merge_pressure_score, 0.0) AS merge_pressure_score,
                   CASE WHEN re.u_seq IS NOT NULL AND re.d_seq IS NOT NULL AND re.d_seq > re.u_seq
                        THEN (re.d_cs_out - re.u_cs_out) / CAST(re.d_seq - re.u_seq AS DOUBLE)
                        ELSE 0.0 END AS frac_outdoor_ahead,
                   CASE WHEN re.u_seq IS NOT NULL AND re.d_seq IS NOT NULL AND re.d_seq > re.u_seq
                        THEN (re.d_cs_oc - re.u_cs_oc) / CAST(re.d_seq - re.u_seq AS DOUBLE)
                        ELSE 0.0 END AS frac_open_cut_ahead,
                   CASE WHEN re.u_seq IS NOT NULL AND re.d_seq IS NOT NULL AND re.d_seq > re.u_seq
                        THEN GREATEST(0.0, re.d_cs_riv - re.u_cs_riv)
                        ELSE 0.0 END AS n_river_crossings_ahead,
                   CASE WHEN re.u_seq IS NOT NULL AND re.d_seq IS NOT NULL AND re.d_seq > re.u_seq
                        THEN (re.d_cs_cbtc - re.u_cs_cbtc) / CAST(re.d_seq - re.u_seq AS DOUBLE)
                        ELSE 0.0 END AS cbtc_frac_ahead,
                   CASE WHEN COALESCE(re.pos_u, CAST(re.u_seq AS DOUBLE), 99.0) <= 3.0
                        THEN re.raw_inbound_lateness ELSE NULL END AS inbound_lateness,
                   CASE WHEN COALESCE(re.pos_u, CAST(re.u_seq AS DOUBLE), 99.0) <= 3.0
                        THEN re.raw_layover_slack ELSE NULL END AS layover_slack,
                   CASE WHEN COALESCE(re.pos_u, CAST(re.u_seq AS DOUBLE), 99.0) <= 3.0
                             AND re.raw_inbound_lateness IS NOT NULL
                        THEN GREATEST(0.0, re.raw_inbound_lateness - COALESCE(re.raw_layover_slack, 0.0))
                        ELSE 0.0 END AS turnaround_excess,
                   CASE WHEN (COALESCE(du_hi.cs_cnt, 0) - COALESCE(du_lo.cs_cnt, 0)) > 0
                        THEN (COALESCE(du_hi.cs_sum, 0.0) - COALESCE(du_lo.cs_sum, 0.0)) / (COALESCE(du_hi.cs_cnt, 0) - COALESCE(du_lo.cs_cnt, 0))
                        ELSE NULL END AS recent_stop_dwell_sec,
                   CASE WHEN (COALESCE(dd_hi.cs_cnt, 0) - COALESCE(dd_lo.cs_cnt, 0)) > 0
                        THEN (COALESCE(dd_hi.cs_sum, 0.0) - COALESCE(dd_lo.cs_sum, 0.0)) / (COALESCE(dd_hi.cs_cnt, 0) - COALESCE(dd_lo.cs_cnt, 0))
                        ELSE NULL END AS dest_recent_dwell_sec,
                   CASE WHEN COALESCE(re.trk_gap_ahead, re.gap_ahead_sec) IS NOT NULL AND re.eff_sched_hw IS NOT NULL
                        THEN GREATEST(0.0, COALESCE(re.trk_gap_ahead, re.gap_ahead_sec) - re.eff_sched_hw)
                        ELSE 0.0 END AS headway_excess_sec,
                   COALESCE(re.u_activity, 1.0) AS station_activity,
                   CASE WHEN COALESCE(re.trk_gap_ahead, re.gap_ahead_sec) IS NOT NULL AND re.eff_sched_hw IS NOT NULL
                        THEN GREATEST(0.0, COALESCE(re.trk_gap_ahead, re.gap_ahead_sec) - re.eff_sched_hw) * COALESCE(re.u_activity, 1.0)
                        ELSE 0.0 END AS newell_crowding_pressure
            FROM row_endpoints re
            LEFT JOIN row_merge_agg rma ON re._row_id = rma._row_id
            ASOF LEFT JOIN dw_cs du_hi ON re.u = du_hi.stop_id AND re.t >= du_hi.stopped_to_ts
            ASOF LEFT JOIN dw_cs du_lo ON re.u = du_lo.stop_id AND (re.t - 1800.0) >= du_lo.stopped_to_ts
            ASOF LEFT JOIN dw_cs dd_hi ON re.d = dd_hi.stop_id AND re.t >= dd_hi.stopped_to_ts
            ASOF LEFT JOIN dw_cs dd_lo ON re.d = dd_lo.stop_id AND (re.t - 1800.0) >= dd_lo.stopped_to_ts
            ORDER BY re._row_id
        """).df()
    finally:
        if own_con:
            con.close()

    # Graceful NaN when station topology was absent (matches live serving fallback)
    if not has_stations:
        for c in ("frac_outdoor_ahead", "frac_open_cut_ahead", "n_river_crossings_ahead", "cbtc_frac_ahead", "station_activity", "newell_crowding_pressure"):
            phys[c] = np.nan

    out = base.drop(columns=["_row_id"])
    non_weather_phys = [
        c for c in PHYSICS_FEATURES
        if c not in (
            "outdoor_x_snow", "outdoor_x_precip", "outdoor_x_precip_3h",
            "outdoor_x_freeze", "outdoor_x_autumn_wet_leaf", "open_cut_x_autumn_wet_leaf",
        )
    ]
    for c in non_weather_phys:
        out[c] = phys[c].values.astype(np.float32)

    attach_weather_physics_interactions(out, weather_hourly=weather_hourly)
    out.index = orig_index
    return out
