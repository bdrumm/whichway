"""Serve the learned arrival model for live trains with exact train-serve feature parity.

For a live train and a target stop ``d`` the model constructs the exact same causal state
that :func:`mta_delay_insights.models.features.build_training_rows` builds offline:
* the train's last observed stop ``u`` (from the store's recent matched, confidence-filtered
  arrivals, falling back to the feed's next stop), its lateness and momentum there
  (updating ``mom1``/``mom3`` consistently when ``position_lateness_sec`` overrides ``lat_u``);
* 1st & 2nd leaders ahead at ``u``, causal ``gap_behind_sec``, static ``sched_headway_sec``,
  and ``headway_ratio``;
* route- & direction-keyed ``seg_recent_excess``, ``seg_last_excess``, ``seg_staleness``,
  ``downstream_recent_excess`` (sum of recent ``k=1`` excesses along ``u -> d``), and exact
  ``[t - 900, t)`` ``dest_recent_lateness``;
* ``route_recent_lateness``, ``route_arrivals_30`` (0.0 when none, never NaN), ``net_recent_lateness``;
* live alerts (covering ``now``), events, NWS, hourly causal weather, and climatology;
* blending with calibrated feed ETAs (or :class:`LiveFeedFusionModel` when attached).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

from pathlib import Path

import numpy as np
import pandas as pd

from ..models.arrival import ArrivalModel, STATUS_CODE
from ..models.context import FeatureContext, cached_context, gtfs_daytype_lookup
from ..models.features import GAP_BEHIND_MAX_LAGS, ROUTE_CODE, ROUTES, batch_live_features
from ..models.physics import (
    StationTopologyIndex,
    clean_dwells_df,
    clean_track_id,
    clean_train_id,
    parent_stop_id,
)
from ..sources.gtfs_static import StaticGTFS, direction_from_stop_id
from ..storage.db import Store
from .status import LiveTrain

_EMPTY = pd.DataFrame(columns=["trip_key", "trip_id", "route_id", "direction", "stop_id", "arrival_ts", "sched_ts", "lateness_sec"])
BLEND_CORR_RHO = 0.70   # empirical state-vs-feed error correlation prevents over-tight blended intervals


@dataclass
class LearnedContext:
    model: object  # ArrivalModel or TrackGraphModel (duck-typed on .ready, .features, .predict, .fusion_model)
    store: Store | None
    static: StaticGTFS
    now: float
    alerts_df: pd.DataFrame | None = None
    weather_daily: pd.DataFrame | None = None
    events_df: pd.DataFrame | None = None
    nws_df: pd.DataFrame | None = None
    climatology: dict | None = None
    weather_hourly: pd.DataFrame | None = None
    client_model: dict | None = None
    stations: str | Path | pd.DataFrame | None = None
    merge_junctions: pd.DataFrame | None = None
    dwells_df: pd.DataFrame | None = None
    _recent: pd.DataFrame | None = None
    _fctx: FeatureContext | None = None
    _cal_daytype: object = None
    _seq: dict = field(default_factory=dict)
    _hw_cache: dict = field(default_factory=dict)
    _by_trip: dict = field(default_factory=dict)
    _by_stop: dict = field(default_factory=dict)
    _by_stop_track: dict = field(default_factory=dict)
    _by_stop_cs: dict = field(default_factory=dict)
    _by_route_cs: dict = field(default_factory=dict)
    _all_ts: np.ndarray | None = None
    _all_cs: np.ndarray | None = None
    _hop1_cache: dict = field(default_factory=dict)
    _topology: StationTopologyIndex | None = None
    _dwell_cs: dict | None = None
    _trip_ends: dict | None = None
    _mj_ready: bool = False
    _mj_by_stop_track: dict = field(default_factory=dict)
    _mj_by_stop: dict = field(default_factory=dict)
    _mj_events: dict = field(default_factory=dict)
    _train_state: dict = field(default_factory=dict)
    _pred: dict = field(default_factory=dict)

    # ------------------------------------------------------------------ shared, once per snapshot
    def line_index(self, route: str, direction: str | None) -> dict[str, int]:
        """stop_id -> index on the route's canonical stop sequence (cached)."""
        key = (str(route), str(direction or "N"))
        if key not in self._seq:
            try:
                self._seq[key] = {sid: i for i, sid in enumerate(self.static.canonical_stop_sequence(*key))}
            except Exception:
                self._seq[key] = {}
        return self._seq[key]

    @property
    def fctx(self) -> FeatureContext:
        """Alert / event / weather timelines built once per snapshot, explicitly covering ``self.now``."""
        if self._fctx is None:
            if self._cal_daytype is None and self.static is not None:
                self._cal_daytype = gtfs_daytype_lookup(self.static)
            self._fctx = cached_context(
                self.alerts_df, self.weather_daily, self.events_df, self.nws_df,
                self.climatology, self.weather_hourly, now=self.now,
                calendar_daytype=self._cal_daytype,
            )
        return self._fctx

    def _sched_at(self, train: LiveTrain, stop_id: str) -> float | None:
        """Scheduled arrival of ``train`` at ``stop_id``, using ``sched_trip_id`` when matched via nearest fallback."""
        if train.service_date is None:
            return None
        if train.sched_trip_id:
            return self.static.static_trip_arrival(train.sched_trip_id, stop_id, train.service_date)
        return self.static.scheduled_arrival(train.trip_id, stop_id, train.service_date)

    def _sched_headway_at(self, stop_id: str, route_id: str, sd: date | None, sched_u: float) -> float | None:
        """Scheduled headway (seconds) before this trip's ``sched_u`` on ``route_id`` at ``stop_id`` (matches schedule_match)."""
        if sd is None or not np.isfinite(sched_u):
            return None
        key = (str(stop_id), sd, str(route_id))
        entry = self._hw_cache.get(key)
        if entry is None:
            try:
                ev = self.static.scheduled_stop_events(str(stop_id), sd, [str(route_id)])
                if ev.empty:
                    entry = (np.zeros(0, dtype=float), np.zeros(0, dtype=float))
                else:
                    ev = ev.sort_values("arrival_ts")
                    ts = ev["arrival_ts"].values.astype(float)
                    hw = np.concatenate([[np.nan], np.diff(ts)])
                    entry = (ts, hw)
            except Exception:
                entry = (np.zeros(0, dtype=float), np.zeros(0, dtype=float))
            self._hw_cache[key] = entry
        ts_arr, hw_arr = entry
        if len(ts_arr) == 0:
            return None
        pos = int(np.searchsorted(ts_arr, sched_u))
        # Check exact/nearest scheduled arrival within 5 seconds
        best_i = -1
        best_d = 1e9
        for cand in (pos - 1, pos):
            if 0 <= cand < len(ts_arr):
                diff = abs(ts_arr[cand] - sched_u)
                if diff < best_d:
                    best_d = diff
                    best_i = cand
        if best_i >= 0 and best_d <= 30.0 and np.isfinite(hw_arr[best_i]):
            return float(hw_arr[best_i])
        # Fallback: median headway in ±45 min window around sched_u
        lo = int(np.searchsorted(ts_arr, sched_u - 2700.0, side="left"))
        hi = int(np.searchsorted(ts_arr, sched_u + 2700.0, side="right"))
        win = hw_arr[lo:hi]
        win = win[np.isfinite(win)]
        if len(win):
            return float(np.median(win))
        fin = hw_arr[np.isfinite(hw_arr)]
        return float(np.median(fin)) if len(fin) else None

    def recent(self) -> pd.DataFrame:
        """Confidence- & lateness-filtered arrivals of the last two hours, deduped on ``(trip_key, stop_id)``."""
        if self._recent is None:
            rec = _EMPTY
            if self.store is not None:
                a = self.store.arrivals(None, self.now - 2 * 3600, self.now + 1)
                if not a.empty:
                    if "confidence" in a.columns:
                        a = a[pd.to_numeric(a["confidence"], errors="coerce").fillna(0.0) >= 0.6].copy()
                    if not a.empty:
                        a = a.drop_duplicates(["trip_key", "stop_id"]).sort_values(["trip_key", "arrival_ts"])
                        from ..analysis.schedule_match import match_arrivals
                        m = match_arrivals(a, self.static).dropna(subset=["lateness_sec"])
                        if not m.empty:
                            m["route_id"] = m["route_id"].astype(str)
                            if "direction" not in m.columns:
                                m["direction"] = m["stop_id"].map(lambda s: direction_from_stop_id(str(s)) or "")
                            else:
                                m["direction"] = m["direction"].fillna("").astype(str)
                            m = m[(m["lateness_sec"] > -900) & (m["lateness_sec"] < 5400)].copy()
                            m["sched_ts"] = m["sched_arrival_ts"]
                            rec = m.sort_values(["arrival_ts", "trip_key"]).reset_index(drop=True)
            self._recent = rec
            if not rec.empty:
                act_trk = rec["actual_track"] if "actual_track" in rec.columns else [None] * len(rec)
                sch_trk = rec["sched_track"] if "sched_track" in rec.columns else [None] * len(rec)
                rec["_phys_track"] = [clean_track_id(a_v, s_v) for a_v, s_v in zip(act_trk, sch_trk)]
                self._by_trip = {k: g.sort_values(["arrival_ts", "stop_id"]) for k, g in rec.groupby("trip_key", sort=False)}
                self._by_stop = {k: g.sort_values(["arrival_ts", "trip_key"]) for k, g in rec.groupby("stop_id", sort=False)}
                has_trk = rec["_phys_track"].notna()
                if has_trk.any():
                    self._by_stop_track = {
                        (str(sid), str(trk)): g.sort_values(["arrival_ts", "trip_key"])
                        for (sid, trk), g in rec.loc[has_trk].groupby(["stop_id", "_phys_track"], sort=False)
                    }
                # Prefix-sum arrays for O(log N) exact [t - window, t) queries matching build_training_rows
                all_ts = rec["arrival_ts"].values.astype(float)
                all_lat = rec["lateness_sec"].values.astype(float)
                self._all_ts = all_ts
                self._all_cs = np.concatenate([[0.0], np.cumsum(all_lat)])
                for sid, g in self._by_stop.items():
                    ts_s = g["arrival_ts"].values.astype(float)
                    cs_s = np.concatenate([[0.0], np.cumsum(g["lateness_sec"].values.astype(float))])
                    self._by_stop_cs[sid] = (ts_s, cs_s)
                for rd, g in rec.groupby(["route_id", "direction"], sort=False):
                    g = g.sort_values("arrival_ts")
                    ts_r = g["arrival_ts"].values.astype(float)
                    cs_r = np.concatenate([[0.0], np.cumsum(g["lateness_sec"].values.astype(float))])
                    self._by_route_cs[rd] = (ts_r, cs_r)
        return self._recent

    @property
    def topology(self) -> StationTopologyIndex:
        if self._topology is None:
            self._topology = StationTopologyIndex.from_source(self.stations)
        return self._topology

    def _ensure_dwells(self) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        if self._dwell_cs is None:
            self._dwell_cs = {}
            raw = self.dwells_df
            if raw is None and self.store is not None:
                try:
                    raw = self.store.dwells(None, self.now - 3600.0, self.now + 1.0)
                except Exception:
                    raw = None
            dw = clean_dwells_df(raw)
            if not dw.empty:
                for sid, g in dw.groupby("stop_id", sort=False):
                    g = g.sort_values("stopped_to_ts")
                    ts = g["stopped_to_ts"].values.astype(float)
                    cs = np.concatenate([[0.0], np.cumsum(g["dwell_sec"].values.astype(float))])
                    self._dwell_cs[str(sid)] = (ts, cs)
        return self._dwell_cs

    def _recent_dwell_mean(self, stop_id: str, t_ref: float, window: float = 1800.0) -> float | None:
        entry = self._ensure_dwells().get(str(stop_id))
        if entry is None:
            return None
        ts_arr, cs_arr = entry
        if len(ts_arr) == 0:
            return None
        hi = int(np.searchsorted(ts_arr, t_ref, side="right"))
        lo = int(np.searchsorted(ts_arr, t_ref - window, side="right"))
        n = hi - lo
        if n <= 0:
            return None
        return float((cs_arr[hi] - cs_arr[lo]) / n)

    def _ensure_trip_ends(self) -> dict[str, dict]:
        if self._trip_ends is None:
            self._trip_ends = {}
            self.recent()
            for tk, g in self._by_trip.items():
                if g.empty:
                    continue
                first = g.iloc[0]
                last = g.iloc[-1]
                tid = clean_train_id(first["train_id"]) if "train_id" in g.columns else None
                term_lat = float(last["lateness_sec"]) if np.isfinite(last["lateness_sec"]) else None
                self._trip_ends[str(tk)] = {
                    "trip_key": str(tk),
                    "route_id": str(first["route_id"]),
                    "direction": str(first["direction"]),
                    "train_id": tid,
                    "origin_parent": parent_stop_id(str(first["stop_id"])),
                    "origin_ts": float(first["arrival_ts"]),
                    "origin_sched_ts": float(first["sched_ts"]) if np.isfinite(first["sched_ts"]) else None,
                    "term_parent": parent_stop_id(str(last["stop_id"])),
                    "term_ts": float(last["arrival_ts"]),
                    "term_sched_ts": float(last["sched_ts"]) if np.isfinite(last["sched_ts"]) else None,
                    "term_lateness": term_lat,
                }
        return self._trip_ends

    def _turnaround_for(
        self,
        key: str,
        route_id: str,
        direction: str,
        train_id: str | None,
        origin_parent: str,
        origin_ts: float,
        origin_sched_ts: float | None,
    ) -> tuple[float | None, float | None, float]:
        """Strictly causal inbound -> outbound terminal turnaround carry-over (train_id relay -> FIFO fallback)."""
        ends = self._ensure_trip_ends()
        best_tid = None
        best_tid_ts = -1.0
        best_fifo = None
        best_fifo_ts = -1.0
        for tk, info in ends.items():
            if tk == key or info["term_lateness"] is None:
                continue
            dt = origin_ts - info["term_ts"]
            if dt <= 0.0 or dt > 3600.0:
                continue
            if train_id is not None and info["train_id"] == train_id and 60.0 <= dt <= 3600.0:
                if info["term_ts"] > best_tid_ts:
                    best_tid_ts = info["term_ts"]
                    best_tid = info
            if (
                info["route_id"] == route_id
                and info["term_parent"] == origin_parent
                and info["direction"] != direction
                and 90.0 <= dt <= 2400.0
            ):
                if info["term_ts"] > best_fifo_ts:
                    best_fifo_ts = info["term_ts"]
                    best_fifo = info
        chosen = best_tid if best_tid is not None else best_fifo
        if chosen is None:
            return None, None, 0.0
        in_lat = float(chosen["term_lateness"])
        slack: float | None = None
        if origin_sched_ts is not None and chosen["term_sched_ts"] is not None:
            slack = max(0.0, float(origin_sched_ts) - float(chosen["term_sched_ts"]))
        excess = max(0.0, in_lat - (slack if slack is not None else 0.0))
        return in_lat, slack, excess

    def _ensure_merge_index(self) -> None:
        if self._mj_ready:
            return
        self._mj_ready = True
        mj = self.merge_junctions
        if mj is None:
            mj = getattr(self.model, "merge_junctions", None)
        if mj is None or (isinstance(mj, pd.DataFrame) and mj.empty):
            return
        if not isinstance(mj, pd.DataFrame):
            return
        by_st: dict[tuple[str, str], set[str]] = {}
        for r in mj[["stop_id", "actual_track", "prev_stop"]].itertuples(index=False):
            by_st.setdefault((str(r.stop_id), str(r.actual_track)), set()).add(str(r.prev_stop))
        self._mj_by_stop_track = by_st
        by_s: dict[str, list[tuple[str, set[str]]]] = {}
        for (sid, trk), branches in by_st.items():
            by_s.setdefault(sid, []).append((trk, branches))
        self._mj_by_stop = by_s

        # Build competing-branch event streams identical to physics.enrich_features_duckdb SQL
        rec = self.recent()
        if rec.empty:
            return
        # Track prev_stop per (trip_key, stop_id)
        raw_ev: dict[tuple[str, str, str], dict[float, float]] = {}
        branch_to_juncs: dict[str, list[tuple[str, str]]] = {}
        for (m_stop, m_trk), branches in by_st.items():
            for b in branches:
                branch_to_juncs.setdefault(b, []).append((m_stop, m_trk))
        for _tk, g in self._by_trip.items():
            stops = g["stop_id"].astype(str).tolist()
            trks = g["_phys_track"].tolist()
            ts_list = g["arrival_ts"].values.astype(float)
            lat_list = g["lateness_sec"].values.astype(float)
            prev_s: str | None = None
            for s, trk, t_v, l_v in zip(stops, trks, ts_list, lat_list):
                if np.isfinite(l_v):
                    # Stream 1: arrivals AT merge stop (m_stop, m_track) from prev_stop
                    if prev_s is not None and trk is not None and (s, trk) in by_st:
                        d_ev = raw_ev.setdefault((s, trk, prev_s), {})
                        if t_v not in d_ev or l_v > d_ev[t_v]:
                            d_ev[t_v] = float(l_v)
                    # Stream 2: arrivals AT upstream feeder stop feeding merge (m_stop, m_track)
                    if s in branch_to_juncs:
                        for m_stop, m_trk in branch_to_juncs[s]:
                            d_ev = raw_ev.setdefault((m_stop, m_trk, s), {})
                            if t_v not in d_ev or l_v > d_ev[t_v]:
                                d_ev[t_v] = float(l_v)
                prev_s = s
        for k_ev, mp in raw_ev.items():
            items = sorted(mp.items())
            self._mj_events[k_ev] = (
                np.array([x[0] for x in items], dtype=float),
                np.array([x[1] for x in items], dtype=float),
            )

    def _merge_pressure_along(
        self,
        path: tuple[str, ...],
        t_eval: float,
        ego_track: str | None = None,
    ) -> tuple[float, float | None, float | None, float]:
        """Compute strictly causal downstream merge pressure along ``path = (u, ..., d)``."""
        self._ensure_merge_index()
        if not self._mj_by_stop or len(path) < 2:
            return 0.0, None, None, 0.0
        n_merges = 0.0
        max_lat: float | None = None
        min_gap: float | None = None
        pressure = 0.0
        for i in range(1, len(path)):
            m_stop = str(path[i])
            ego_branch = str(path[i - 1])
            cands = self._mj_by_stop.get(m_stop)
            if not cands:
                continue
            matched_juncs = []
            if ego_track is not None:
                for m_trk, branches in cands:
                    if m_trk == ego_track:
                        matched_juncs.append((m_trk, branches))
            if not matched_juncs:
                for m_trk, branches in cands:
                    if ego_branch in branches:
                        matched_juncs.append((m_trk, branches))
            if not matched_juncs:
                continue
            step_hit = False
            for m_trk, branches in matched_juncs:
                for other_b in branches:
                    if other_b == ego_branch:
                        continue
                    step_hit = True
                    ev = self._mj_events.get((m_stop, m_trk, other_b))
                    if ev is None:
                        continue
                    ts_arr, lat_arr = ev
                    idx = int(np.searchsorted(ts_arr, t_eval, side="left")) - 1
                    if idx < 0:
                        continue
                    gap = float(t_eval - ts_arr[idx])
                    if gap <= 900.0:
                        lat_v = float(lat_arr[idx])
                        max_lat = lat_v if max_lat is None else max(max_lat, lat_v)
                        min_gap = gap if min_gap is None else min(min_gap, gap)
                        pressure += max(lat_v, 0.0) / max(gap, 30.0)
            if step_hit:
                n_merges += 1.0
        return n_merges, max_lat, min_gap, pressure

    def _window_mean_count(self, ts_arr: np.ndarray | None, cs_arr: np.ndarray | None,
                           t_ref: float, window: float) -> tuple[float | None, float]:
        if ts_arr is None or len(ts_arr) == 0:
            return None, 0.0
        lo = int(np.searchsorted(ts_arr, t_ref - window, side="left"))
        hi = int(np.searchsorted(ts_arr, t_ref, side="left"))
        n = hi - lo
        if n <= 0:
            return None, 0.0
        return float((cs_arr[hi] - cs_arr[lo]) / n), float(n)

    def _causal_gap_behind_live(self, mine: pd.DataFrame, key: str, t_u: float) -> float | None:
        """Exact parity with ``features._causal_gap_behind``: walk earlier stops of this trip (lag 1..8) and return
        the follower headway at the most recent earlier stop whose follower already passed strictly in ``(t_j, t_u]``."""
        if len(mine) < 2:
            return None
        stop_ids = mine["stop_id"].values
        arr_ts = mine["arrival_ts"].values.astype(float)
        n = len(mine)
        # mine.iloc[-1] is stop u at t_u; walk lag = 1..GAP_BEHIND_MAX_LAGS backwards
        for lag in range(1, min(GAP_BEHIND_MAX_LAGS, n - 1) + 1):
            idx = n - 1 - lag
            s_j = str(stop_ids[idx])
            t_j = float(arr_ts[idx])
            at_s = self._by_stop.get(s_j)
            if at_s is None or at_s.empty:
                continue
            ts_s = at_s["arrival_ts"].values.astype(float)
            tk_s = at_s["trip_key"].values
            pos = int(np.searchsorted(ts_s, t_j, side="right"))
            while pos < len(ts_s) and tk_s[pos] == key:
                pos += 1
            if pos < len(ts_s):
                nxt_t = float(ts_s[pos])
                gap = nxt_t - t_j
                if nxt_t <= t_u and 0.0 < gap <= 3600.0:
                    return gap
        return None

    def _recent_seg_excess(self, route_id: str, direction: str, u: str, d: str,
                           t_eval: float, exclude_key: str) -> tuple[float | None, float | None, float | None]:
        """Rolling-3 recent excess, last excess, and staleness for ``(route_id, direction, u, d)`` strictly < ``t_eval``."""
        rd = self._by_stop.get(d)
        ru = self._by_stop.get(u)
        if rd is None or ru is None:
            return None, None, None
        rd_f = rd[(rd["route_id"] == route_id) & (rd["direction"] == direction) &
                  (rd["arrival_ts"] < t_eval) & (rd["trip_key"] != exclude_key)]
        if rd_f.empty:
            return None, None, None
        ru_f = ru[(ru["route_id"] == route_id) & (ru["direction"] == direction)]
        if ru_f.empty:
            return None, None, None
        lu = dict(zip(ru_f["trip_key"].values, zip(ru_f["lateness_sec"].values, ru_f["sched_ts"].values)))
        pairs = []
        for tk, ld, sd, at in zip(rd_f["trip_key"].values, rd_f["lateness_sec"].values,
                                  rd_f["sched_ts"].values, rd_f["arrival_ts"].values):
            hit = lu.get(tk)
            if hit is None:
                continue
            lu_, su_ = hit
            sr = float(sd) - float(su_)
            if np.isfinite(ld) and np.isfinite(lu_) and 0.0 < sr < 10800.0:
                delta = float(np.clip(float(ld) - float(lu_), -900.0, 3600.0))
                pairs.append((delta, float(at)))
        if not pairs:
            return None, None, None
        stale = float(min(t_eval - pairs[-1][1], 7200.0))
        if stale > 3600.0:
            return None, None, stale
        recent = float(np.mean([p[0] for p in pairs[-3:]]))
        last = float(pairs[-1][0])
        return recent, last, stale

    def _hop1_recent_excess(self, route_id: str, direction: str, a: str, b: str, t_eval: float) -> float | None:
        """Cached recent rolling-3 ``k=1`` excess for consecutive hop ``(route_id, direction, a -> b)`` strictly < ``t_eval``."""
        ck = (route_id, direction, a, b, round(t_eval, 3))
        if ck in self._hop1_cache:
            return self._hop1_cache[ck]
        # Verify consecutive k=1 hop (seq_b - seq_a == 1) for trips passing a -> b
        rd = self._by_stop.get(b)
        ru = self._by_stop.get(a)
        val: float | None = None
        if rd is not None and ru is not None:
            rd_f = rd[(rd["route_id"] == route_id) & (rd["direction"] == direction) & (rd["arrival_ts"] < t_eval)]
            if not rd_f.empty:
                ru_f = ru[(ru["route_id"] == route_id) & (ru["direction"] == direction)]
                if not ru_f.empty:
                    lu = dict(zip(ru_f["trip_key"].values, zip(ru_f["lateness_sec"].values, ru_f["sched_ts"].values)))
                    pairs = []
                    for tk, ld, sd, at in zip(rd_f["trip_key"].values, rd_f["lateness_sec"].values,
                                              rd_f["sched_ts"].values, rd_f["arrival_ts"].values):
                        hit = lu.get(tk)
                        if hit is None:
                            continue
                        lu_, su_ = hit
                        sr = float(sd) - float(su_)
                        if np.isfinite(ld) and np.isfinite(lu_) and 0.0 < sr < 10800.0:
                            pairs.append((float(np.clip(float(ld) - float(lu_), -900.0, 3600.0)), float(at)))
                    if pairs and (t_eval - pairs[-1][1]) <= 3600.0:
                        val = float(np.mean([p[0] for p in pairs[-3:]]))
        self._hop1_cache[ck] = val
        return val

    # ------------------------------------------------------------------ per train
    def train_state(self, train: LiveTrain) -> dict | None:
        """Where the train is and how it got there: the same for every stop ahead (cached per train)."""
        key = f"{train.start_date or ''}|{train.trip_id}"
        if key in self._train_state:
            return self._train_state[key]
        self.recent()
        st = self._train_state_uncached(train, key)
        self._train_state[key] = st
        return st

    def _train_state_uncached(self, train: LiveTrain, key: str) -> dict | None:
        mine = self._by_trip.get(key, _EMPTY)
        held_override = False
        if not mine.empty and np.isfinite(mine["lateness_sec"].iloc[-1]) and self.now - float(mine["arrival_ts"].iloc[-1]) < 1200:
            last = mine.iloc[-1]
            u = str(last["stop_id"])
            t_u = float(last["arrival_ts"])
            obs_lat_u = float(last["lateness_sec"])
            lat_u = obs_lat_u
            sched_u = float(last["sched_ts"])
            lat = mine["lateness_sec"].values
            # If vehicle position proves the train has been held since its last arrival, update lat_u AND
            # update mom1/mom3 consistently so the trees see the hold growth rather than fake mean-reversion!
            if train.position_lateness_sec is not None and train.position_lateness_sec > lat_u + 60:
                lat_u = float(train.position_lateness_sec)
                held_override = True
                mom1 = float(lat_u - lat[-2]) if len(lat) >= 2 and np.isfinite(lat[-2]) else float(lat_u - obs_lat_u)
                mom3 = float(lat_u - lat[-4]) if len(lat) >= 4 and np.isfinite(lat[-4]) else None
            else:
                mom1 = float(lat[-1] - lat[-2]) if len(lat) >= 2 and np.isfinite(lat[-2]) else None
                mom3 = float(lat[-1] - lat[-4]) if len(lat) >= 4 and np.isfinite(lat[-4]) else None
            k_off = 1
            t_eval = float(self.now) if held_override else t_u
            sched_hw = float(last["sched_headway_sec"]) if ("sched_headway_sec" in last.index and pd.notna(last["sched_headway_sec"])) else \
                self._sched_headway_at(u, train.route_id, train.service_date, sched_u)
        else:
            if train.lateness_sec is None or not train.started or not train.next_stop_id:
                return None
            u = train.next_stop_id
            t_u = float(train.next_eta_ts)
            lat_u = float(train.effective_lateness_sec)
            sched_u = self._sched_at(train, u)
            if sched_u is None:
                return None
            k_off, mom1, mom3 = 0, None, None
            t_eval = float(self.now)
            sched_hw = self._sched_headway_at(u, train.route_id, train.service_date, float(sched_u))

        # traffic ahead (1st & 2nd leader) at u: strictly before t_u (aligned cleanly for k_off=0 too!)
        gap = leader_lat = same = leader_mom = None
        gap2 = leader2_lat = None
        at_u = self._by_stop.get(u)
        can_measure_leaders = (k_off == 1) or (t_u <= self.now + 90.0)
        if at_u is not None and can_measure_leaders:
            t_ref_u = t_u if k_off == 1 else min(t_u, float(self.now))
            prior = at_u[(at_u["arrival_ts"] < t_ref_u) & (at_u["trip_key"] != key)]
            if not prior.empty:
                lead = prior.iloc[-1]
                g1 = float(t_ref_u - lead["arrival_ts"])
                if 0.0 <= g1 <= 3600.0:
                    gap = g1
                    leader_lat = float(lead["lateness_sec"]) if np.isfinite(lead["lateness_sec"]) else None
                    same = float(str(lead["route_id"]) == str(train.route_id))
                    lrows = self._by_trip.get(lead["trip_key"])
                    if lrows is not None:
                        lv = lrows[lrows["arrival_ts"] <= lead["arrival_ts"]]["lateness_sec"].values
                        if len(lv) >= 2 and np.isfinite(lv[-1]) and np.isfinite(lv[-2]):
                            leader_mom = float(lv[-1] - lv[-2])
                if len(prior) >= 2:
                    lead2 = prior.iloc[-2]
                    g2 = float(t_ref_u - lead2["arrival_ts"])
                    if 0.0 <= g2 <= 7200.0:
                        gap2 = g2
                        leader2_lat = float(lead2["lateness_sec"]) if np.isfinite(lead2["lateness_sec"]) else None

        gap_behind = self._causal_gap_behind_live(mine, key, t_u) if k_off == 1 else None
        hw_ratio = (gap / max(sched_hw, 60.0)) if (gap is not None and sched_hw is not None and np.isfinite(sched_hw)) else None

        # Physical track-level leaders keyed on (stop_id, phys_track); graceful NaN when track unknown
        ego_trk = (
            clean_track_id(mine.iloc[-1].get("actual_track"), mine.iloc[-1].get("sched_track"))
            if (k_off == 1 and not mine.empty)
            else clean_track_id(getattr(train, "actual_track", None), getattr(train, "sched_track", None))
        )
        trk_gap = trk_lead_lat = trk_lead_diff = trk_lead2_lat = trk_gap_ratio = None
        if ego_trk is not None and can_measure_leaders:
            at_ut = self._by_stop_track.get((u, ego_trk))
            if at_ut is not None:
                t_ref_u = t_u if k_off == 1 else min(t_u, float(self.now))
                prior_t = at_ut[(at_ut["arrival_ts"] < t_ref_u) & (at_ut["trip_key"] != key)]
                if not prior_t.empty:
                    lead_t = prior_t.iloc[-1]
                    tg1 = float(t_ref_u - lead_t["arrival_ts"])
                    if 0.0 <= tg1 <= 3600.0:
                        trk_gap = tg1
                        trk_lead_lat = float(lead_t["lateness_sec"]) if np.isfinite(lead_t["lateness_sec"]) else None
                        trk_lead_diff = float(str(lead_t["route_id"]) != str(train.route_id))
                        if sched_hw is not None and np.isfinite(sched_hw):
                            trk_gap_ratio = tg1 / max(float(sched_hw), 60.0)
                    if len(prior_t) >= 2:
                        lead_t2 = prior_t.iloc[-2]
                        tg2 = float(t_ref_u - lead_t2["arrival_ts"])
                        if 0.0 <= tg2 <= 7200.0:
                            trk_lead2_lat = float(lead_t2["lateness_sec"]) if np.isfinite(lead_t2["lateness_sec"]) else None

        dr = str(train.direction or direction_from_stop_id(u) or "")
        r_ts, r_cs = self._by_route_cs.get((str(train.route_id), dr), (None, None))
        route_recent, n_route = self._window_mean_count(r_ts, r_cs, t_eval, 1800.0)
        net_recent, _ = self._window_mean_count(self._all_ts, self._all_cs, t_eval, 900.0)

        sq = self.line_index(train.route_id, dr or "N")
        pos_u = sq.get(u)
        u_seq_idx = float(len(mine) - 1) if (k_off == 1 and not mine.empty) else None
        eff_pos_u = float(pos_u) if pos_u is not None else (u_seq_idx if u_seq_idx is not None else 99.0)

        # Origin-gated terminal turnaround carry-over (pos_u <= 3)
        in_lat = layover_slack = None
        turn_excess = 0.0
        if eff_pos_u <= 3.0:
            if k_off == 1 and not mine.empty:
                orig_row = mine.iloc[0]
                orig_parent = parent_stop_id(str(orig_row["stop_id"]))
                orig_ts = float(orig_row["arrival_ts"])
                orig_sched = float(orig_row["sched_ts"]) if np.isfinite(orig_row["sched_ts"]) else None
                ego_tid = clean_train_id(train.train_id or (orig_row["train_id"] if "train_id" in orig_row.index else None))
            else:
                orig_parent = parent_stop_id(u)
                orig_ts = float(t_u)
                orig_sched = float(sched_u) if np.isfinite(sched_u) else None
                ego_tid = clean_train_id(train.train_id)
            in_lat, layover_slack, turn_excess = self._turnaround_for(
                key, str(train.route_id), dr, ego_tid, orig_parent, orig_ts, orig_sched
            )

        # Newell dwell-headway crowding at origin u
        recent_u_dwell = self._recent_dwell_mean(u, t_eval, 1800.0)
        eff_gap = trk_gap if trk_gap is not None else gap
        hw_excess = max(0.0, float(eff_gap) - float(sched_hw)) if (eff_gap is not None and sched_hw is not None and np.isfinite(sched_hw)) else 0.0
        st_act = self.topology.stop_activity(u)
        newell_press = (hw_excess * st_act) if math.isfinite(st_act) else float("nan")

        return {
            "key": key, "u": u, "t_u": t_u, "t_eval": t_eval, "lat_u": lat_u, "sched_u": float(sched_u),
            "k_off": k_off, "mom1": mom1, "mom3": mom3,
            "gap": gap, "gap_behind": gap_behind, "headway_ratio": hw_ratio,
            "leader_lat": leader_lat, "same": same, "leader_mom": leader_mom,
            "leader2_lat": leader2_lat, "gap2": gap2,
            "sched_hw": sched_hw,
            "ego_trk": ego_trk,
            "trk_gap_ahead": trk_gap, "trk_leader_lateness": trk_lead_lat,
            "trk_leader_diff_route": trk_lead_diff, "trk_leader2_lateness": trk_lead2_lat,
            "trk_gap_ratio": trk_gap_ratio,
            "inbound_lateness": in_lat, "layover_slack": layover_slack, "turnaround_excess": turn_excess,
            "recent_stop_dwell_sec": recent_u_dwell, "headway_excess_sec": hw_excess,
            "station_activity": st_act, "newell_crowding_pressure": newell_press,
            "route_recent": route_recent, "n_route": n_route, "net_recent": net_recent,
            "pos_u": None if pos_u is None else float(pos_u),
            "stops_to_end": float(len(sq) - 1 - pos_u) if pos_u is not None else None,
            "seq": sq, "direction": dr,
        }

    def _stop_row(self, train: LiveTrain, ts: dict, d: str) -> dict | None:
        """The feature row's stop-specific part for target ``d`` (None when d is not ahead or unscheduled)."""
        j = train.stops_until(d)
        if j is None or (ts["k_off"] == 0 and j == 0):
            return None
        sched_d = self._sched_at(train, d)
        if sched_d is None:
            return None
        sched_run = float(sched_d) - ts["sched_u"]
        if sched_run <= 0 or sched_run >= 3 * 3600:
            return None
        k = int(j + ts["k_off"])
        u, key, t_eval, dr = ts["u"], ts["key"], ts["t_eval"], ts["direction"]
        route_id = str(train.route_id)

        # Route- & direction-keyed segment excess strictly < t_eval
        seg, seg_last, seg_stale = self._recent_seg_excess(route_id, dr, u, d, t_eval, key)

        # Destination recent lateness strictly in [t_eval - 900, t_eval)
        d_ts, d_cs = self._by_stop_cs.get(d, (None, None))
        dest, _ = self._window_mean_count(d_ts, d_cs, t_eval, 900.0)

        # Intermediate stop path u -> ... -> d for downstream_recent_excess and exact sum_k1_prof
        upcoming = [s for s, _ in train.stops[: j + 1]]
        path = tuple([u] + upcoming) if ts["k_off"] == 1 else tuple(upcoming)
        ds_sum = 0.0
        ds_hits = 0
        for a, b in zip(path, path[1:]):
            e1 = self._hop1_recent_excess(route_id, dr, a, b, t_eval)
            if e1 is not None and math.isfinite(e1):
                ds_sum += e1
                ds_hits += 1
        downstream_recent = ds_sum if ds_hits > 0 else None

        # Corridor topology (outdoor / open-cut / river crossings / CBTC; graceful NaN if stations absent)
        frac_out, frac_oc, n_riv, cbtc_frac = self.topology.corridor_stats(path)
        # Downstream merge junction pressure along u -> d
        n_merges, m_max_lat, m_min_gap, m_pressure = self._merge_pressure_along(path, t_eval, ego_track=ts.get("ego_trk"))
        # Destination recent dwell in (t_eval - 1800, t_eval]
        dest_dwell = self._recent_dwell_mean(d, t_eval, 1800.0)

        feed_eta_d = train.eta_at(d)
        feed_excess = (feed_eta_d - (float(sched_d) + ts["lat_u"])) if feed_eta_d is not None else None
        sq = ts["seq"]
        pos_d = sq.get(d)
        d_is_last = float(pos_d >= len(sq) - 1) if (pos_d is not None and sq) else None
        tc = float(getattr(train, "track_changed", 0.0) or 0.0)
        nan = float("nan")

        def f(v):
            return nan if v is None else float(v)

        return {
            "trip_key": key,
            "route_id": route_id, "direction": dr, "u": u, "d": d, "t": float(t_eval),
            "k": k, "sched_run_sec": float(sched_run),
            "sched_sec_per_stop": float(sched_run) / max(float(k), 1.0),
            "log_sched_run": float(math.log1p(max(float(sched_run), 0.0))),
            "lateness_u": ts["lat_u"], "mom1": f(ts["mom1"]), "mom3": f(ts["mom3"]),
            "gap_ahead_sec": f(ts["gap"]), "gap_behind_sec": f(ts["gap_behind"]), "headway_ratio": f(ts["headway_ratio"]),
            "leader_lateness": f(ts["leader_lat"]), "leader_same_route": f(ts["same"]), "leader_mom1": f(ts["leader_mom"]),
            "leader2_lateness": f(ts["leader2_lat"]), "gap_ahead_2": f(ts["gap2"]),
            "sched_headway_sec": f(ts["sched_hw"]),
            "seg_recent_excess": f(seg), "seg_last_excess": f(seg_last), "seg_staleness": f(seg_stale),
            "downstream_recent_excess": f(downstream_recent), "dest_recent_lateness": f(dest),
            "feed_excess": f(feed_excess), "track_changed": tc, "reconstructed_track_changed": tc,
            "route_recent_lateness": f(ts["route_recent"]), "net_recent_lateness": f(ts["net_recent"]),
            "route_arrivals_30": float(ts["n_route"]),
            "pos_u": f(ts["pos_u"]), "stops_to_end": f(ts["stops_to_end"]), "d_is_last": f(d_is_last),
            # 27 production physics features (weather interactions populated in batch_live_features)
            "trk_gap_ahead": f(ts["trk_gap_ahead"]),
            "trk_leader_lateness": f(ts["trk_leader_lateness"]),
            "trk_leader_diff_route": f(ts["trk_leader_diff_route"]),
            "trk_leader2_lateness": f(ts["trk_leader2_lateness"]),
            "trk_gap_ratio": f(ts["trk_gap_ratio"]),
            "n_merges_ahead": float(n_merges),
            "merge_other_max_lateness": f(m_max_lat),
            "merge_other_min_gap": f(m_min_gap),
            "merge_pressure_score": float(m_pressure),
            "frac_outdoor_ahead": float(frac_out),
            "frac_open_cut_ahead": float(frac_oc),
            "n_river_crossings_ahead": float(n_riv),
            "cbtc_frac_ahead": float(cbtc_frac),
            "inbound_lateness": f(ts["inbound_lateness"]),
            "layover_slack": f(ts["layover_slack"]),
            "turnaround_excess": float(ts["turnaround_excess"]),
            "recent_stop_dwell_sec": f(ts["recent_stop_dwell_sec"]),
            "dest_recent_dwell_sec": f(dest_dwell),
            "headway_excess_sec": float(ts["headway_excess_sec"]),
            "station_activity": float(ts["station_activity"]),
            "newell_crowding_pressure": float(ts["newell_crowding_pressure"]),
            "_hop_path": path, "_sched_d": float(sched_d), "_feed_eta": feed_eta_d,
        }

    def _feed_calibration(self, route_id: str, horizon_sec: float, feed_spread: float | None,
                          feed_bias: float | None) -> tuple[float, float | None]:
        """Return ``(bias_sec, spread_sec)`` for calibrating live feed ETAs before blending/fusion."""
        bias = 0.0 if feed_bias is None else float(feed_bias)
        spread = feed_spread
        if self.client_model:
            try:
                from .client_model import calibration_at
                cal = calibration_at(self.client_model, str(route_id), max(0.0, horizon_sec))
                if feed_bias is None:
                    bias = float(cal.get("bias") or 0.0)
                if spread is None and cal.get("p90") is not None and cal.get("p10") is not None:
                    spread = max(30.0, float(cal["p90"]) - float(cal["p10"]))
            except Exception:
                pass
        return bias, spread

    # ------------------------------------------------------------------ prediction
    def predict_many(self, train: LiveTrain, stop_ids: list[str], feed_spread: float | None = None,
                     feed_bias: float | None = None) -> dict[str, dict]:
        """{stop_id: {'eta_ts', 'lo_ts', 'hi_ts', 'excess_sec', 'k', 'u', ...}} for every predictable stop, in one call.

        Uses :class:`LiveFeedFusionModel` when attached to ``self.model``; otherwise blends state predictions
        with calibrated feed ETAs whenever ``feed_excess`` is not already an input feature of the state model.
        """
        if not self.model.ready or not stop_ids:
            return {}
        ts = self.train_state(train)
        if ts is None:
            return {}
        out: dict[str, dict] = {}
        todo, rows = [], []
        for d in stop_ids:
            ck = (ts["key"], d)
            if ck in self._pred:
                if self._pred[ck] is not None:
                    out[d] = self._pred[ck]
                continue
            row = self._stop_row(train, ts, d)
            if row is None:
                self._pred[ck] = None
                continue
            todo.append(d)
            rows.append(row)
        if rows:
            X = batch_live_features(rows, self.fctx)
            pred = self.model.predict(X)
            fusion = getattr(self.model, "fusion_model", None)
            use_fusion = fusion is not None and getattr(fusion, "ready", False)
            model_feats = getattr(self.model, "features", ())
            can_blend = "feed_excess" not in model_feats
            dwell_so_far = float(train.since_update_sec) if train.since_update_sec is not None else float("nan")
            st_code = STATUS_CODE.get(str(train.pos_status or ""), float("nan"))
            rc = float(ROUTE_CODE.get(str(train.route_id), len(ROUTES)))

            for i, (d, row) in enumerate(zip(todo, rows)):
                base = row["_sched_d"] + row["lateness_u"]
                p10, p50, p90 = float(pred["p10"].iloc[i]), float(pred["p50"].iloc[i]), float(pred["p90"].iloc[i])
                eta, lo, hi = base + p50, base + p10, base + p90
                feed_eta = row["_feed_eta"]
                blended = False
                if feed_eta is not None:
                    h_feed = max(0.0, float(feed_eta) - self.now)
                    bias, eff_spread = self._feed_calibration(train.route_id, h_feed, feed_spread, feed_bias)
                    cal_feed_eta = float(feed_eta) + bias
                    if use_fusion:
                        fdf = pd.DataFrame([{
                            "state_p10": p10, "state_p50": p50, "state_p90": p90,
                            "calibrated_feed_excess": cal_feed_eta - base,
                            "feed_horizon": h_feed, "dwell_so_far": dwell_so_far,
                            "status_code": st_code, "track_changed": float(row["track_changed"]),
                            "route_code": rc, "k": float(row["k"]),
                        }])
                        fp = fusion.predict(fdf)
                        eta = base + float(fp["p50"].iloc[0])
                        lo = base + float(fp["p10"].iloc[0])
                        hi = base + float(fp["p90"].iloc[0])
                        blended = True
                    elif can_blend and eff_spread is not None:
                        # Correlated inverse-variance blend with calibrated feed ETA preserving asymmetric tails
                        sd_m = max((p90 - p10) / 2.56, 1.0)
                        sd_f = max(float(eff_spread) / 2.56, 1.0)
                        var_m, var_f = sd_m ** 2, sd_f ** 2
                        w = var_f / (var_m + var_f)
                        eta = w * eta + (1.0 - w) * cal_feed_eta
                        var_b = (w ** 2) * var_m + ((1.0 - w) ** 2) * var_f + 2.0 * w * (1.0 - w) * BLEND_CORR_RHO * sd_m * sd_f
                        scale = math.sqrt(max(var_b, 1.0)) / sd_m
                        lo = min(eta, eta + (p10 - p50) * scale)
                        hi = max(eta, eta + (p90 - p50) * scale)
                        blended = True
                res = {"eta_ts": eta, "lo_ts": lo, "hi_ts": hi, "excess_sec": eta - base, "k": row["k"], "u": row["u"],
                       "feed_eta_ts": feed_eta, "range_sec": hi - lo, "blended": blended}
                self._pred[(ts["key"], d)] = res
                out[d] = res
        return out

    def state_for(self, train: LiveTrain, d: str) -> dict | None:
        """Feature row for predicting the train's arrival at stop ``d``; None when not predictable."""
        ts = self.train_state(train)
        if ts is None:
            return None
        row = self._stop_row(train, ts, d)
        if row is None:
            return None
        row["_lat_u"] = row["lateness_u"]
        row["_u"] = row["u"]
        return row

    def predict(self, train: LiveTrain, d: str, feed_spread: float | None = None,
                feed_bias: float | None = None) -> dict | None:
        """One stop; see ``predict_many``."""
        return self.predict_many(train, [d], feed_spread, feed_bias=feed_bias).get(d)
