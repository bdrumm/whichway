"""Novel NYC Subway Physics & Topology Feature Builder (DuckDB 30-core).

Appends physically grounded transit features onto WhichWay's DuckDB Parquet feature frames
with strict causality (every quantity is known at time ``t`` when the ego train serves ``u``):

1. **Physical Track-Level Leader & Auto-Discovered Merge Junctions:**
   - Auto-discovers physical merge junctions ``(stop_id, actual_track)`` with >= 2 incoming
     upstream branches from lake arrivals.
   - Computes same-physical-track leader state (``trk_gap_ahead``, ``trk_leader_lateness``,
     ``trk_leader_diff_route``, ``trk_leader2_lateness``, ``trk_gap_ratio``), fixing wrong-track
     express/local phantom leaders and isolating cross-route shared-track following.
   - Computes strictly causal downstream merge-junction pressure along ``u -> d`` from
     competing branches approaching or recently traversing physical merges ahead
     (``n_merges_ahead``, ``merge_other_max_lateness``, ``merge_other_min_gap``,
     ``merge_pressure_score``).

2. **Outdoor/Elevated Structure x Weather + CBTC + River Crossings (``stations.csv.gz``):**
   - Maps all 496 NYC subway stations (283 Subway vs 213 Outdoor: Elevated, Open Cut,
     Viaduct, At Grade, Embankment), CBTC corridors, borough river crossings, and station
     complexity/activity proxies.
   - Computes corridor aggregates along ``u -> d`` (``frac_outdoor_ahead``,
     ``frac_open_cut_ahead``, ``n_river_crossings_ahead``, ``cbtc_frac_ahead``) and explicit
     weather interactions (``outdoor_x_snow``, ``outdoor_x_precip``, ``outdoor_x_precip_3h``,
     ``outdoor_x_freeze``, ``outdoor_x_autumn_wet_leaf``, ``open_cut_x_autumn_wet_leaf``).

3. **Terminal Turnaround Carry-Over:**
   - Matches outbound trips to strictly earlier inbound trips turning at the same terminal
     via exact ``train_id`` match (when present) with FIFO opposite-direction fallback,
     yielding ``inbound_lateness``, ``layover_slack``, and
     ``turnaround_excess = max(0, inbound_lateness - layover_slack)`` for trips near origin
     (``pos_u <= 3``).

4. **Newell Dwell-Headway Crowding Feature:**
   - Joins strictly completed recent station dwells (filtering corrupt 1970/41h records)
     and multiplies headway excess ``max(0, gap_ahead - sched_headway)`` by station
     complexity/activity proxy (``recent_stop_dwell_sec``, ``dest_recent_dwell_sec``,
     ``headway_excess_sec``, ``station_activity``, ``newell_crowding_pressure``).
"""
from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from mta_delay_insights.models.context import FeatureContext, gtfs_daytype_lookup
from mta_delay_insights.models.features import StaticProvider, resolve_static
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS, rt_trip_stem, rt_trip_suffix
from pipeline.features_duckdb import (
    DEFAULT_K_SET,
    MultiPickGTFS,
    _build_day_schedule_table,
    _day_bounds_ny,
    _filter_phantoms_df,
    _read_lake_day_arrivals,
    build_features_duckdb,
)

log = logging.getLogger("research.physics_features")

# All physics features appended by enrich_features_duckdb
PHYSICS_FEATURES: list[str] = [
    # 1. Physical track-level leader
    "trk_gap_ahead",
    "trk_leader_lateness",
    "trk_leader_diff_route",
    "trk_leader2_lateness",
    "trk_gap_ratio",
    # 2. Downstream physical merge-junction pressure (competing branches)
    "n_merges_ahead",
    "merge_other_max_lateness",
    "merge_other_min_gap",
    "merge_pressure_score",
    # 3. Structure, CBTC, river crossings, and weather x outdoor interactions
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
    # 4. Terminal turnaround carry-over (origin-gated)
    "inbound_lateness",
    "layover_slack",
    "turnaround_excess",
    # 5. Newell dwell-headway crowding
    "recent_stop_dwell_sec",
    "dest_recent_dwell_sec",
    "headway_excess_sec",
    "station_activity",
    "newell_crowding_pressure",
]

# Full-corridor CBTC routes and CBTC-equipped trunk segments (2025-2026 MTA deployment)
CBTC_FULL_ROUTES = frozenset({"L", "7", "7X"})
# Queens Blvd CBTC (G08..G21, F01..F07) + Culver CBTC (F20..F39) + 8th Av CBTC (A24..A34)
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
MAX_VALID_DWELL_SEC = 3600.0    # Filters 41h stuck-poll corrupt records


def parent_stop_id(stop_id: str | None) -> str:
    """Strip directional N/S suffix from a GTFS platform stop_id (e.g. ``F23N`` -> ``F23``)."""
    if stop_id is None or (isinstance(stop_id, float) and np.isnan(stop_id)):
        return ""
    s = str(stop_id).strip()
    if len(s) >= 2 and s[-1] in ("N", "S"):
        return s[:-1]
    return s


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

    # Station activity / complexity proxy for Newell dwell-headway crowding:
    # combines number of routes serving the platform, complex hub size, and Manhattan CBD weight
    n_routes = routes_s.map(lambda s: max(1, len(s.split()))).astype(float)
    if "complex_id" in df.columns:
        c_sizes = df["complex_id"].map(df["complex_id"].value_counts()).fillna(1.0).astype(float)
    else:
        c_sizes = pd.Series(1.0, index=df.index)
    cbd = df["cbd"].fillna(False).astype(bool).astype(float) if "cbd" in df.columns else pd.Series(0.0, index=df.index)
    # Normalized proxy centered around ~1.0 for single-line non-CBD stops, up to ~4.5 for major CBD hubs
    out["station_activity"] = (0.5 + 0.35 * n_routes + 0.45 * np.log1p(c_sizes) + 0.85 * cbd).astype(np.float32)
    return out.drop_duplicates("parent_stop_id", keep="first").reset_index(drop=True)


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

    a = arrivals[["trip_key", "route_id", "stop_id", "actual_track", "arrival_ts"] +
                 (["confidence"] if "confidence" in arrivals.columns else [])].copy()
    if "confidence" in a.columns:
        a = a[pd.to_numeric(a["confidence"], errors="coerce").fillna(0.0) >= min_confidence]
    a = a[a["actual_track"].notna()].copy()
    if a.empty:
        return pd.DataFrame(columns=cols)
    a["actual_track"] = a["actual_track"].astype(str).str.strip()
    a = a[a["actual_track"].ne("") & a["actual_track"].ne("None") & a["actual_track"].ne("nan")]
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


def _clean_dwells_df(dwells: pd.DataFrame | None) -> pd.DataFrame:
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


def _attach_arrival_lateness(
    arrivals: pd.DataFrame,
    feature_df: pd.DataFrame,
    static: StaticProvider | None,
    con: duckdb.DuckDBPyConnection,
    match_tolerance_sec: float = 900.0,
) -> pd.DataFrame:
    """Ensure every arrival row has ``lateness_sec``, ``sched_arrival_ts``, and ``sched_headway_sec``.

    Uses columns already present on ``arrivals`` when available, augments from ``feature_df``'s
    matched ``(trip_key, u/d)`` endpoints, and falls back to fast DuckDB GTFS matching for any
    remaining rows when ``static`` is supplied.
    """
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
    has_hw = "sched_headway_sec" in a.columns and a["sched_headway_sec"].notna().any()

    if not (has_lat and has_sched):
        # Extract matched stop-level lateness & schedule directly from feature_df first (O(N), zero GTFS cost!)
        parts = []
        if {"trip_key", "u", "t", "lateness_u"} <= set(feature_df.columns):
            u_df = feature_df[["trip_key", "u", "t", "lateness_u"] +
                              (["sched_headway_sec"] if "sched_headway_sec" in feature_df.columns else [])].drop_duplicates(["trip_key", "u"])
            u_df = u_df.rename(columns={"u": "stop_id", "lateness_u": "_f_lat"})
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
            if "lateness_sec" not in a.columns:
                a["lateness_sec"] = a["_f_lat"]
            else:
                a["lateness_sec"] = a["lateness_sec"].fillna(a["_f_lat"])
            if "sched_arrival_ts" not in a.columns:
                a["sched_arrival_ts"] = a["_f_sched"]
            else:
                a["sched_arrival_ts"] = a["sched_arrival_ts"].fillna(a["_f_sched"])
            if "sched_headway_sec" not in a.columns:
                a["sched_headway_sec"] = a["_f_hw"]
            else:
                a["sched_headway_sec"] = a["sched_headway_sec"].fillna(a["_f_hw"])
            a = a.drop(columns=["_f_lat", "_f_sched", "_f_hw"])

    # If static GTFS is supplied and > 5% of arrivals still lack lateness (e.g. unsampled competing-branch trains),
    # match the remaining arrivals quickly via DuckDB.
    missing = a["lateness_sec"].isna() if "lateness_sec" in a.columns else pd.Series(True, index=a.index)
    if static is not None and missing.mean() > 0.05 and "trip_id" in a.columns:
        from mta_delay_insights.analysis.schedule_match import service_date_of
        sub = a.loc[missing].copy()
        sds = [service_date_of(float(t), s) for t, s in zip(sub["arrival_ts"], sub.get("start_date", [None] * len(sub)))]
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
    """Append all NYC subway physics & topology features onto a DuckDB feature DataFrame.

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
        # 0. Station topology table
        st_tbl = load_station_topology(stations)
        if st_tbl.empty:
            st_tbl = pd.DataFrame({
                "parent_stop_id": pd.Series([], dtype="object"),
                "outdoor": pd.Series([], dtype="float32"),
                "open_cut": pd.Series([], dtype="float32"),
                "cbtc": pd.Series([], dtype="float32"),
                "borough": pd.Series([], dtype="object"),
                "station_activity": pd.Series([], dtype="float32"),
            })

        # 1. Prepare arrivals with lateness + physical track key
        if arrivals_df is not None and not arrivals_df.empty:
            arr = _attach_arrival_lateness(arrivals_df, base, static, con)
        else:
            # Synthesize minimal arrival sequence directly from feature_df when raw arrivals omitted
            u_part = base[["trip_key", "route_id", "direction", "u", "t", "lateness_u"]].drop_duplicates(["trip_key", "u"])
            u_part = u_part.rename(columns={"u": "stop_id", "t": "arrival_ts", "lateness_u": "lateness_sec"})
            u_part["sched_arrival_ts"] = u_part["arrival_ts"] - u_part["lateness_sec"]
            u_part["sched_headway_sec"] = np.nan
            u_part["actual_track"] = None
            u_part["sched_track"] = None
            u_part["train_id"] = None
            arr = u_part.reset_index(drop=True)

        # Clean track identifier: physical actual_track -> sched_track -> direction fallback
        trk_a = arr["actual_track"].astype(object).where(arr["actual_track"].notna(), None)
        trk_s = arr["sched_track"].astype(object).where(arr["sched_track"].notna(), None)
        phys_trk = [
            str(a_v).strip() if (a_v is not None and str(a_v).strip() not in ("", "None", "nan"))
            else (str(s_v).strip() if (s_v is not None and str(s_v).strip() not in ("", "None", "nan")) else "__UNK__")
            for a_v, s_v in zip(trk_a, trk_s)
        ]
        arr["phys_track"] = phys_trk
        arr["parent_stop_id"] = arr["stop_id"].map(parent_stop_id)
        arr["train_id_clean"] = arr["train_id"].astype(object).where(arr["train_id"].notna(), None).map(
            lambda x: str(x).strip() if (x is not None and str(x).strip() not in ("", "None", "nan")) else None
        )

        # 2. Auto-discover merge junctions if not passed
        if merge_junctions is None:
            mj_df = discover_merge_junctions(
                arr, min_branch_count=min_branch_count, min_branch_share=min_branch_share, con=con
            )
        else:
            mj_df = merge_junctions.copy()
        if mj_df.empty:
            mj_df = pd.DataFrame(columns=["stop_id", "actual_track", "prev_stop", "branch_n", "total_n", "branch_share", "n_branches"])

        # 3. Clean dwells table
        dw_df = _clean_dwells_df(dwells_df)

        # Register core frames in DuckDB
        con.register("_ph_base", base[["_row_id", "trip_key", "route_id", "direction", "u", "d", "t", "k",
                                       "pos_u", "gap_ahead_sec", "sched_headway_sec"] if
                                      {"pos_u", "gap_ahead_sec", "sched_headway_sec"} <= set(base.columns) else
                                      [c for c in ["_row_id", "trip_key", "route_id", "direction", "u", "d", "t", "k",
                                                   "pos_u", "gap_ahead_sec", "sched_headway_sec"] if c in base.columns]])
        con.register("_ph_arr", arr[["trip_key", "route_id", "direction", "stop_id", "parent_stop_id",
                                     "arrival_ts", "lateness_sec", "sched_arrival_ts", "sched_headway_sec",
                                     "phys_track", "train_id_clean"]])
        con.register("_ph_st", st_tbl)
        con.register("_ph_mj", mj_df[["stop_id", "actual_track", "prev_stop"]])
        con.register("_ph_dw", dw_df)

        # Check optional columns on _ph_base
        has_pos_u = "pos_u" in base.columns
        has_gap_ahead = "gap_ahead_sec" in base.columns
        has_sched_hw = "sched_headway_sec" in base.columns
        pos_u_expr = "b.pos_u" if has_pos_u else "CAST(NULL AS DOUBLE)"
        gap_ahead_expr = "b.gap_ahead_sec" if has_gap_ahead else "CAST(NULL AS DOUBLE)"
        sched_hw_expr = "b.sched_headway_sec" if has_sched_hw else "CAST(NULL AS DOUBLE)"

        # 4. Execute unified multi-core DuckDB SQL for ALL physics components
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
            -- 4A. Physical track-level leader (same stop_id AND same physical track)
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
                       CASE WHEN prev_borough IS NOT NULL AND prev_borough != 'UNK' AND stop_borough != 'UNK' AND prev_borough != stop_borough
                            THEN 1.0 ELSE 0.0 END AS is_river_crossing,
                       SUM(stop_outdoor) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_outdoor,
                       SUM(stop_open_cut) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_open_cut,
                       SUM(stop_cbtc) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_cbtc,
                       SUM(CASE WHEN prev_borough IS NOT NULL AND prev_borough != 'UNK' AND stop_borough != 'UNK' AND prev_borough != stop_borough
                                THEN 1.0 ELSE 0.0 END) OVER (PARTITION BY trip_key ORDER BY seq ROWS UNBOUNDED PRECEDING) AS cs_river
                FROM arr_trk
            ),
            -- 4B. Terminal turnaround carry-over (strictly causal inbound -> outbound chain)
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
            -- Pass 1: exact train_id relay (different trip_key, same train_id, finished before outbound origin)
            turn_tid AS (
                SELECT o.trip_key,
                       i.term_lateness AS tid_in_lat,
                       i.term_sched_ts AS tid_in_sched,
                       i.term_ts AS tid_in_ts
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
            -- Pass 2: FIFO terminal turnaround (same route_id, opposite direction arriving at same parent terminal)
            turn_fifo AS (
                SELECT o.trip_key,
                       i.term_lateness AS fifo_in_lat,
                       i.term_sched_ts AS fifo_in_sched,
                       i.term_ts AS fifo_in_ts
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
            -- 4C. Downstream physical merge-junction pressure from OTHER branches
            mj_set AS (
                SELECT DISTINCT stop_id, actual_track FROM _ph_mj
            ),
            -- Competing-branch trains entering or approaching each physical merge junction
            -- Event stream 1: arrivals AT merge stop (m, trk) from branch prev_stop
            -- Event stream 2: arrivals at upstream feeder stop b feeding merge (m, trk)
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
            -- Deduplicate per (m_stop, m_track, branch_stop, ev_ts) for clean ASOF lookup
            merge_branch_stream AS (
                SELECT m_stop, m_track, branch_stop, ev_ts,
                       MAX(ev_lat) AS ev_lat
                FROM merge_feed_events
                GROUP BY 1, 2, 3, 4
            ),
            -- Distinct (trip_key, seq_m) where a trip traverses a discovered merge junction
            trip_merges AS (
                SELECT a.trip_key, a.seq AS m_seq, a.stop_id AS m_stop, a.phys_track AS m_track,
                       a.prev_stop AS ego_branch
                FROM arr_enriched a
                INNER JOIN mj_set mj ON a.stop_id = mj.stop_id AND a.phys_track = mj.actual_track
            ),
            -- Map each base row (u -> d) to downstream merges along (u.seq, d.seq] and their OTHER branches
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
            -- 4D. Strictly causal recent completed station dwells in [t - 1800, t)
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
                   -- Terminal turnaround carry-over gated near trip origin (pos_u <= 3, or seq <= 3 if pos_u missing)
                   CASE WHEN COALESCE(re.pos_u, CAST(re.u_seq AS DOUBLE), 99.0) <= 3.0
                        THEN re.raw_inbound_lateness ELSE NULL END AS inbound_lateness,
                   CASE WHEN COALESCE(re.pos_u, CAST(re.u_seq AS DOUBLE), 99.0) <= 3.0
                        THEN re.raw_layover_slack ELSE NULL END AS layover_slack,
                   CASE WHEN COALESCE(re.pos_u, CAST(re.u_seq AS DOUBLE), 99.0) <= 3.0
                             AND re.raw_inbound_lateness IS NOT NULL
                        THEN GREATEST(0.0, re.raw_inbound_lateness - COALESCE(re.raw_layover_slack, 0.0))
                        ELSE 0.0 END AS turnaround_excess,
                   -- Newell recent station dwells [t - 1800, t)
                   CASE WHEN (COALESCE(du_hi.cs_cnt, 0) - COALESCE(du_lo.cs_cnt, 0)) > 0
                        THEN (COALESCE(du_hi.cs_sum, 0.0) - COALESCE(du_lo.cs_sum, 0.0)) / (COALESCE(du_hi.cs_cnt, 0) - COALESCE(du_lo.cs_cnt, 0))
                        ELSE NULL END AS recent_stop_dwell_sec,
                   CASE WHEN (COALESCE(dd_hi.cs_cnt, 0) - COALESCE(dd_lo.cs_cnt, 0)) > 0
                        THEN (COALESCE(dd_hi.cs_sum, 0.0) - COALESCE(dd_lo.cs_sum, 0.0)) / (COALESCE(dd_hi.cs_cnt, 0) - COALESCE(dd_lo.cs_cnt, 0))
                        ELSE NULL END AS dest_recent_dwell_sec,
                   -- Newell headway excess x station activity proxy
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

    # 5. Attach outdoor x weather physical interactions (vectorized numpy)
    frac_out = phys["frac_outdoor_ahead"].fillna(0.0).values.astype(np.float64)
    frac_oc = phys["frac_open_cut_ahead"].fillna(0.0).values.astype(np.float64)

    # Resolve hourly weather series from base frame or optional weather_hourly table
    t_vals = pd.to_numeric(base["t"], errors="coerce").values.astype(np.float64)
    snow_cm = pd.to_numeric(base["snow_cm"], errors="coerce").fillna(0.0).values.astype(np.float64) if "snow_cm" in base.columns else np.zeros(len(base))
    if "precip_hr_mm" in base.columns and base["precip_hr_mm"].notna().any():
        precip_mm = pd.to_numeric(base["precip_hr_mm"], errors="coerce").fillna(0.0).values.astype(np.float64)
    elif "precip_mm" in base.columns:
        precip_mm = pd.to_numeric(base["precip_mm"], errors="coerce").fillna(0.0).values.astype(np.float64)
    else:
        precip_mm = np.zeros(len(base))
    precip_3h = pd.to_numeric(base["precip_3h_mm"], errors="coerce").fillna(0.0).values.astype(np.float64) if "precip_3h_mm" in base.columns else precip_mm
    temp_c = pd.to_numeric(base["temp_c"], errors="coerce").values.astype(np.float64) if "temp_c" in base.columns else np.full(len(base), np.nan)

    # If base lacked hourly weather columns and weather_hourly was supplied, causally ASOF-join weather_hourly
    if weather_hourly is not None and not weather_hourly.empty and ("snow_cm" not in base.columns or base["snow_cm"].isna().all()):
        wh = weather_hourly.copy()
        ts_dt = pd.to_datetime(wh["ts"])
        if ts_dt.dt.tz is None:
            ts_dt = ts_dt.dt.tz_localize(NY_TZ, ambiguous="NaT", nonexistent="shift_forward")
        wh["_ts"] = ts_dt.astype("int64") / 1e9
        wh = wh[wh["_ts"].notna()].sort_values("_ts").reset_index(drop=True)
        wh["_p3h"] = pd.to_numeric(wh.get("precip_mm", 0.0), errors="coerce").fillna(0.0).rolling(3, min_periods=1).sum()
        idx = np.clip(np.searchsorted(wh["_ts"].values, t_vals, side="right") - 1, 0, len(wh) - 1)
        valid_w = (t_vals - wh["_ts"].values[idx]) <= 7200.0
        snow_cm = np.where(valid_w, pd.to_numeric(wh["snow_cm"], errors="coerce").fillna(0.0).values[idx], 0.0)
        precip_mm = np.where(valid_w, pd.to_numeric(wh["precip_mm"], errors="coerce").fillna(0.0).values[idx], 0.0)
        precip_3h = np.where(valid_w, wh["_p3h"].values[idx], 0.0)
        temp_c = np.where(valid_w, pd.to_numeric(wh["temp_c"], errors="coerce").values[idx], np.nan)

    freeze_flag = np.where(np.isfinite(temp_c) & (temp_c <= 0.0), 1.0, 0.0)
    months = pd.to_datetime(t_vals, unit="s", utc=True).tz_convert(NY_TZ).month.values
    autumn_wet_leaf = np.where(((months == 10) | (months == 11)) & (precip_3h > 0.0), 1.0, 0.0)

    phys["outdoor_x_snow"] = frac_out * snow_cm
    phys["outdoor_x_precip"] = frac_out * precip_mm
    phys["outdoor_x_precip_3h"] = frac_out * precip_3h
    phys["outdoor_x_freeze"] = frac_out * freeze_flag
    phys["outdoor_x_autumn_wet_leaf"] = frac_out * autumn_wet_leaf
    phys["open_cut_x_autumn_wet_leaf"] = frac_oc * autumn_wet_leaf

    out = base.drop(columns=["_row_id"])
    for c in PHYSICS_FEATURES:
        out[c] = phys[c].values.astype(np.float32)
    out.index = orig_index
    return out


def build_enriched_day(
    lake_root: str | Path,
    gtfs_cache: str | Path,
    day: date,
    *,
    ctx: FeatureContext | None = None,
    merge_junctions: pd.DataFrame | None = None,
    k_set: tuple[int, ...] = DEFAULT_K_SET,
    sample: float = 1.0,
    prefer_archive: bool = True,
    threads: int | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Fast single-day smoke & research loader: builds DuckDB base features + physics enrichment.

    Returns ``(enriched_feature_df, merge_junctions_df)`` for local service day ``day``.
    """
    lake_root = Path(lake_root)
    static_provider = MultiPickGTFS(gtfs_cache)
    lo, hi = _day_bounds_ny(day)

    cur = _read_lake_day_arrivals(lake_root, day, prefer_archive=prefer_archive)
    if cur is None or cur.empty:
        return pd.DataFrame(), pd.DataFrame()
    prev_df = _read_lake_day_arrivals(lake_root, day - timedelta(days=1), prefer_archive=prefer_archive)
    nxt_df = _read_lake_day_arrivals(lake_root, day + timedelta(days=1), prefer_archive=prefer_archive)
    parts = [cur]
    if len(prev_df):
        parts.insert(0, prev_df[prev_df["arrival_ts"] >= lo - 7200.0])
    if len(nxt_df):
        parts.append(nxt_df[nxt_df["arrival_ts"] < hi + 7200.0])
    arr = pd.concat(parts, ignore_index=True).drop_duplicates(["trip_key", "stop_id"], keep="first")
    arr = _filter_phantoms_df(arr)

    if ctx is None:
        from mta_delay_insights.lake import Lake
        from pipeline import train_model as tm
        lake = Lake(lake_root)
        frames = tm.load_frames(lake_root, None, day - timedelta(days=1), day + timedelta(days=1), lake=lake)
        ctx = tm.feature_context(frames, calendar_daytype=gtfs_daytype_lookup(static_provider))

    con = duckdb.connect(":memory:")
    con.execute(f"SET threads = {max(1, int(threads or os.cpu_count() or 1))}")
    try:
        base = build_features_duckdb(
            arr, static_provider, ctx=ctx, k_set=k_set, filter_phantoms=False, con=con,
        )
        base = base[(base["t"] >= lo) & (base["t"] < hi)].copy()
        if sample < 1.0 and len(base):
            h = pd.util.hash_pandas_object(base["trip_key"], index=False).values % 10_000
            base = base[h < int(sample * 10_000)].copy()

        # Load day's dwells if available in lake
        from mta_delay_insights.lake import Lake
        lake = Lake(lake_root)
        dwells = lake.dwells(day - timedelta(days=1), day)
        mj = merge_junctions if merge_junctions is not None else discover_merge_junctions(arr, con=con)
        enriched = enrich_features_duckdb(
            base, arr, stations=lake_root, dwells_df=dwells, merge_junctions=mj, static=static_provider, con=con
        )
    finally:
        con.close()
    return enriched.reset_index(drop=True), mj
