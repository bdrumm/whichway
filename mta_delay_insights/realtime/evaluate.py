"""Close the loop on the live forecasts: record what each snapshot predicted for the monitored
platforms and score it against the arrivals observed afterwards.

Three predictions are scored per (train, platform): the MTA feed's ETA, the model ETA shown on the
Live page (look-back calibration or the learned model), and the forward simulation's baseline
projection (position-corrected, no overtaking). The corroboration flag is scored too: when the
train's position said the feed was optimistic, did the train really arrive later than the feed said?
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..sources.gtfs_static import NY_TZ
from .propagation import HORIZON_BUCKETS, horizon_bucket

PROJECTION_COLUMNS = ["made_ts", "target_id", "stop_id", "trip_id", "route_id", "horizon_sec", "feed_eta_ts", "model_eta_ts", "model_source",
                      "sim_eta_ts", "hold_eta_ts", "corroboration", "holding", "stalled", "stops_away"]
OPTIONAL_PROJECTION_COLUMNS = ["eta_lo_ts", "eta_hi_ts", "client_eta_ts"]
FORECAST_EVAL_COLUMNS = PROJECTION_COLUMNS + ["arrival_ts", "feed_err_sec", "model_err_sec", "sim_err_sec"]
MAX_ARRIVAL_AFTER_ETA_SEC = 7200.0


def projections_from_live(live: dict) -> list[dict]:
    """One row per predicted arrival at a monitored platform in a live snapshot."""
    made = live.get("generated_ts")
    if not made:
        return []
    sim_at: dict[tuple[str, str], float] = {}          # (trip_id, stop_id) -> baseline projected arrival
    hold_at: dict[tuple[str, str], float] = {}
    for entry in live.get("simulation") or []:
        for name, store in (("baseline", sim_at), ("hold_persists", hold_at)):
            sc = (entry.get("scenarios") or {}).get(name)
            if not sc:
                continue
            stops = [s["stop_id"] for s in sc["stops"]]
            for t in sc["trains"]:
                for i, ts in t["points"]:
                    if 0 <= i < len(stops):
                        store[(t["trip_id"], stops[i])] = float(ts)
    rows = []
    for st in live.get("stations") or []:
        sid = st.get("stop_id")
        for a in st.get("arrivals") or []:
            if a.get("started") is False or not a.get("feed_eta_ts"):
                continue
            pos = a.get("position") or {}
            row = {"made_ts": float(made), "target_id": st.get("id"), "stop_id": sid, "trip_id": a["trip_id"], "route_id": a.get("route_id"),
                   "horizon_sec": float(a["feed_eta_ts"]) - float(made), "feed_eta_ts": float(a["feed_eta_ts"]),
                   "model_eta_ts": float(a["model_eta_ts"]) if a.get("model_eta_ts") is not None else None, "model_source": a.get("model_source"),
                   "sim_eta_ts": sim_at.get((a["trip_id"], sid)), "hold_eta_ts": hold_at.get((a["trip_id"], sid)),
                   "corroboration": pos.get("corroboration"), "holding": bool(pos.get("holding")), "stalled": bool(pos.get("stalled")),
                   "stops_away": a.get("stops_away")}
            if a.get("eta_lo_ts") is not None:
                row["eta_lo_ts"] = float(a["eta_lo_ts"])
            if a.get("eta_hi_ts") is not None:
                row["eta_hi_ts"] = float(a["eta_hi_ts"])
            if a.get("client_eta_ts") is not None:
                row["client_eta_ts"] = float(a["client_eta_ts"])
            rows.append(row)
    return rows


def evaluate_projections(projections: pd.DataFrame, arrivals: pd.DataFrame) -> pd.DataFrame:
    """Join projections to the observed arrival of the same train at the same platform; errors are prediction − actual.

    Matches each forecast to the closest arrival of ``(trip_id, stop_id)`` within
    ``[made_ts - 120, feed_eta_ts + 7200]`` so recurring daily ``trip_id`` values never collide across days.
    """
    if projections is None or projections.empty or arrivals is None or arrivals.empty:
        return pd.DataFrame(columns=FORECAST_EVAL_COLUMNS)
    extra_cols = [c for c in OPTIONAL_PROJECTION_COLUMNS if c in projections.columns]
    proj = projections.reindex(columns=PROJECTION_COLUMNS + extra_cols).copy()
    proj["_proj_idx"] = np.arange(len(proj), dtype=np.int64)
    obs = arrivals[["trip_id", "stop_id", "arrival_ts"]].dropna().copy()
    obs["arrival_ts"] = pd.to_numeric(obs["arrival_ts"], errors="coerce")
    obs = obs.dropna(subset=["arrival_ts"]).drop_duplicates(["trip_id", "stop_id", "arrival_ts"])
    df = proj.merge(obs, on=["trip_id", "stop_id"], how="inner")
    if df.empty:
        return pd.DataFrame(columns=FORECAST_EVAL_COLUMNS)
    # Require arrival to be neither from an earlier visit/dropout nor from a future service day with the same trip_id
    df = df[(df["arrival_ts"] >= df["made_ts"] - 120.0) & (df["arrival_ts"] <= df["feed_eta_ts"] + MAX_ARRIVAL_AFTER_ETA_SEC)]
    if df.empty:
        return pd.DataFrame(columns=FORECAST_EVAL_COLUMNS)
    df["_dist"] = (df["arrival_ts"] - df["feed_eta_ts"]).abs()
    df = df.sort_values(["_proj_idx", "_dist", "arrival_ts"]).drop_duplicates("_proj_idx", keep="first")
    for src in ("feed", "model", "sim"):
        df[f"{src}_err_sec"] = df[f"{src}_eta_ts"] - df["arrival_ts"]
    out_cols = list(FORECAST_EVAL_COLUMNS)
    for c in extra_cols:
        out_cols.append(c)
    if "client_eta_ts" in df.columns:
        df["client_err_sec"] = pd.to_numeric(df["client_eta_ts"], errors="coerce") - df["arrival_ts"]
        out_cols.append("client_err_sec")
    return df.reindex(columns=out_cols).reset_index(drop=True)


def _as_bool(s: pd.Series) -> pd.Series:
    """Safely coerce bool / float64 (Parquet NaN) / int / object columns to bool without TypeError."""
    if pd.api.types.is_bool_dtype(s):
        return s.fillna(False)
    if pd.api.types.is_numeric_dtype(s):
        return s.fillna(0).astype(bool)
    return s.map(lambda v: str(v).strip().lower() in ("1", "true", "t", "yes") if pd.notna(v) else False).astype(bool)


def _score(g: pd.DataFrame, col: str) -> dict:
    if col not in g.columns:
        return {"n": 0, "mae_sec": None, "bias_sec": None, "p90_abs_sec": None}
    v = pd.to_numeric(g[col], errors="coerce").dropna()
    if v.empty:
        return {"n": 0, "mae_sec": None, "bias_sec": None, "p90_abs_sec": None}
    a = v.abs()
    return {"n": int(len(v)), "mae_sec": round(float(a.mean()), 1), "bias_sec": round(float(v.mean()), 1), "p90_abs_sec": round(float(a.quantile(0.9)), 1)}


def _interval_summary(g: pd.DataFrame) -> dict | None:
    if not {"eta_lo_ts", "eta_hi_ts", "arrival_ts"} <= set(g.columns):
        return None
    sub = g[["eta_lo_ts", "eta_hi_ts", "arrival_ts"]].apply(pd.to_numeric, errors="coerce").dropna()
    if sub.empty:
        return None
    arr = sub["arrival_ts"]
    lo, hi = sub["eta_lo_ts"], sub["eta_hi_ts"]
    w = hi - lo
    return {"n": int(len(sub)), "coverage": round(float(((arr >= lo) & (arr <= hi)).mean()), 3),
            "below_lo_share": round(float((arr < lo).mean()), 3), "above_hi_share": round(float((arr > hi).mean()), 3),
            "mean_width_sec": round(float(w.mean()), 1), "median_width_sec": round(float(w.median()), 1)}


def summarize_forecast_eval(df: pd.DataFrame) -> dict:
    """Accuracy by horizon bucket for the feed, the model, the simulation (and optional client model / intervals),
    plus the corroboration check."""
    if df is None or df.empty:
        return {"n": 0, "by_horizon": [], "overall": {}, "corroboration": [], "days": 0}
    df = df.copy()
    if "client_err_sec" not in df.columns and "client_eta_ts" in df.columns and "arrival_ts" in df.columns:
        df["client_err_sec"] = pd.to_numeric(df["client_eta_ts"], errors="coerce") - pd.to_numeric(df["arrival_ts"], errors="coerce")
    has_client = "client_err_sec" in df.columns and df["client_err_sec"].notna().any()
    df["bucket"] = df["horizon_sec"].map(horizon_bucket)
    by_h = []
    bucket_specs = [("<0", None, 0)] + [(f"{lo}-{hi}", lo, None if hi >= 10 ** 8 else hi) for lo, hi in HORIZON_BUCKETS]
    for bkey, lo, hi in bucket_specs:
        g = df[df["bucket"] == bkey]
        if g.empty:
            continue
        row = {"horizon_lo_sec": lo, "horizon_hi_sec": hi, "n": int(len(g)),
               "feed": _score(g, "feed_err_sec"), "model": _score(g, "model_err_sec"), "sim": _score(g, "sim_err_sec")}
        if has_client:
            row["client"] = _score(g, "client_err_sec")
        iv = _interval_summary(g)
        if iv is not None:
            row["interval"] = iv
        by_h.append(row)
    overall: dict = {"feed": _score(df, "feed_err_sec"), "model": _score(df, "model_err_sec"), "sim": _score(df, "sim_err_sec")}
    if has_client:
        overall["client"] = _score(df, "client_err_sec")
    # paired comparison on rows where all three exist
    both = df.dropna(subset=["feed_err_sec", "model_err_sec"])
    overall["model_beats_feed_share"] = round(float((both["model_err_sec"].abs() < both["feed_err_sec"].abs()).mean()), 3) if len(both) else None
    trio = df.dropna(subset=["feed_err_sec", "sim_err_sec"])
    overall["sim_beats_feed_share"] = round(float((trio["sim_err_sec"].abs() < trio["feed_err_sec"].abs()).mean()), 3) if len(trio) else None
    if has_client:
        cf = df.dropna(subset=["feed_err_sec", "client_err_sec"])
        overall["client_beats_feed_share"] = round(float((cf["client_err_sec"].abs() < cf["feed_err_sec"].abs()).mean()), 3) if len(cf) else None
    iv_all = _interval_summary(df)
    if iv_all is not None:
        overall["interval"] = iv_all
    corr = []
    for label, g in df.groupby(df["corroboration"].fillna("no_position")):
        corr.append({"corroboration": label, "n": int(len(g)), "feed_bias_sec": _score(g, "feed_err_sec")["bias_sec"], "feed_mae_sec": _score(g, "feed_err_sec")["mae_sec"],
                     "model_mae_sec": _score(g, "model_err_sec")["mae_sec"], "sim_mae_sec": _score(g, "sim_err_sec")["mae_sec"],
                     "share_arrived_later_than_feed": round(float((g["feed_err_sec"] < -60).mean()), 3)})
    h_flag = _as_bool(df["holding"]) if "holding" in df.columns else pd.Series(False, index=df.index)
    s_flag = _as_bool(df["stalled"]) if "stalled" in df.columns else pd.Series(False, index=df.index)
    held = df[h_flag | s_flag]
    days = int(pd.to_datetime(df["made_ts"], unit="s", utc=True).dt.tz_convert(NY_TZ).dt.date.nunique())
    return {"n": int(len(df)), "days": days, "by_horizon": by_h, "overall": overall, "corroboration": corr,
            "held": {"n": int(len(held)), "feed": _score(held, "feed_err_sec"), "sim": _score(held, "sim_err_sec"),
                     "hold_persists": _score(held.assign(h=held["hold_eta_ts"] - held["arrival_ts"]), "h") if len(held) else None},
            "n_snapshots": int(df["made_ts"].nunique())}
