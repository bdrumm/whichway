"""Export what the browser needs to compute a live board directly from the MTA feeds.

The GTFS-Realtime endpoint allows cross-origin requests, so the published site
can poll the feeds itself every 30 seconds. The browser has no static GTFS, so
the build ships a compact extract: today's scheduled arrivals per monitored
platform (for lateness), each line's stop sequence with scheduled running
times (for stalled-train detection), the feeds to poll, and the constants the
server uses, so both sides agree.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .. import config
from ..sources.gtfs_static import NY_TZ, StaticGTFS, rt_trip_stem, rt_trip_suffix
from .client_model import band_at
from .simulate import DEFAULT_HOLD_EXTRA_SEC, MIN_HEADWAY_SEC
from .status import HOLD_SEC, STALL_SLACK_SEC

# lines the Line view offers (and the browser overlay needs); every subway route with a line-group feed
LINE_VIEW_ROUTES = ["1", "2", "3", "4", "5", "6", "7", "A", "C", "E", "B", "D", "F", "M", "G", "J", "Z", "L", "N", "Q", "R", "W", "SI"]


def api_endpoints(api_base: str | None) -> dict:
    """The engine's routes (plan A5) under ``api_base`` (the Worker's origin), for client_schedule.json and index.json.
    ``alerts_url`` is not among them: that key means the MTA alerts feed and must keep meaning it."""
    if not api_base:
        return {}
    base = api_base.rstrip("/") + "/"
    return {"api_base": base, "live_url": base + "data/live.json", "assessed_alerts_url": base + "data/alerts.json",
            "reports_base": base + "data/reports/", "stations_catalog": base + "data/stations.json"}


def _canonical_run_times(ev_sd: pd.DataFrame, ev_all: pd.DataFrame, seq: list[str]) -> tuple[list[int | None], dict[str, list[int | None]]]:
    """Per-adjacent-stop median scheduled run time across daytime trips (06:00-22:00, falling back to all trips),
    plus per-time-band run times so both daytime express and overnight local trips match their schedule."""
    n_seg = max(0, len(seq) - 1)
    if n_seg == 0:
        return [], {}

    def _collect(df: pd.DataFrame) -> tuple[list[list[float]], list[list[float]], dict[str, list[list[float]]]]:
        day_vals: list[list[float]] = [[] for _ in range(n_seg)]
        all_vals: list[list[float]] = [[] for _ in range(n_seg)]
        band_vals: dict[str, list[list[float]]] = {}
        if df.empty:
            return day_vals, all_vals, band_vals
        has_arr_sec = "arrival_sec" in df.columns
        gcols = ["service_date", "trip_id"] if "service_date" in df.columns else ["trip_id"]
        for _, g in df.sort_values("stop_sequence").groupby(gcols, sort=False):
            stops = g["stop_id"].tolist()
            ts_list = g["arrival_ts"].astype(float).tolist()
            at = dict(zip(stops, ts_list))
            at_sec = dict(zip(stops, g["arrival_sec"].astype(float).tolist())) if has_arr_sec else None
            for i, (a, b) in enumerate(zip(seq, seq[1:])):
                ta, tb = at.get(a), at.get(b)
                if ta is None or tb is None or tb <= ta:
                    continue
                dt = tb - ta
                all_vals[i].append(dt)
                if at_sec is not None and a in at_sec:
                    hour = int((at_sec[a] // 3600) % 24)
                else:
                    hour = datetime.fromtimestamp(ta, NY_TZ).hour
                if 6 <= hour < 22:
                    day_vals[i].append(dt)
                bname = band_at(ta)
                bv = band_vals.get(bname)
                if bv is None:
                    bv = [[] for _ in range(n_seg)]
                    band_vals[bname] = bv
                bv[i].append(dt)
        return day_vals, all_vals, band_vals

    base_df = ev_sd if not ev_sd.empty else ev_all
    day_vals, all_vals, _ = _collect(base_df)
    _, _, band_vals = _collect(ev_all if not ev_all.empty else base_df)
    run: list[int | None] = []
    for i in range(n_seg):
        vals = day_vals[i] or all_vals[i]
        run.append(int(round(float(np.median(vals)))) if vals else None)
    run_by_band: dict[str, list[int | None]] = {}
    for bname, bv in sorted(band_vals.items()):
        run_by_band[bname] = [int(round(float(np.median(bv[i])))) if bv[i] else run[i] for i in range(n_seg)]
    return run, run_by_band


def export_client_schedule(static: StaticGTFS, resolved: list[dict], journeys: list, out_data: Path, now: datetime,
                           feeds: list[str] | None = None, feed_urls: dict[str, str] | None = None, demo_now: float | None = None,
                           extra_routes: list[str] | None = None, api_base: str | None = None) -> dict:
    """``feed_urls`` overrides the feed URLs (the synthetic preview serves recorded feeds next to the site);
    ``api_base`` adds the engine's endpoints (``api_endpoints``) when the live board is served by the Worker;
    ``demo_now`` pins the browser's clock to the snapshot time so a recorded feed stays readable;
    ``extra_routes`` adds lines (topology + today's schedule) beyond the ones the targets and journeys need,
    for the Line view's live overlay. Writes client_schedule.json (small, for the Live page) and
    client_lines.json (per-line schedules, loaded by the Line view only)."""
    sd = (now - timedelta(hours=3)).date()
    days = [sd, sd + timedelta(days=1)]
    targets = {}
    routes_needed: set[str] = set()
    for t in resolved:
        sched = []
        for d in days:
            ev = static.scheduled_stop_events(t["stop_id"], d, [str(r) for r in t["routes"]])
            for r in ev.itertuples(index=False):
                sched.append([rt_trip_suffix(r.trip_id), str(r.route_id), int(r.arrival_ts)])
        sched.sort(key=lambda x: x[2])
        targets[t["id"]] = {"stop_id": t["stop_id"], "station_name": t.get("station_name") or t.get("station"), "direction": t.get("direction"),
                            "routes": [str(r) for r in t["routes"]], "label": t.get("label"), "sched": sched}
        routes_needed |= {str(r) for r in t["routes"]}
    for spec in journeys or []:
        for leg in spec.legs:
            routes_needed |= {str(r) for r in leg.routes}
    lines, line_sched = {}, {}
    for r in sorted(routes_needed | {str(x) for x in (extra_routes or [])}):
        for d in ("N", "S"):
            seq = static.canonical_stop_sequence(r, d)
            if not seq:
                continue
            idx = {s: i for i, s in enumerate(seq)}
            ev_by_day = [static.scheduled_stop_events(seq, day, [r]) for day in days]
            ev_sd = ev_by_day[0]
            non_empty = [df for df in ev_by_day if not df.empty]
            ev_all = pd.concat(non_empty, ignore_index=True) if non_empty else ev_sd
            run, run_by_band = _canonical_run_times(ev_sd, ev_all, seq)
            sched = []
            seen_sched: set[tuple[str, int, int]] = set()
            for ev_d in non_empty:
                # every trip across [sd, sd + 1]: its scheduled time at the last canonical stop it serves (the browser
                # derives the time at any earlier stop from the canonical / time-band running times)
                for t_id, g in ev_d.sort_values("stop_sequence").groupby("trip_id", sort=False):
                    last = g.iloc[-1]
                    entry = (rt_trip_stem(t_id), int(idx[last["stop_id"]]), int(last["arrival_ts"]))
                    if entry not in seen_sched:
                        seen_sched.add(entry)
                        sched.append(list(entry))
            try:
                dist = [None if x is None else round(x) for x in static.segment_lengths(r, d)]
            except Exception:
                dist = []
            line_obj = {"stops": seq, "names": [static.stop_name(s) for s in seq], "run_sec": run, "dist_m": dist}
            if run_by_band:
                line_obj["run_sec_by_band"] = run_by_band
            lines[f"{r}_{d}"] = line_obj
            line_sched[f"{r}_{d}"] = sorted(sched, key=lambda x: x[2])
    transfers = station_transfers(static, lines)
    all_routes = {x for v in config.SUBWAY_FEED_ROUTES.values() for x in v}
    target_feeds = sorted(feeds or {config.feed_for_route(r) for r in routes_needed if r in all_routes})
    feed_keys = sorted(set(target_feeds) | (set() if feed_urls else set(config.SUBWAY_FEED_ROUTES)))
    (out_data / "client_lines.json").write_text(json.dumps({"generated_at": now.isoformat(), "service_date": sd.isoformat(), "lines": line_sched}))
    out = {"generated_at": now.isoformat(), "service_date": sd.isoformat(), "targets": targets, "lines": lines,
           "feeds": {k: (feed_urls or {}).get(k) or config.rt_feed_url(k) for k in feed_keys}, "target_feeds": target_feeds,
           "route_feeds": {r: k for k, rs in config.SUBWAY_FEED_ROUTES.items() for r in rs},
           "transfers": transfers,
           "journeys": [{"id": j.id, "label": j.label, "legs": [{"from_stop": l.from_stop, "to_stop": l.to_stop, "routes": [str(r) for r in l.routes],
                                                                  "from_name": l.from_name, "to_name": l.to_name, "transfer_min": l.transfer_min} for l in j.legs]}
                        for j in (journeys or [])],
           "alerts_url": config.rt_feed_url("subway_alerts_json"),
           "demo_now": demo_now,
           "constants": {"hold_sec": HOLD_SEC, "stall_slack_sec": STALL_SLACK_SEC, "past_slack_sec": 90, "gap_ratio": config.DEFAULTS.gap_ratio, "bunching_ratio": config.DEFAULTS.bunching_ratio,
                         "hold_extra_sec": DEFAULT_HOLD_EXTRA_SEC, "min_headway_sec": MIN_HEADWAY_SEC}}
    out.update(api_endpoints(api_base))
    (out_data / "client_schedule.json").write_text(json.dumps(out))
    return out


def station_transfers(static: StaticGTFS, lines: dict, default_sec: int = 120, same_platform_sec: int = 0) -> dict[str, list[dict]]:
    """For every stop of every exported line: the other lines' stops in the same station complex.

    A complex is the set of parent stations joined by GTFS transfers.txt (plus the stop's own parent); the
    minimum transfer time comes from transfers.txt when the pair is listed, except between lines that share the
    very same stop (the same platform, or across it), which is `same_platform_sec`. The browser and the app use
    this to offer destinations reachable with one change and to plan the connection."""
    parent = {}
    for key, ln in lines.items():
        for sid in ln["stops"]:
            parent[sid] = static.parent_of(sid)
    # union-find over parents
    root: dict[str, str] = {}
    def find(x):
        root.setdefault(x, x)
        while root[x] != x:
            root[x] = root[root[x]]; x = root[x]
        return x
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            root[ra] = rb
    min_sec: dict[tuple[str, str], int] = {}
    tr = getattr(static, "transfers", None)
    parents_set = set(parent.values())
    if tr is not None and not tr.empty and {"from_stop_id", "to_stop_id"} <= set(tr.columns):
        for r in tr.itertuples(index=False):
            a, b = str(r.from_stop_id), str(r.to_stop_id)
            if a in root or b in root or a in parents_set or b in parents_set:
                union(a, b)
            mt = getattr(r, "min_transfer_time", None)
            try:
                if mt is not None and mt == mt:
                    min_sec[(a, b)] = int(float(mt)); min_sec.setdefault((b, a), int(float(mt)))
            except (TypeError, ValueError):
                pass
    by_complex: dict[str, list[tuple[str, str]]] = {}
    routes_at_stop: dict[str, set[str]] = {}
    for key, ln in lines.items():
        route = key.split("_")[0]
        for sid in ln["stops"]:
            by_complex.setdefault(find(parent[sid]), []).append((key, sid))
            routes_at_stop.setdefault(sid, set()).add(route)
    out: dict[str, list[dict]] = {}
    for sid, origin_routes in routes_at_stop.items():
        members = by_complex.get(find(parent[sid]), [])
        complex_routes = {k.split("_")[0] for k, _ in members}
        if len(complex_routes) <= 1:
            continue
        by_target: dict[tuple[str, str], int] = {}
        p1 = parent[sid]
        for key2, sid2 in members:
            r2 = key2.split("_")[0]
            # On a single-route platform, no rider ever arrives on another route so same-route entries are never
            # a transfer. On a shared platform (multiple routes at sid, e.g. A/C/F at Jay St A41N), store EVERY
            # line serving the complex so each origin route sees all valid cross-route transfers without overwriting.
            if len(origin_routes) == 1 and r2 in origin_routes:
                continue
            p2 = parent[sid2]
            if sid == sid2:
                # the same platform, or the one across it (the F and the A at Jay St, the 2 and the 3 at Wall St):
                # no walk. transfers.txt gives 180 s for most such pairs, a station-wide allowance rather than a
                # walk; the rider's own changes there measured 11 to 17 s (Oct 6 and 8, 2026), and the 3 minutes
                # put every route through Jay St behind the one via W 4 St and its forecasts 3 minutes late.
                sec = same_platform_sec
            else:
                sec = min_sec.get((p1, p2), min_sec.get((p1, p1), default_sec) if p1 == p2 else default_sec)
            tk = (key2, sid2)
            by_target[tk] = min(by_target[tk], int(sec)) if tk in by_target else int(sec)
        if by_target:
            out[sid] = [{"line": k2, "stop": s2, "min_sec": sec} for (k2, s2), sec in sorted(by_target.items())]
    return out


def export_client_geometry(static, keys: list[str], out_data: Path, now=None) -> dict:
    """Stop coordinates and the simplified track per exported line ("F_N"), for map views; a separate file
    because it is only needed on demand."""
    lines = {}
    for k in keys:
        route, _, direction = k.rpartition("_")
        try:
            seq = static.canonical_stop_sequence(route, direction)
        except Exception:
            seq = []
        if not seq:
            continue
        try:
            shape = static.pattern_shape(route, direction)
        except Exception:
            shape = []
        lines[k] = {"coords": static.stop_coords(seq), "shape": shape}
    out = {"generated_at": now.isoformat() if now is not None else None, "lines": lines}
    (out_data / "client_geometry.json").write_text(json.dumps(out, separators=(",", ":")))
    return out
