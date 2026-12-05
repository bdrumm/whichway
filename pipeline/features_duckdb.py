"""Vectorized 30-core DuckDB 2.0 feature engine for the arrival model.

Reads raw arrival partitions from ``data/lake/arrivals`` (supporting per-day multi-pick
``static_for_day`` GTFS resolution + phantom/corrupt arrival filtering), computes all
strictly causal lag/lead/rolling/ASOF features across dense horizons ``k = 1..25`` in
DuckDB SQL across all CPU cores, attaches context features from :class:`FeatureContext`,
and writes clean float32 partitioned Parquet::

    data/lake/features/day=YYYY-MM-DD/rows.parquet

CLI usage::

    python -m pipeline.features_duckdb --lake data/lake --gtfs-cache data/gtfs \\
        --out data/lake/features --start 2026-06-01 --end 2026-12-03 --max-k 25
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from mta_delay_insights.models.context import FeatureContext, gtfs_daytype_lookup
from mta_delay_insights.models.features import (
    CATEGORICAL,
    FEATURES,
    GAP_BEHIND_MAX_LAGS,
    KEY_COLUMNS,
    PROFILE_FEATURES,
    ROUTE_CODE,
    ROUTES,
    StaticProvider,
    compute_reconstructed_track_changed,
    fit_modal_tracks,
    resolve_static,
)
from mta_delay_insights.models.physics import (
    PHYSICS_FEATURES,
    enrich_features_duckdb,
    load_station_topology,
)
from mta_delay_insights.sources.gtfs_static import NY_TZ, StaticGTFS, rt_trip_stem, rt_trip_suffix

from . import gtfs as gtfs_mod
from . import lib

log = logging.getLogger("features_duckdb")

DEFAULT_K_SET = tuple(range(1, 26))
FLOAT32_COLS = [c for c in FEATURES if c not in CATEGORICAL]


# ----------------------------------------------------------------------------- Multi-pick GTFS resolver

class MultiPickGTFS:
    """Picklable per-day GTFS resolver backed by ``data/gtfs`` (plugs straight into ``GTFSCache`` when available)."""

    def __init__(self, cache_dir: str | Path | None = None, fallback_zip: str | Path | None = None):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.fallback_zip = Path(fallback_zip) if fallback_zip else None
        self._inner = None
        self._versions: dict | None = None
        self._loaded: dict[str, StaticGTFS] = {}
        self._by_day: dict[date, str | None] = {}

    def __getstate__(self):
        return {"cache_dir": str(self.cache_dir) if self.cache_dir else None,
                "fallback_zip": str(self.fallback_zip) if self.fallback_zip else None}

    def __setstate__(self, state):
        self.__init__(state["cache_dir"], state["fallback_zip"])

    def _init_index(self) -> None:
        if self._inner is not None or self._versions is not None:
            return
        if self.cache_dir and hasattr(gtfs_mod, "GTFSCache"):
            try:
                self._inner = gtfs_mod.GTFSCache(self.cache_dir, fallback_zip=self.fallback_zip)
                return
            except Exception:
                self._inner = None
        versions: dict = {}
        if self.cache_dir and self.cache_dir.exists():
            idx = gtfs_mod.load_index(self.cache_dir)
            versions = dict(idx.get("versions") or {})
            # Also discover any unindexed .zip files placed directly in cache_dir
            known_files = {v.get("file") for v in versions.values()}
            for zp in sorted(self.cache_dir.glob("*.zip")):
                if zp.name not in known_files:
                    try:
                        s0, s1 = StaticGTFS.calendar_span(zp)
                        versions[zp.stem] = {"file": zp.name, "start": s0.isoformat(), "end": s1.isoformat(),
                                             "fetched_at": zp.stat().st_mtime}
                    except Exception:
                        continue
        self._versions = versions

    def _load_path(self, p: Path) -> StaticGTFS:
        key = str(p.resolve())
        st = self._loaded.get(key)
        if st is None:
            log.info("loading GTFS pick %s", p.name)
            st = StaticGTFS.load(p)
            self._loaded[key] = st
        return st

    def static_for(self, sd: date) -> StaticGTFS | None:
        self._init_index()
        if self._inner is not None:
            return self._inner.static_for(sd)
        if sd in self._by_day:
            p_str = self._by_day[sd]
            return self._load_path(Path(p_str)) if p_str else None
        chosen: Path | None = None
        if self.cache_dir and self._versions:
            name, warn = gtfs_mod.select(self._versions, sd, self.cache_dir)
            if name and not warn:
                cand = self.cache_dir / self._versions[name].get("file", f"{name}.zip")
                if cand.exists():
                    chosen = cand
        if chosen is None and self.fallback_zip and self.fallback_zip.exists():
            chosen = self.fallback_zip
        elif chosen is None and self.cache_dir and self._versions:
            # Fallback to newest pick if nothing covers sd (callers can inspect covers(sd))
            name, _ = gtfs_mod.select(self._versions, sd, None)
            if name:
                cand = self.cache_dir / self._versions[name].get("file", f"{name}.zip")
                if cand.exists():
                    chosen = cand
        self._by_day[sd] = str(chosen) if chosen else None
        return self._load_path(chosen) if chosen else None

    def __call__(self, sd: date) -> StaticGTFS | None:
        return self.static_for(sd)


# ----------------------------------------------------------------------------- Fast DuckDB schedule matching

def _service_midnight_epoch(d: date) -> float:
    """GTFS spec 'noon minus 12h' epoch timestamp — exact across DST fall-back & spring-forward."""
    return datetime(d.year, d.month, d.day, 12, 0, tzinfo=NY_TZ).timestamp() - 43200.0


def _day_bounds_ny(d: date) -> tuple[float, float]:
    """Local NY midnight [d 00:00, (d+1) 00:00) — exact across 23h/25h DST days."""
    lo = datetime(d.year, d.month, d.day, tzinfo=NY_TZ).timestamp()
    hi = datetime.combine(d + timedelta(days=1), datetime.min.time(), NY_TZ).timestamp()
    return lo, hi


def _build_day_schedule_table(static: StaticGTFS, sd: date, cache: dict) -> pd.DataFrame:
    """All scheduled stop arrivals + per-(stop, route) scheduled headway for service date ``sd`` (cached)."""
    key = (id(static), sd)
    if key in cache:
        return cache[key]
    active = static.active_services(sd)
    if not active:
        df = pd.DataFrame(columns=["service_date", "stop_id", "route_id", "trip_id", "suffix", "stem", "sched_arrival_ts", "sched_headway_sec"])
        cache[key] = df
        return df
    trips = static.trips[static.trips["service_id"].isin(active)][["trip_id", "route_id"]]
    if trips.empty:
        df = pd.DataFrame(columns=["service_date", "stop_id", "route_id", "trip_id", "suffix", "stem", "sched_arrival_ts", "sched_headway_sec"])
        cache[key] = df
        return df
    st = static.stop_times[["trip_id", "stop_id", "arrival_sec"]].merge(trips, on="trip_id", how="inner")
    if st.empty:
        df = pd.DataFrame(columns=["service_date", "stop_id", "route_id", "trip_id", "suffix", "stem", "sched_arrival_ts", "sched_headway_sec"])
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
    out = st[["service_date", "stop_id", "route_id", "trip_id", "suffix", "stem", "sched_arrival_ts", "sched_headway_sec"]]
    cache[key] = out
    return out


def _canonical_positions_table(static: StaticGTFS) -> pd.DataFrame:
    """(route_id, direction, stop_id, pos, line_len) table for all routes in ``static``."""
    rows = []
    routes = sorted(static.routes["route_id"].astype(str).unique().tolist())
    for r in routes:
        for dr in ("N", "S"):
            try:
                seq = static.canonical_stop_sequence(r, dr)
            except Exception:
                seq = []
            if seq:
                ll = float(len(seq))
                for i, sid in enumerate(seq):
                    rows.append((r, dr, sid, float(i), ll))
    if not rows:
        return pd.DataFrame(columns=["route_id", "direction", "stop_id", "pos", "line_len"])
    return pd.DataFrame(rows, columns=["route_id", "direction", "stop_id", "pos", "line_len"])


# ----------------------------------------------------------------------------- Core DuckDB SQL Feature Engine

def _filter_phantoms_df(df: pd.DataFrame) -> pd.DataFrame:
    """Drop corrupt/phantom rows (unreached future stops in subwaydata or stalled collector dropoffs)."""
    if df.empty:
        return df
    mask = np.ones(len(df), dtype=bool)
    if "last_seen_ts" in df.columns:
        ls = pd.to_numeric(df["last_seen_ts"], errors="coerce").values
        at = pd.to_numeric(df["arrival_ts"], errors="coerce").values
        bad_ls = np.isfinite(ls) & np.isfinite(at) & (at > ls + 180.0)
        mask &= ~bad_ls
    if "source" in df.columns and "confidence" in df.columns:
        src = df["source"].astype(str).values
        conf = pd.to_numeric(df["confidence"], errors="coerce").fillna(0.0).values
        # In subwaydata archive, conf=0.75 marks rows where marked_past was NULL (unverified)
        mask &= ~((src == "subwaydata") & (conf < 0.9))
    return df.loc[mask].copy()


def _gap_behind_sql(max_lags: int = GAP_BEHIND_MAX_LAGS) -> str:
    """Generate strict causal SQL COALESCE expression for ``gap_behind_sec`` over lags 1..max_lags."""
    clauses = []
    for lag in range(1, max_lags + 1):
        clauses.append(
            f"CASE WHEN LAG(next_arr_at_stop, {lag}) OVER (PARTITION BY trip_key ORDER BY seq) <= arrival_ts "
            f"THEN LAG(next_gap_at_stop, {lag}) OVER (PARTITION BY trip_key ORDER BY seq) END"
        )
    return "COALESCE(" + ", ".join(clauses) + ")"


def build_features_duckdb(
    arrivals: pd.DataFrame,
    static: StaticProvider,
    *,
    ctx: FeatureContext | None = None,
    alerts_df: pd.DataFrame | None = None,
    weather_daily: pd.DataFrame | None = None,
    weather_hourly: pd.DataFrame | None = None,
    events_df: pd.DataFrame | None = None,
    nws_df: pd.DataFrame | None = None,
    climatology: dict | None = None,
    alerts_archive: pd.DataFrame | None = None,
    eta_samples: pd.DataFrame | None = None,
    k_set: tuple[int, ...] | list[int] = DEFAULT_K_SET,
    min_confidence: float = 0.6,
    filter_phantoms: bool = False,
    modal_tracks: dict | None = None,
    threads: int | None = None,
    match_tolerance_sec: float = 900.0,
    con: duckdb.DuckDBPyConnection | None = None,
    _sched_cache: dict | None = None,
    _pos_cache: dict | None = None,
    use_pandas_match: bool = False,
    physics: bool = False,
    stations: str | Path | pd.DataFrame | None = None,
    dwells_df: pd.DataFrame | None = None,
    merge_junctions: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Compute the complete arrival-model feature table in DuckDB 2.0 across all CPU cores.

    Produces identical feature definitions to :func:`mta_delay_insights.models.features.build_training_rows`
    (with dense ``k=1..25`` support and ~20-50x higher throughput on multi-core hardware). When
    ``physics=True``, appends all 27 :data:`PHYSICS_FEATURES` via :func:`enrich_features_duckdb`.
    """
    empty_cols = KEY_COLUMNS + FEATURES + (PHYSICS_FEATURES if physics else [])
    empty = pd.DataFrame(columns=empty_cols)
    if arrivals is None or arrivals.empty:
        return empty
    k_list = sorted(set(int(k) for k in k_set if int(k) >= 1))
    if not k_list:
        return empty
    max_k = max(k_list)

    # 1) Filter & deduplicate arrivals
    a = arrivals[pd.to_numeric(arrivals["confidence"], errors="coerce").fillna(0.0) >= min_confidence].copy()
    if filter_phantoms:
        a = _filter_phantoms_df(a)
    if a.empty:
        return empty
    a = a.drop_duplicates(["trip_key", "stop_id"]).sort_values(["trip_key", "arrival_ts"]).reset_index(drop=True)
    if "source" not in a.columns:
        a["source"] = "unknown"
    if "sched_track" not in a.columns:
        a["sched_track"] = None
    if "actual_track" not in a.columns:
        a["actual_track"] = None
    if "direction" not in a.columns:
        a["direction"] = a["stop_id"].astype(str).str[-1].where(a["stop_id"].astype(str).str[-1].isin(["N", "S"]), "")
    else:
        a["direction"] = a["direction"].fillna("").astype(str)
    a["route_id"] = a["route_id"].astype(str)

    # 2) Schedule matching (multi-pick per service_date!)
    own_con = con is None
    if own_con:
        con = duckdb.connect(":memory:")
        n_thr = int(threads or os.cpu_count() or 1)
        con.execute(f"SET threads = {max(1, n_thr)}")

    try:
        if use_pandas_match:
            from mta_delay_insights.models.features import _match_multi_pick
            m_df = _match_multi_pick(a, static).dropna(subset=["lateness_sec"])
            m_df = m_df[(m_df["lateness_sec"] > -900.0) & (m_df["lateness_sec"] < 5400.0)].copy()
        else:
            from mta_delay_insights.analysis.schedule_match import service_date_of
            starts = a["start_date"] if "start_date" in a.columns else [None] * len(a)
            sds = [service_date_of(float(t), s, tid) for t, s, tid in zip(a["arrival_ts"], starts, a["trip_id"])]
            a["service_date"] = [d.isoformat() for d in sds]
            # Disambiguate legacy archive cross-day trip_key collisions when corrected service_date != stamped start_date
            if "source" in a.columns:
                raw_sd = a["start_date"].astype(str) if "start_date" in a.columns else pd.Series("", index=a.index)
                cor_sd = pd.Series([d.strftime("%Y%m%d") for d in sds], index=a.index)
                fix_key = (a["source"].astype(str) == "subwaydata") & (raw_sd.str.len() == 8) & (raw_sd != cor_sd)
                if fix_key.any():
                    a.loc[fix_key, "trip_key"] = cor_sd.loc[fix_key] + "|" + a.loc[fix_key, "trip_id"].astype(str)
            a["suffix"] = a["trip_id"].map(rt_trip_suffix)
            a["stem"] = a["trip_id"].map(rt_trip_stem)
            sched_cache = _sched_cache if _sched_cache is not None else {}
            sched_frames = []
            for d in sorted(set(sds)):
                st = resolve_static(static, d)
                if st is not None:
                    sf = _build_day_schedule_table(st, d, sched_cache)
                    if len(sf):
                        sched_frames.append(sf)
            if not sched_frames:
                return empty
            sched_all = pd.concat(sched_frames, ignore_index=True)
            con.register("_arr_in", a[["trip_key", "trip_id", "route_id", "direction", "stop_id", "arrival_ts",
                                       "source", "sched_track", "actual_track", "service_date", "suffix", "stem"]])
            con.register("_sched_all", sched_all)
            # Match pass 1: exact suffix, pass 2: stem, pass 3: nearest scheduled arrival of same route within tol
            m_df = con.execute(f"""
                WITH s_suf AS (
                    SELECT service_date, stop_id, suffix, sched_arrival_ts, sched_headway_sec
                    FROM _sched_all
                    QUALIFY ROW_NUMBER() OVER (PARTITION BY service_date, stop_id, suffix ORDER BY sched_arrival_ts) = 1
                ),
                s_stm AS (
                    SELECT service_date, stop_id, stem, sched_arrival_ts, sched_headway_sec
                    FROM _sched_all
                    QUALIFY ROW_NUMBER() OVER (PARTITION BY service_date, stop_id, stem ORDER BY sched_arrival_ts) = 1
                ),
                s_near AS (
                    SELECT service_date, stop_id, route_id, sched_arrival_ts, sched_headway_sec
                    FROM _sched_all
                    ORDER BY service_date, stop_id, route_id, sched_arrival_ts
                ),
                p12 AS (
                    SELECT a.*,
                           COALESCE(s1.sched_arrival_ts, s2.sched_arrival_ts) AS sched_12,
                           COALESCE(s1.sched_headway_sec, s2.sched_headway_sec) AS hw_12
                    FROM _arr_in a
                    LEFT JOIN s_suf s1 ON a.service_date = s1.service_date AND a.stop_id = s1.stop_id AND a.suffix = s1.suffix
                    LEFT JOIN s_stm s2 ON s1.sched_arrival_ts IS NULL AND a.service_date = s2.service_date AND a.stop_id = s2.stop_id AND a.stem = s2.stem
                ),
                unm AS (
                    SELECT * FROM p12 WHERE sched_12 IS NULL
                ),
                unm_bwd AS (
                    SELECT u.trip_key, u.stop_id,
                           sb.sched_arrival_ts AS b_ts, sb.sched_headway_sec AS b_hw
                    FROM unm u
                    ASOF LEFT JOIN s_near sb
                      ON u.service_date = sb.service_date AND u.stop_id = sb.stop_id AND u.route_id = sb.route_id
                     AND u.arrival_ts >= sb.sched_arrival_ts
                ),
                unm_fwd AS (
                    SELECT u.trip_key, u.stop_id,
                           sf.sched_arrival_ts AS f_ts, sf.sched_headway_sec AS f_hw
                    FROM unm u
                    ASOF LEFT JOIN s_near sf
                      ON u.service_date = sf.service_date AND u.stop_id = sf.stop_id AND u.route_id = sf.route_id
                     AND u.arrival_ts <= sf.sched_arrival_ts
                ),
                unm_best AS (
                    SELECT u.trip_key, u.stop_id,
                           CASE
                             WHEN b.b_ts IS NOT NULL AND f.f_ts IS NOT NULL THEN
                               CASE WHEN ABS(u.arrival_ts - b.b_ts) <= ABS(f.f_ts - u.arrival_ts) THEN
                                 CASE WHEN ABS(u.arrival_ts - b.b_ts) <= {float(match_tolerance_sec)} THEN b.b_ts END
                               ELSE
                                 CASE WHEN ABS(f.f_ts - u.arrival_ts) <= {float(match_tolerance_sec)} THEN f.f_ts END
                               END
                             WHEN b.b_ts IS NOT NULL AND ABS(u.arrival_ts - b.b_ts) <= {float(match_tolerance_sec)} THEN b.b_ts
                             WHEN f.f_ts IS NOT NULL AND ABS(f.f_ts - u.arrival_ts) <= {float(match_tolerance_sec)} THEN f.f_ts
                             ELSE NULL
                           END AS near_ts,
                           CASE
                             WHEN b.b_ts IS NOT NULL AND f.f_ts IS NOT NULL THEN
                               CASE WHEN ABS(u.arrival_ts - b.b_ts) <= ABS(f.f_ts - u.arrival_ts) THEN b.b_hw ELSE f.f_hw END
                             WHEN b.b_ts IS NOT NULL THEN b.b_hw
                             ELSE f.f_hw
                           END AS near_hw
                    FROM unm u
                    LEFT JOIN unm_bwd b ON u.trip_key = b.trip_key AND u.stop_id = b.stop_id
                    LEFT JOIN unm_fwd f ON u.trip_key = f.trip_key AND u.stop_id = f.stop_id
                ),
                matched AS (
                    SELECT p.trip_key, p.trip_id, p.route_id, p.direction, p.stop_id, p.arrival_ts,
                           p.source, p.sched_track, p.actual_track,
                           COALESCE(p.sched_12, ub.near_ts) AS sched_arrival_ts,
                           COALESCE(p.hw_12, ub.near_hw) AS sched_headway_sec
                    FROM p12 p
                    LEFT JOIN unm_best ub ON p.sched_12 IS NULL AND p.trip_key = ub.trip_key AND p.stop_id = ub.stop_id
                )
                SELECT *, (arrival_ts - sched_arrival_ts) AS lateness_sec
                FROM matched
                WHERE sched_arrival_ts IS NOT NULL
                  AND (arrival_ts - sched_arrival_ts) > -900.0
                  AND (arrival_ts - sched_arrival_ts) < 5400.0
            """).df()

        if m_df.empty:
            return empty

        # 3) Attach canonical stop positions + track_changed + reconstructed_track_changed
        mid_ts = float(m_df["arrival_ts"].iloc[len(m_df) // 2])
        rep_day = datetime.fromtimestamp(mid_ts, NY_TZ).date()
        rep_static = static if isinstance(static, StaticGTFS) else resolve_static(static, rep_day)
        pos_cache = _pos_cache if _pos_cache is not None else {}
        if rep_static is not None:
            pid = id(rep_static)
            if pid not in pos_cache:
                pos_cache[pid] = _canonical_positions_table(rep_static)
            pos_tbl = pos_cache[pid]
        else:
            pos_tbl = pd.DataFrame(columns=["route_id", "direction", "stop_id", "pos", "line_len"])

        m_df["route_id"] = m_df["route_id"].astype(str)
        m_df["direction"] = m_df["direction"].fillna("").astype(str)
        has_tracks = ("sched_track" in m_df.columns) and ("actual_track" in m_df.columns)
        m_df["track_changed"] = (
            (m_df["actual_track"].notna()) & (m_df["sched_track"].notna()) &
            (m_df["actual_track"].astype(str) != m_df["sched_track"].astype(str))
        ).astype(float) if has_tracks else 0.0
        if modal_tracks is None and "actual_track" in m_df.columns and m_df["actual_track"].notna().any():
            modal_tracks = fit_modal_tracks(m_df)
        m_df["reconstructed_track_changed"] = compute_reconstructed_track_changed(m_df, modal_tracks)

        con.register("_m_in", m_df[["trip_key", "route_id", "direction", "stop_id", "arrival_ts", "lateness_sec",
                                    "sched_arrival_ts", "sched_headway_sec", "source", "track_changed", "reconstructed_track_changed"]])
        con.register("_pos_tbl", pos_tbl)
        con.register("_k_vals", pd.DataFrame({"k": np.array(k_list, dtype=np.int32)}))
        con.register("_j_vals", pd.DataFrame({"j": np.arange(1, max_k + 1, dtype=np.int32)}))

        has_eta = eta_samples is not None and not eta_samples.empty
        if has_eta:
            es = eta_samples.rename(columns={"stop_id": "d", "at_stop": "u"})[["trip_key", "u", "d", "at_ts", "eta_ts"]].dropna()
            es = es[es["trip_key"].isin(m_df["trip_key"].unique())]
            has_eta = len(es) > 0
            if has_eta:
                con.register("_eta_in", es)

        eta_cte = (
            """,
            eta_ref AS (
                SELECT trip_key, u, d, at_ts, eta_ts
                FROM _eta_in
                QUALIFY ROW_NUMBER() OVER (PARTITION BY trip_key, u, d, at_ts ORDER BY eta_ts DESC) = 1
            )""" if has_eta else ""
        )
        eta_join = (
            """
            ASOF LEFT JOIN eta_ref es
              ON r.trip_key = es.trip_key AND r.u = es.u AND r.d = es.d AND r.t >= es.at_ts
            """ if has_eta else ""
        )
        eta_expr = (
            "CASE WHEN es.at_ts IS NOT NULL AND (r.t - es.at_ts) <= 1200.0 THEN es.eta_ts - (r.sched_d + r.lateness_u) ELSE NULL END"
            if has_eta else "CAST(NULL AS DOUBLE)"
        )

        gap_behind_expr = _gap_behind_sql(GAP_BEHIND_MAX_LAGS)

        # 4) Execute the entire window + dense-k + ASOF feature pipeline in DuckDB 2.0 SQL!
        sql = f"""
        WITH m_seq AS (
            SELECT m.*,
                   p.pos,
                   p.line_len,
                   CAST(ROW_NUMBER() OVER (PARTITION BY m.trip_key ORDER BY m.arrival_ts, m.stop_id) - 1 AS INTEGER) AS seq
            FROM _m_in m
            LEFT JOIN _pos_tbl p
              ON m.route_id = p.route_id
             AND CASE WHEN m.direction = '' THEN 'N' ELSE m.direction END = p.direction
             AND m.stop_id = p.stop_id
        ),
        m_mom AS (
            SELECT *,
                   lateness_sec - LAG(lateness_sec, 1) OVER (PARTITION BY trip_key ORDER BY seq) AS mom1,
                   lateness_sec - LAG(lateness_sec, 3) OVER (PARTITION BY trip_key ORDER BY seq) AS mom3
            FROM m_seq
        ),
        m_stop AS (
            SELECT *,
                   arrival_ts - LAG(arrival_ts, 1) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_gap1,
                   LAG(lateness_sec, 1) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_lead1_lat,
                   LAG(route_id, 1) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_lead1_route,
                   LAG(mom1, 1) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_lead1_mom1,
                   arrival_ts - LAG(arrival_ts, 2) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_gap2,
                   LAG(lateness_sec, 2) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_lead2_lat,
                   LEAD(arrival_ts, 1) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_next_ts,
                   LEAD(trip_key, 1) OVER (PARTITION BY stop_id ORDER BY arrival_ts, trip_key) AS raw_next_trip
            FROM m_mom
        ),
        m_next AS (
            SELECT *,
                   CASE WHEN raw_next_ts IS NOT NULL AND raw_next_ts > arrival_ts AND raw_next_trip != trip_key
                             AND (raw_next_ts - arrival_ts) <= 3600.0
                        THEN raw_next_ts ELSE NULL END AS next_arr_at_stop,
                   CASE WHEN raw_next_ts IS NOT NULL AND raw_next_ts > arrival_ts AND raw_next_trip != trip_key
                             AND (raw_next_ts - arrival_ts) <= 3600.0
                        THEN raw_next_ts - arrival_ts ELSE NULL END AS next_gap_at_stop
            FROM m_stop
        ),
        m_full AS (
            SELECT trip_key, route_id, direction, stop_id, arrival_ts, lateness_sec, sched_arrival_ts, sched_headway_sec,
                   source, track_changed, reconstructed_track_changed, pos, line_len, seq, mom1, mom3,
                   CASE WHEN raw_gap1 <= 3600.0 THEN raw_gap1 ELSE NULL END AS gap_ahead_sec,
                   CASE WHEN raw_gap1 <= 3600.0 THEN raw_lead1_lat ELSE NULL END AS leader_lateness,
                   CASE WHEN raw_gap1 <= 3600.0 AND raw_lead1_route IS NOT NULL
                        THEN CAST(raw_lead1_route = route_id AS DOUBLE) ELSE NULL END AS leader_same_route,
                   CASE WHEN raw_gap1 <= 3600.0 THEN raw_lead1_mom1 ELSE NULL END AS leader_mom1,
                   CASE WHEN raw_gap2 <= 7200.0 THEN raw_gap2 ELSE NULL END AS gap_ahead_2,
                   CASE WHEN raw_gap2 <= 7200.0 THEN raw_lead2_lat ELSE NULL END AS leader2_lateness,
                   {gap_behind_expr} AS gap_behind_sec,
                   AVG(lateness_sec) OVER (PARTITION BY route_id, direction ORDER BY arrival_ts RANGE BETWEEN 1800.0 PRECEDING AND 1e-6 PRECEDING) AS route_recent_lateness,
                   CAST(COUNT(lateness_sec) OVER (PARTITION BY route_id, direction ORDER BY arrival_ts RANGE BETWEEN 1800.0 PRECEDING AND 1e-6 PRECEDING) AS DOUBLE) AS route_arrivals_30,
                   AVG(lateness_sec) OVER (ORDER BY arrival_ts RANGE BETWEEN 900.0 PRECEDING AND 1e-6 PRECEDING) AS net_recent_lateness
            FROM m_next
        ),
        -- Cumulative sum index per stop_id for exact [t - 900, t) dest_recent_lateness
        dest_cs_raw AS (
            SELECT stop_id, arrival_ts,
                   SUM(lateness_sec) OVER (PARTITION BY stop_id ORDER BY arrival_ts ROWS UNBOUNDED PRECEDING) AS cs_sum,
                   COUNT(lateness_sec) OVER (PARTITION BY stop_id ORDER BY arrival_ts ROWS UNBOUNDED PRECEDING) AS cs_cnt
            FROM m_full
        ),
        dest_cs AS (
            SELECT stop_id, arrival_ts, MAX(cs_sum) AS cs_sum, MAX(cs_cnt) AS cs_cnt
            FROM dest_cs_raw
            GROUP BY stop_id, arrival_ts
        ),
        -- Elementary k=1 hops rolling-3 excess for downstream_recent_excess
        hops1_raw AS (
            SELECT u.route_id, u.direction, u.stop_id AS s_from, v.stop_id AS s_to, v.arrival_ts AS t_to,
                   LEAST(GREATEST(v.lateness_sec - u.lateness_sec, -900.0), 3600.0) AS delta_1,
                   ROW_NUMBER() OVER (ORDER BY v.arrival_ts, u.trip_key, u.seq) AS rn
            FROM m_full u
            INNER JOIN m_full v ON u.trip_key = v.trip_key AND v.seq = u.seq + 1
            WHERE (v.sched_arrival_ts - u.sched_arrival_ts) > 0.0
              AND (v.sched_arrival_ts - u.sched_arrival_ts) < 10800.0
        ),
        hop1_roll AS (
            SELECT route_id, direction, s_from, s_to, t_to AS t_ref, rn,
                   AVG(delta_1) OVER (PARTITION BY route_id, direction, s_from, s_to ORDER BY t_to, rn ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS e1_recent
            FROM hops1_raw
        ),
        hop1_ref AS (
            SELECT route_id, direction, s_from, s_to, t_ref, e1_recent
            FROM hop1_roll
            QUALIFY ROW_NUMBER() OVER (PARTITION BY route_id, direction, s_from, s_to, t_ref ORDER BY rn DESC) = 1
        ),
        -- Intermediate hop queries j = 1..max_k for every (trip_key, u.seq)
        trip_edges AS (
            SELECT u.trip_key, u.seq AS edge_seq, u.stop_id AS s_from, v.stop_id AS s_to
            FROM m_full u
            INNER JOIN m_full v ON u.trip_key = v.trip_key AND v.seq = u.seq + 1
        ),
        hop_queries AS (
            SELECT u.trip_key, u.route_id, u.direction, u.seq, jv.j, u.arrival_ts AS t,
                   te.s_from, te.s_to
            FROM m_full u
            CROSS JOIN _j_vals jv
            INNER JOIN trip_edges te ON u.trip_key = te.trip_key AND te.edge_seq = u.seq + jv.j - 1
        ),
        hop_joined AS (
            SELECT q.trip_key, q.seq, q.j,
                   CASE WHEN hr.t_ref IS NOT NULL AND (q.t - hr.t_ref) <= 3600.0 THEN hr.e1_recent ELSE NULL END AS e1
            FROM hop_queries q
            ASOF LEFT JOIN hop1_ref hr
              ON q.route_id = hr.route_id AND q.direction = hr.direction
             AND q.s_from = hr.s_from AND q.s_to = hr.s_to
             AND q.t > hr.t_ref
        ),
        downstream_tbl AS (
            SELECT trip_key, seq, j AS k,
                   CASE WHEN COUNT(e1) OVER (PARTITION BY trip_key, seq ORDER BY j ROWS UNBOUNDED PRECEDING) > 0
                        THEN SUM(COALESCE(e1, 0.0)) OVER (PARTITION BY trip_key, seq ORDER BY j ROWS UNBOUNDED PRECEDING)
                        ELSE NULL END AS downstream_recent_excess
            FROM hop_joined
        ),
        -- Main dense-k pair expansion
        pairs AS (
            SELECT u.trip_key, u.route_id, u.direction, u.stop_id AS u, d.stop_id AS d,
                   u.arrival_ts AS t, d.arrival_ts AS t_d, d.sched_arrival_ts AS sched_d,
                   u.source, u.seq, kv.k,
                   (d.sched_arrival_ts - u.sched_arrival_ts) AS sched_run_sec,
                   LEAST(GREATEST(d.lateness_sec - u.lateness_sec, -900.0), 3600.0) AS delta_sec,
                   u.lateness_sec AS lateness_u, u.mom1, u.mom3,
                   u.gap_ahead_sec, u.gap_behind_sec,
                   CASE WHEN u.gap_ahead_sec IS NOT NULL AND u.sched_headway_sec IS NOT NULL
                        THEN u.gap_ahead_sec / GREATEST(u.sched_headway_sec, 60.0) ELSE NULL END AS headway_ratio,
                   u.leader_lateness, u.leader_same_route, u.leader_mom1,
                   u.leader2_lateness, u.gap_ahead_2,
                   u.sched_headway_sec, u.track_changed, u.reconstructed_track_changed,
                   u.route_recent_lateness, u.route_arrivals_30, u.net_recent_lateness,
                   u.pos AS pos_u,
                   (u.line_len - 1.0 - u.pos) AS stops_to_end,
                   CASE WHEN d.pos IS NOT NULL AND u.line_len IS NOT NULL
                        THEN CAST(d.pos >= u.line_len - 1.0 AS DOUBLE) ELSE NULL END AS d_is_last
            FROM m_full u
            CROSS JOIN _k_vals kv
            INNER JOIN m_full d ON u.trip_key = d.trip_key AND d.seq = u.seq + kv.k
            WHERE (d.sched_arrival_ts - u.sched_arrival_ts) > 0.0
              AND (d.sched_arrival_ts - u.sched_arrival_ts) < 10800.0
        ),
        -- Route- & direction-keyed (route_id, direction, u, d) rolling-3 recent excess
        seg_roll AS (
            SELECT route_id, direction, u, d, t_d AS t_ref, delta_sec AS seg_last_excess,
                   ROW_NUMBER() OVER (ORDER BY t_d, trip_key, seq) AS rn,
                   AVG(delta_sec) OVER (PARTITION BY route_id, direction, u, d ORDER BY t_d, trip_key, seq ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS seg_recent_excess
            FROM pairs
        ),
        seg_ref AS (
            SELECT route_id, direction, u, d, t_ref, seg_recent_excess, seg_last_excess
            FROM seg_roll
            QUALIFY ROW_NUMBER() OVER (PARTITION BY route_id, direction, u, d, t_ref ORDER BY rn DESC) = 1
        )
        {eta_cte}
        SELECT r.trip_key, r.route_id, r.direction, r.u, r.d, r.t, r.t_d, r.sched_d, r.source, r.delta_sec,
               r.k, r.sched_run_sec,
               r.sched_run_sec / GREATEST(CAST(r.k AS DOUBLE), 1.0) AS sched_sec_per_stop,
               LN(1.0 + GREATEST(r.sched_run_sec, 0.0)) AS log_sched_run,
               r.lateness_u, r.mom1, r.mom3,
               r.gap_ahead_sec, r.gap_behind_sec, r.headway_ratio,
               r.leader_lateness, r.leader_same_route, r.leader_mom1,
               r.leader2_lateness, r.gap_ahead_2,
               r.sched_headway_sec,
               CASE WHEN sr.t_ref IS NOT NULL AND (r.t - sr.t_ref) <= 3600.0 THEN sr.seg_recent_excess ELSE NULL END AS seg_recent_excess,
               CASE WHEN sr.t_ref IS NOT NULL AND (r.t - sr.t_ref) <= 3600.0 THEN sr.seg_last_excess ELSE NULL END AS seg_last_excess,
               CASE WHEN sr.t_ref IS NOT NULL THEN LEAST(r.t - sr.t_ref, 7200.0) ELSE NULL END AS seg_staleness,
               ds.downstream_recent_excess,
               CASE WHEN (COALESCE(dhi.cs_cnt, 0) - COALESCE(dlo.cs_cnt, 0)) > 0
                    THEN (COALESCE(dhi.cs_sum, 0.0) - COALESCE(dlo.cs_sum, 0.0)) / (COALESCE(dhi.cs_cnt, 0) - COALESCE(dlo.cs_cnt, 0))
                    ELSE NULL END AS dest_recent_lateness,
               {eta_expr} AS feed_excess,
               r.track_changed, r.reconstructed_track_changed,
               r.pos_u, r.stops_to_end, r.d_is_last,
               r.route_recent_lateness, r.net_recent_lateness, r.route_arrivals_30
        FROM pairs r
        LEFT JOIN downstream_tbl ds ON r.trip_key = ds.trip_key AND r.seq = ds.seq AND r.k = ds.k
        ASOF LEFT JOIN seg_ref sr
          ON r.route_id = sr.route_id AND r.direction = sr.direction AND r.u = sr.u AND r.d = sr.d AND r.t > sr.t_ref
        ASOF LEFT JOIN dest_cs dhi
          ON r.d = dhi.stop_id AND r.t > dhi.arrival_ts
        ASOF LEFT JOIN dest_cs dlo
          ON r.d = dlo.stop_id AND (r.t - 900.0) > dlo.arrival_ts
        {eta_join}
        """
        rows = con.execute(sql).df()
    finally:
        if own_con:
            con.close()

    if rows.empty:
        return empty

    # 5) Attach vectorised context features + route/direction codes
    if ctx is None:
        ctx = FeatureContext.build(alerts_df, weather_daily, events_df, nws_df, climatology, weather_hourly, alerts_archive)
    cf = ctx.frame(rows["t"].values.astype(float), rows["route_id"].astype(str).values)
    for c in cf.columns:
        rows[c] = cf[c].values
    for c in PROFILE_FEATURES:
        rows[c] = np.nan
    rows["route_code"] = rows["route_id"].map(lambda r: ROUTE_CODE.get(str(r), len(ROUTES)))
    rows["direction_code"] = rows["direction"].map({"N": 0, "S": 1}).fillna(2).astype(int)
    out = rows[KEY_COLUMNS + FEATURES].reset_index(drop=True)
    if physics:
        out = enrich_features_duckdb(
            out, a, stations=stations, dwells_df=dwells_df,
            weather_hourly=weather_hourly, merge_junctions=merge_junctions,
            static=static, threads=threads, con=None if own_con else con,
        )
    return out


# ----------------------------------------------------------------------------- Lake Partitioned Builder

def _read_lake_day_arrivals(lake_root: Path, d: date, prefer_archive: bool = True) -> pd.DataFrame:
    """Read a day's arrivals directly from Parquet (never using hive_partitioning=true to avoid source shadowing)."""
    from mta_delay_insights.lake import ARCHIVE, ACTION, MAC, ARCHIVE_FULL_DAY
    from mta_delay_insights.storage.db import ARRIVAL_COLUMNS
    day_dir = lake_root / "arrivals" / f"day={d.isoformat()}"
    if not day_dir.exists():
        return pd.DataFrame(columns=ARRIVAL_COLUMNS)
    if prefer_archive:
        ap = day_dir / f"source={ARCHIVE}" / "rows.parquet"
        if ap.exists():
            df = pd.read_parquet(ap)
            if len(df) > ARCHIVE_FULL_DAY:
                return df
    frames = []
    for s in (MAC, ACTION):
        p = day_dir / f"source={s}" / "rows.parquet"
        if p.exists():
            f = pd.read_parquet(p)
            if len(f):
                frames.append(f)
    if not frames:
        return pd.DataFrame(columns=ARRIVAL_COLUMNS)
    return pd.concat(frames, ignore_index=True).drop_duplicates(["trip_key", "stop_id"], keep="first")


def build_lake_features_duckdb(
    lake_root: str | Path,
    out_dir: str | Path,
    static_for_day: StaticProvider,
    days: list[date],
    *,
    ctx: FeatureContext | None = None,
    eta_samples: pd.DataFrame | None = None,
    k_set: tuple[int, ...] = DEFAULT_K_SET,
    sample: float = 1.0,
    min_arrivals: int = 5000,
    min_confidence: float = 0.6,
    filter_phantoms: bool = True,
    prefer_archive: bool = True,
    threads: int | None = None,
    overwrite: bool = False,
    modal_tracks: dict | None = None,
    physics: bool = False,
    stations: str | Path | pd.DataFrame | None = None,
    merge_junctions: pd.DataFrame | None = None,
) -> list[dict]:
    """Build float32 partitioned feature Parquet files ``out_dir/day=YYYY-MM-DD/rows.parquet`` via DuckDB 2.0."""
    lake_root = Path(lake_root)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    n_thr = int(threads or os.cpu_count() or 1)
    con = duckdb.connect(":memory:")
    con.execute(f"SET threads = {max(1, n_thr)}")
    st_tbl = load_station_topology(stations if stations is not None else lake_root) if physics else None
    lake_obj = None
    if physics:
        from mta_delay_insights.lake import Lake
        lake_obj = Lake(lake_root)

    # Pre-index eta_samples by local day for fast per-day slicing
    eta_by_day: dict[date, pd.DataFrame] = {}
    if eta_samples is not None and not eta_samples.empty:
        es_days = pd.to_datetime(eta_samples["at_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.date
        for ed, g in eta_samples.groupby(es_days, sort=False):
            eta_by_day[ed] = g

    arr_cache: dict[date, pd.DataFrame] = {}
    sched_cache: dict = {}
    pos_cache: dict = {}
    manifest: list[dict] = []

    def _get(x: date) -> pd.DataFrame:
        if x not in arr_cache:
            arr_cache[x] = _read_lake_day_arrivals(lake_root, x, prefer_archive=prefer_archive)
        return arr_cache[x]

    try:
        for d in days:
            t0 = time.time()
            part_path = out_dir / f"day={d.isoformat()}" / "rows.parquet"
            if part_path.exists() and not overwrite:
                manifest.append({"day": d.isoformat(), "cached": True, "path": str(part_path)})
                continue
            cur = _get(d)
            if cur is None or len(cur) < min_arrivals:
                manifest.append({"day": d.isoformat(), "arrivals": 0 if cur is None else int(len(cur)), "rows": 0, "skipped": True})
                continue
            lo, hi = _day_bounds_ny(d)
            prev_df = _get(d - timedelta(days=1))
            nxt_df = _get(d + timedelta(days=1))
            parts = [cur]
            if len(prev_df):
                parts.insert(0, prev_df[prev_df["arrival_ts"] >= lo - 7200.0])
            if len(nxt_df):
                parts.append(nxt_df[nxt_df["arrival_ts"] < hi + 7200.0])
            arr = pd.concat(parts, ignore_index=True).drop_duplicates(["trip_key", "stop_id"], keep="first")

            # Slice eta_samples for [d-1, d+1]
            es_parts = [eta_by_day[x] for x in (d - timedelta(days=1), d, d + timedelta(days=1)) if x in eta_by_day]
            es_day = pd.concat(es_parts, ignore_index=True) if es_parts else None

            rows = build_features_duckdb(
                arr, static_for_day, ctx=ctx, eta_samples=es_day, k_set=k_set,
                min_confidence=min_confidence, filter_phantoms=filter_phantoms,
                modal_tracks=modal_tracks, con=con, _sched_cache=sched_cache, _pos_cache=pos_cache,
            )
            rows = rows[(rows["t"] >= lo) & (rows["t"] < hi)].copy()
            if physics and len(rows):
                dwells_day = lake_obj.dwells(d - timedelta(days=1), d) if lake_obj is not None else None
                arr_clean = _filter_phantoms_df(arr) if filter_phantoms else arr
                rows = enrich_features_duckdb(
                    rows, arr_clean, stations=st_tbl, dwells_df=dwells_day,
                    merge_junctions=merge_junctions, static=static_for_day, con=con,
                )
            elif physics:
                for c in PHYSICS_FEATURES:
                    rows[c] = np.array([], dtype=np.float32)
            n_full = int(len(rows))
            if sample < 1.0 and len(rows):
                h = pd.util.hash_pandas_object(rows["trip_key"], index=False).values % 10_000
                rows = rows[h < int(sample * 10_000)].copy()
            f32_cols = FLOAT32_COLS + (PHYSICS_FEATURES if physics else [])
            for c in f32_cols:
                if c in rows.columns:
                    rows[c] = rows[c].astype(np.float32)
            rows["day"] = d.isoformat()
            part_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = part_path.with_suffix(".tmp.parquet")
            rows.reset_index(drop=True).to_parquet(tmp, index=False, compression="zstd")
            tmp.replace(part_path)
            sec = round(time.time() - t0, 2)
            entry = {"day": d.isoformat(), "arrivals": int(len(cur)), "rows_full": n_full, "rows": int(len(rows)),
                     "seconds": sec, "path": str(part_path)}
            manifest.append(entry)
            log.info("duckdb features %s: %d arrivals -> %d rows (kept %d) in %.2fs", d, len(cur), n_full, len(rows), sec)
            # Evict stale days from caches
            for old_d in [x for x in arr_cache if x < d - timedelta(days=1)]:
                arr_cache.pop(old_d, None)
            for k_sc in [x for x in list(sched_cache.keys()) if x[1] < d - timedelta(days=2)]:
                sched_cache.pop(k_sc, None)
    finally:
        con.close()
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return manifest


def load_feature_partitions(features_dir: str | Path, start: date | None = None, end: date | None = None,
                            columns: list[str] | None = None) -> pd.DataFrame:
    """Read partitioned DuckDB feature Parquet files ``day=YYYY-MM-DD/rows.parquet`` across ``[start, end]``."""
    root = Path(features_dir)
    files: list[Path] = []
    for p in sorted(root.glob("day=*/rows.parquet")):
        try:
            d = date.fromisoformat(p.parent.name[4:])
        except ValueError:
            continue
        if (start and d < start) or (end and d > end):
            continue
        files.append(p)
    if not files:
        return pd.DataFrame(columns=KEY_COLUMNS + FEATURES)
    frames = [pd.read_parquet(f, columns=columns) for f in files]
    return pd.concat(frames, ignore_index=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build float32 partitioned arrival-model features using DuckDB 2.0.")
    ap.add_argument("--lake", default="data/lake")
    ap.add_argument("--out", default="data/lake/features")
    ap.add_argument("--gtfs", default="data/gtfs_subway.zip")
    ap.add_argument("--gtfs-cache", default="data/gtfs")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--max-k", type=int, default=25)
    ap.add_argument("--sample", type=float, default=1.0)
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--collector", action="store_true", help="prefer collector (mac/action) arrivals over archive")
    ap.add_argument("--physics", action="store_true", help="append all 27 NYC subway physics & topology features")
    ap.add_argument("--stations", default=None, help="optional path to stations.csv.gz (default: <lake>/context/stations.csv.gz)")
    ap.add_argument("--no-phantom-filter", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    from mta_delay_insights.lake import Lake
    from . import train_model as tm

    lake = Lake(args.lake)
    lake_days = lake.days("arrivals")
    if not lake_days:
        log.error("no arrivals found in lake %s", lake.root)
        return 2
    first = date.fromisoformat(args.start) if args.start else lake_days[0]
    last = date.fromisoformat(args.end) if args.end else min(lake_days[-1], date.today() - timedelta(days=1))
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]

    gtfs_cache_dir = Path(args.gtfs_cache) if args.gtfs_cache and Path(args.gtfs_cache).exists() else None
    static_provider: StaticProvider = (
        MultiPickGTFS(gtfs_cache_dir, fallback_zip=args.gtfs) if gtfs_cache_dir else lib.load_static(args.gtfs)
    )
    ctx_frames = tm.load_frames(lake.root, None, first, last, lake=lake)
    fc = tm.feature_context(ctx_frames, calendar_daytype=gtfs_daytype_lookup(static_provider))

    manifest = build_lake_features_duckdb(
        lake.root, args.out, static_provider, days, ctx=fc, eta_samples=ctx_frames.get("eta_samples"),
        k_set=tuple(range(1, args.max_k + 1)), sample=args.sample,
        filter_phantoms=not args.no_phantom_filter, prefer_archive=not args.collector,
        threads=args.threads, overwrite=args.overwrite,
        physics=args.physics, stations=args.stations,
    )
    total_rows = sum(m.get("rows", 0) for m in manifest)
    log.info("built %d days, %d total feature rows in %s", len(manifest), total_rows, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
