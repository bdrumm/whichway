"""Detect developing incidents from recent observed arrivals, holds, and open gaps before an alert exists.

Uses segment x hour-band standardized residual z-scores ``z = (delta - mu) / max(sigma, 30s)``
and a 2-sided Page CUSUM detector, fused with live ``STOPPED_AT`` holds, open headway ratios
(``H_open / H_sched``), and cross-route corroboration on the same physical track.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..analysis import prewarn as pw
from ..analysis.schedule_match import service_date_of
from ..sources.gtfs_static import StaticGTFS
from ..storage.db import Store
from .client_model import band_at


def _clean_track(v) -> str | None:
    if v is None or (isinstance(v, (float, np.floating)) and np.isnan(v)) or pd.isna(v):
        return None
    s = str(v).strip()
    return None if (not s or s.lower() in ("nan", "none")) else s


def _sched_lateness(df: pd.DataFrame, static: StaticGTFS) -> pd.Series:
    starts = df["start_date"] if "start_date" in df.columns else pd.Series([None] * len(df), index=df.index)
    sched = [static.scheduled_arrival(t, s, service_date_of(ts, sd, t)) for t, s, ts, sd in
             zip(df["trip_id"], df["stop_id"], df["arrival_ts"], starts)]
    return df["arrival_ts"] - pd.to_numeric(pd.Series(sched, index=df.index), errors="coerce")


def _fit_candidate_baselines(
    store: Store,
    static: StaticGTFS,
    now: float,
    cand_stops: set[str],
    lookback_days: int = 7,
) -> dict:
    """Fit robust (segment x hour-band) baselines on ONLY the stops of active candidate segments."""
    empty = {"by_seg_band": {}, "by_seg": {}, "by_route_band": {}, "prior": (0.0, pw.PRIOR_SIGMA_SEC)}
    if not cand_stops:
        return empty
    hist = store.arrivals(sorted(cand_stops), now - lookback_days * 86400.0, now - 3600.0)
    if hist is None or len(hist) < 20:
        return empty
    hist = hist.sort_values(["trip_key", "arrival_ts"]).copy()
    hist["lateness_sec"] = _sched_lateness(hist, static)
    losses = pw.segment_losses(hist)
    if losses.empty:
        return empty
    return pw.fit_segment_baselines(losses, min_n=10, min_sigma_sec=pw.MIN_SIGMA_SEC, prior_sigma_sec=pw.PRIOR_SIGMA_SEC)


def _sched_headway_at(static: StaticGTFS, stop_id: str, route_id: str, now: float, cache: dict) -> float | None:
    sd = service_date_of(now, None)
    key = (stop_id, str(route_id), sd)
    ev = cache.get(key)
    if ev is None:
        df = static.scheduled_stop_events(stop_id, sd, [str(route_id)])
        ev = np.sort(df["arrival_ts"].to_numpy(dtype=float)) if not df.empty else np.array([], dtype=float)
        cache[key] = ev
    if ev.size < 2:
        return None
    # Local scheduled headway around `now` (within +-1h window)
    near = ev[(ev >= now - 3600.0) & (ev <= now + 3600.0)]
    if near.size >= 2:
        diffs = np.diff(near)
        diffs = diffs[diffs > 0]
        if diffs.size:
            return float(np.median(diffs))
    diffs = np.diff(ev)
    diffs = diffs[diffs > 0]
    return float(np.median(diffs)) if diffs.size else None


def _collect_holds(
    store: Store | None,
    now: float,
    window_sec: float,
    live_holds: list[dict] | pd.DataFrame | None,
) -> dict[tuple[str, str], list[dict]]:
    """Map ``(route_id, stop_id)`` -> active/recent holds with duration >= 120s."""
    by_rs: dict[tuple[str, str], list[dict]] = {}
    if store is not None:
        try:
            dw = store.dwells(None, now - window_sec, now + 1.0)
            if dw is not None and not dw.empty:
                dw = dw[pd.to_numeric(dw["dwell_sec"], errors="coerce") >= pw.HOLD_MIN_SEC]
                for r in dw.itertuples(index=False):
                    by_rs.setdefault((str(r.route_id), str(r.stop_id)), []).append({
                        "route_id": str(r.route_id), "direction": getattr(r, "direction", ""),
                        "stop_id": str(r.stop_id), "hold_sec": float(r.dwell_sec),
                        "started_ts": float(r.stopped_from_ts),
                    })
        except Exception:
            pass
    if live_holds is not None:
        rows = live_holds.to_dict(orient="records") if isinstance(live_holds, pd.DataFrame) else list(live_holds)
        for h in rows:
            dur = h.get("hold_sec", h.get("dwell_sec", h.get("since_update_sec", 0.0)))
            if dur is None or not np.isfinite(dur) or float(dur) < pw.HOLD_MIN_SEC:
                continue
            r = str(h.get("route_id") or "")
            s = str(h.get("stop_id") or h.get("pos_stop_id") or "")
            if not r or not s:
                continue
            by_rs.setdefault((r, s), []).append({
                "route_id": r, "direction": str(h.get("direction") or (s[-1] if s[-1:] in ("N", "S") else "")),
                "stop_id": s, "hold_sec": float(dur),
                "started_ts": float(h.get("started_ts", h.get("stopped_from_ts", now - float(dur)))),
            })
    return by_rs


def developing_incidents(
    store: Store | None,
    static: StaticGTFS,
    now: float,
    alerts_now: pd.DataFrame | None = None,
    window_sec: float = 1200.0,
    min_trains: int = 2,
    min_loss_sec: float = 120.0,
    min_share: float = 0.6,
    live_holds: list[dict] | pd.DataFrame | None = None,
    baselines: dict | None = None,
    k_drift: float = pw.CUSUM_DRIFT_K,
    h_threshold: float = pw.CUSUM_THRESHOLD_H,
    z_train: float = pw.Z_TRAIN_THRESHOLD,
) -> list[dict]:
    if store is None and not live_holds:
        return []
    a = store.arrivals(None, now - 3600.0, now + 1.0) if store is not None else pd.DataFrame()
    holds_by_rs = _collect_holds(store, now, window_sec, live_holds)
    if a.empty and not holds_by_rs:
        return []

    alerted_routes: set[str] = set()
    if alerts_now is not None and not alerts_now.empty and "kind" in alerts_now:
        for r in alerts_now[alerts_now["kind"] == "delay"]["routes"]:
            alerted_routes |= {str(x) for x in (r or [])}

    now_band = band_at(float(now))
    sched_hw_cache: dict = {}
    out: list[dict] = []

    if not a.empty:
        a = a.sort_values(["trip_key", "arrival_ts"]).copy()
        a["lat"] = _sched_lateness(a, static)
        # Keep last observed arrival per (route_id, stop_id) for open headway ratio H_open / H_sched
        last_arr_rs = a.groupby(["route_id", "stop_id"])["arrival_ts"].max().to_dict()
        a = a.dropna(subset=["lat"])
        g = a.groupby("trip_key")
        a["prev_stop"] = g["stop_id"].shift(1)
        a["prev_lat"] = g["lat"].shift(1)
        a["prev_ts"] = g["arrival_ts"].shift(1)
        a = a.dropna(subset=["prev_stop"])
        a = a[(a["arrival_ts"] - a["prev_ts"] > 0) & (a["arrival_ts"] - a["prev_ts"] < 1800) & (a["arrival_ts"] >= now - window_sec)]
        a["delta"] = a["lat"] - a["prev_lat"]
        a["route_id"] = a["route_id"].astype(str)
        a["_trk"] = [_clean_track(v) for v in a["actual_track"]] if "actual_track" in a.columns else None

        # Fit baselines lazily on ONLY stops with elevated recent activity or live holds
        base = baselines
        if base is None and store is not None and not a.empty:
            cand_stops: set[str] = set()
            for (route, direction, prev, stop), grp in a.groupby(["route_id", "direction", "prev_stop", "stop_id"], sort=False):
                if (grp["delta"] >= 45.0).any() or ((str(route), prev) in holds_by_rs) or ((str(route), stop) in holds_by_rs):
                    cand_stops.add(str(prev))
                    cand_stops.add(str(stop))
            base = _fit_candidate_baselines(store, static, now, cand_stops)

        # Pass 1: compute per-segment standardized z-scores & 2-sided Page CUSUM
        seg_stats: dict[tuple[str, str, str, str], dict] = {}
        # Physical-track corroboration map: (prev_stop, stop_id, track) -> set of elevated routes
        elevated_by_track: dict[tuple[str, str, str], set[str]] = {}
        for (route, direction, prev, stop), grp in a.groupby(["route_id", "direction", "prev_stop", "stop_id"], sort=False):
            gs = grp.sort_values("arrival_ts")
            ts = gs["arrival_ts"].to_numpy(dtype=float)
            deltas = gs["delta"].to_numpy(dtype=float)
            band_i = band_at(float(ts[-1]))
            mu, sig = pw.lookup_segment_baseline(base, str(route), str(direction), str(prev), str(stop), band_i)
            z = (deltas - mu) / max(sig, pw.MIN_SIGMA_SEC)
            s_pos, s_neg = pw.page_cusum(z, ts, k_drift=k_drift, reset_gap_sec=window_sec * 1.5)
            cusum_pos = float(np.max(s_pos)) if s_pos.size else 0.0
            cusum_neg = float(np.max(s_neg)) if s_neg.size else 0.0
            max_z = float(np.max(z)) if z.size else 0.0
            slow_mask = (z >= z_train) & (deltas > 0.0)
            trks = {t for t in gs["_trk"] if t is not None}
            seg_stats[(str(route), str(direction), str(prev), str(stop))] = {
                "grp": gs, "ts": ts, "deltas": deltas, "z": z,
                "mu": mu, "sig": sig, "band": band_i,
                "cusum_pos": cusum_pos, "cusum_neg": cusum_neg, "max_z": max_z,
                "slow_mask": slow_mask, "tracks": trks,
            }
            if cusum_pos >= 2.0 or max_z >= 2.0:
                for trk in trks:
                    elevated_by_track.setdefault((str(prev), str(stop), trk), set()).add(str(route))

        # Pass 2: fuse CUSUM + live holds + open headway ratio + same-track cross-route corroboration
        reported_hold_keys: set[tuple[str, str]] = set()
        for (route, direction, prev, stop), st in seg_stats.items():
            deltas = st["deltas"]
            ts = st["ts"]
            slow_mask = st["slow_mask"]
            n = int(len(deltas))
            n_slow = int(slow_mask.sum())

            # Live holds on either endpoint of this segment
            seg_holds = holds_by_rs.get((route, prev), []) + holds_by_rs.get((route, stop), [])
            n_holds = len(seg_holds)
            max_hold_sec = max((h["hold_sec"] for h in seg_holds), default=0.0)
            z_hold = min(6.0, max(0.0, (max_hold_sec - 60.0) / 45.0)) if max_hold_sec >= pw.HOLD_MIN_SEC else 0.0

            # Open headway ratio H_open / H_sched at stop
            last_t = last_arr_rs.get((route, stop))
            h_open = max(0.0, float(now) - float(last_t)) if last_t is not None else 0.0
            h_sched = _sched_headway_at(static, stop, route, now, sched_hw_cache)
            hw_ratio = float(h_open / h_sched) if (h_sched is not None and h_sched > 0) else float("nan")
            z_hw = min(5.0, (hw_ratio - pw.OPEN_HEADWAY_RATIO_MIN) * 2.0) if (np.isfinite(hw_ratio) and hw_ratio >= pw.OPEN_HEADWAY_RATIO_MIN) else 0.0

            # Cross-route corroboration on the exact same physical track
            corrob: set[str] = set()
            for trk in st["tracks"]:
                corrob |= (elevated_by_track.get((prev, stop, trk), set()) - {route})
            corrob_list = sorted(corrob)
            z_corrob = 1.5 if corrob_list else 0.0

            fused = st["cusum_pos"] + 0.5 * z_hold + 0.5 * z_hw + z_corrob

            std_hit = (n >= min_trains and n_slow >= min_trains and (n_slow / n) >= min_share and fused >= h_threshold)
            hold_hit = (n_holds >= 1 and fused >= h_threshold and (n_slow >= 1 or (np.isfinite(hw_ratio) and hw_ratio >= pw.OPEN_HEADWAY_RATIO_MIN)))
            if not (std_hit or hold_hit):
                continue

            if n_holds >= 1:
                reported_hold_keys.add((route, prev))
                reported_hold_keys.add((route, stop))

            slow_deltas = deltas[slow_mask] if n_slow > 0 else deltas
            slow_ts = ts[slow_mask] if n_slow > 0 else ts
            mean_loss = float(np.mean(slow_deltas)) if slow_deltas.size else float(max_hold_sec)
            max_loss = float(np.max(slow_deltas)) if slow_deltas.size else float(max_hold_sec)
            first_ts = float(np.min(slow_ts)) if slow_ts.size else min(h["started_ts"] for h in seg_holds)
            last_ts = float(np.max(slow_ts)) if slow_ts.size else float(now)

            extras = []
            if corrob_list:
                extras.append(f"corroborated on same track by {'/'.join(corrob_list)}")
            if n_holds >= 1:
                extras.append(f"{n_holds} held train ({max_hold_sec / 60:.1f} min)")
            if np.isfinite(hw_ratio) and hw_ratio >= pw.OPEN_HEADWAY_RATIO_MIN:
                extras.append(f"open headway {hw_ratio:.1f}x sched")
            extra_txt = f" [{'; '.join(extras)}]" if extras else ""

            out.append({
                "route_id": route, "direction": direction, "from_stop": prev, "to_stop": stop,
                "from_name": static.stop_name(prev), "to_name": static.stop_name(stop),
                "n_trains": n, "n_slow": n_slow,
                "mean_loss_sec": mean_loss, "max_loss_sec": max_loss,
                "first_seen_ts": first_ts, "last_seen_ts": last_ts,
                "alerted": route in alerted_routes,
                "cusum_z": round(st["cusum_pos"], 2),
                "cusum_neg": round(st["cusum_neg"], 2),
                "max_z": round(st["max_z"], 2),
                "baseline_mu_sec": round(st["mu"], 1),
                "baseline_sigma_sec": round(st["sig"], 1),
                "open_headway_ratio": round(hw_ratio, 2) if np.isfinite(hw_ratio) else None,
                "n_holds": n_holds,
                "max_hold_sec": round(max_hold_sec, 1) if n_holds else 0.0,
                "corroborated_routes": corrob_list,
                "fused_score": round(float(fused), 2),
                "band": st["band"],
                "text": (f"{route} {'northbound' if direction == 'N' else 'southbound'}: "
                         f"the last {n_slow} of {n} trains lost {mean_loss / 60:.1f} min between "
                         f"{static.stop_name(prev)} and {static.stop_name(stop)}{extra_txt}"
                         + ("" if route in alerted_routes else " (no alert posted yet)")),
            })

        # Pass 3: emit pure live-hold + open-headway early pre-warnings even before trains complete the segment
        for (route, stop), hlist in holds_by_rs.items():
            if (route, stop) in reported_hold_keys:
                continue
            max_hold_sec = max(h["hold_sec"] for h in hlist)
            z_hold = min(6.0, max(0.0, (max_hold_sec - 60.0) / 45.0))
            last_t = last_arr_rs.get((route, stop))
            h_open = max(0.0, float(now) - float(last_t)) if last_t is not None else max_hold_sec
            h_sched = _sched_headway_at(static, stop, route, now, sched_hw_cache)
            hw_ratio = float(h_open / h_sched) if (h_sched is not None and h_sched > 0) else float("nan")
            z_hw = min(5.0, (hw_ratio - pw.OPEN_HEADWAY_RATIO_MIN) * 2.0) if (np.isfinite(hw_ratio) and hw_ratio >= pw.OPEN_HEADWAY_RATIO_MIN) else 0.0
            fused = z_hold + 0.5 * z_hw
            if fused < h_threshold:
                continue
            direction = hlist[0].get("direction") or (stop[-1] if stop[-1:] in ("N", "S") else "N")
            out.append({
                "route_id": route, "direction": direction, "from_stop": stop, "to_stop": stop,
                "from_name": static.stop_name(stop), "to_name": static.stop_name(stop),
                "n_trains": len(hlist), "n_slow": len(hlist),
                "mean_loss_sec": float(max_hold_sec), "max_loss_sec": float(max_hold_sec),
                "first_seen_ts": float(min(h["started_ts"] for h in hlist)), "last_seen_ts": float(now),
                "alerted": route in alerted_routes,
                "cusum_z": 0.0, "cusum_neg": 0.0, "max_z": round(z_hold, 2),
                "baseline_mu_sec": 0.0, "baseline_sigma_sec": pw.PRIOR_SIGMA_SEC,
                "open_headway_ratio": round(hw_ratio, 2) if np.isfinite(hw_ratio) else None,
                "n_holds": len(hlist), "max_hold_sec": round(max_hold_sec, 1),
                "corroborated_routes": [], "fused_score": round(float(fused), 2),
                "band": now_band,
                "text": (f"{route} {'northbound' if direction == 'N' else 'southbound'}: "
                         f"live hold ({max_hold_sec / 60:.1f} min) at {static.stop_name(stop)}"
                         + (f" with open headway {hw_ratio:.1f}x sched" if np.isfinite(hw_ratio) and hw_ratio >= pw.OPEN_HEADWAY_RATIO_MIN else "")
                         + ("" if route in alerted_routes else " (no alert posted yet)")),
            })
    else:
        # Live holds only (no recent arrivals in store)
        for (route, stop), hlist in holds_by_rs.items():
            max_hold_sec = max(h["hold_sec"] for h in hlist)
            z_hold = min(6.0, max(0.0, (max_hold_sec - 60.0) / 45.0))
            if z_hold < h_threshold:
                continue
            direction = hlist[0].get("direction") or (stop[-1] if stop[-1:] in ("N", "S") else "N")
            out.append({
                "route_id": route, "direction": direction, "from_stop": stop, "to_stop": stop,
                "from_name": static.stop_name(stop), "to_name": static.stop_name(stop),
                "n_trains": len(hlist), "n_slow": len(hlist),
                "mean_loss_sec": float(max_hold_sec), "max_loss_sec": float(max_hold_sec),
                "first_seen_ts": float(min(h["started_ts"] for h in hlist)), "last_seen_ts": float(now),
                "alerted": route in alerted_routes,
                "cusum_z": 0.0, "cusum_neg": 0.0, "max_z": round(z_hold, 2),
                "baseline_mu_sec": 0.0, "baseline_sigma_sec": pw.PRIOR_SIGMA_SEC,
                "open_headway_ratio": None, "n_holds": len(hlist), "max_hold_sec": round(max_hold_sec, 1),
                "corroborated_routes": [], "fused_score": round(float(z_hold), 2),
                "band": now_band,
                "text": (f"{route} {'northbound' if direction == 'N' else 'southbound'}: "
                         f"live hold ({max_hold_sec / 60:.1f} min) at {static.stop_name(stop)}"
                         + ("" if route in alerted_routes else " (no alert posted yet)")),
            })

    out.sort(key=lambda x: (x["alerted"], -x["fused_score"], -x["mean_loss_sec"] * max(x["n_slow"], 1)))
    return out[:12]
