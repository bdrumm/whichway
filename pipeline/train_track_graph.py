"""Train, calibrate, evaluate, and export the production TrackGraphNet MLX model.

CLI usage::

    python -m pipeline.train_track_graph \\
        --lake data/lake --gtfs-cache data/gtfs --features-dir data/lake/features \\
        --out data/models_lake/track_graph --start 2025-12-01 --end 2026-12-03 \\
        --test-from 2026-11-15 --val-days 14 --export-onnx --export-fp16

Enforces strict leak-free 3-way chronological splits (Train -> Val/CQR -> Locked Test)
with >= 4h gap buffers and zero shared ``trip_key`` across boundaries, fits Val-only
horizon-exact additive CQR (``cqr_by_k``), evaluates locked Test with per-horizon ``k``
MAE & coverage + day-clustered block bootstrap 95% CI vs schedule, and exports
``.safetensors``, validated ``.onnx``, compact ``track_graph_fp16.bin``, and
``track_graph.card.json``.
"""
from __future__ import annotations

import argparse
import gc
import json
import logging
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from mta_delay_insights.models.arrival import (
    LiveFeedFusionModel,
    evaluate,
    fit_carry_baseline,
)
from mta_delay_insights.models.context import gtfs_daytype_lookup
from mta_delay_insights.models.features import KEY_COLUMNS, PROFILE_FEATURES
from mta_delay_insights.models.physics import PHYSICS_FEATURES, discover_merge_junctions
from mta_delay_insights.models.track_graph import (
    DEFAULT_MAX_K,
    TRACK_GRAPH_INPUT_FEATURES,
    TrackGraphConfig,
    TrackGraphModel,
    load_fp16_bundle,
    verify_fp16_binary,
)
from mta_delay_insights.sources.gtfs_static import NY_TZ

from . import lib
from . import train_model as tm
from .benchmark import (
    DEFAULT_GAP_SEC,
    day_bootstrap_ci,
    make_chronological_split,
    pinball_loss,
    winkler_score,
)
from .features_duckdb import MultiPickGTFS, build_features_duckdb, load_feature_partitions

log = logging.getLogger("train_track_graph")


def _sample_whole_trips(df: pd.DataFrame, cap: int, hash_key: str = "tg_cap_salt_0001") -> pd.DataFrame:
    if cap <= 0 or len(df) <= cap or "trip_key" not in df.columns:
        return df
    share = cap / float(len(df))
    h = pd.util.hash_pandas_object(df["trip_key"], index=False, hash_key=hash_key).values % 10_000
    return df[h < max(1, int(share * 10_000))].copy()


def train_and_evaluate_track_graph(
    rows: pd.DataFrame,
    *,
    test_start_ts: float | None = None,
    val_start_ts: float | None = None,
    gap_sec: float = DEFAULT_GAP_SEC,
    out_dir: str | Path,
    config: TrackGraphConfig | None = None,
    epochs: int = 12,
    batch_size: int = 512,
    lr: float = 2e-3,
    weight_decay: float = 1e-4,
    patience: int = 4,
    train_cap: int = 0,
    export_onnx: bool = True,
    export_fp16: bool = True,
    merge_junctions: pd.DataFrame | None = None,
    collector_rows: pd.DataFrame | None = None,
    train_fusion: bool = False,
    seed: int = 42,
    n_boot: int = 200,
    data_meta: dict | None = None,
) -> TrackGraphModel:
    """End-to-end Train -> Val/CQR -> Locked Test eval -> Export -> Card writer."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    split = make_chronological_split(
        rows, test_start_ts=test_start_ts, val_start_ts=val_start_ts, gap_sec=gap_sec
    )
    train_df = _sample_whole_trips(split.train, train_cap) if train_cap > 0 else split.train
    val_df = split.val
    test_df = split.test

    if train_df.empty:
        raise ValueError("empty training split after chronological gap filtering")

    has_physics = [c for c in PHYSICS_FEATURES if c in train_df.columns and train_df[c].notna().any()]
    log.info(
        "TrackGraph split: train=%d val=%d test=%d rows (physics cols present: %d/%d)",
        len(train_df), len(val_df), len(test_df), len(has_physics), len(PHYSICS_FEATURES),
    )

    model = TrackGraphModel.train(
        train_df,
        val_df if not val_df.empty else None,
        config=config,
        epochs=epochs,
        batch_size=batch_size,
        lr=lr,
        weight_decay=weight_decay,
        patience=patience,
        calibrate_cqr=True,
        fit_profiles=True,
        merge_junctions=merge_junctions,
        seed=seed,
    )

    # Optional Stage 2 LiveFeedFusionModel on pre-test collector rows
    if train_fusion and collector_rows is not None and not collector_rows.empty:
        pre_coll = collector_rows[collector_rows["t"] < split.test_start_ts - gap_sec]
        if len(pre_coll) >= 50:
            fm = LiveFeedFusionModel.train(pre_coll, model, gap_sec=gap_sec, seed=seed)
            if fm.ready:
                model.fusion_model = fm

    # Locked Test Evaluation (strictly out-of-sample, zero tuning on test!)
    carry = fit_carry_baseline(train_df.sample(min(len(train_df), 1_000_000), random_state=seed)) if len(train_df) else {}
    ev: dict = {"n": 0}
    ci_vs_sched: dict = {}
    if not test_df.empty:
        ev = evaluate(model, test_df, carry=carry)
        pred_te = model.predict(test_df)
        y_te = test_df["delta_sec"].values.astype(float)
        p10 = pred_te["p10"].values.astype(float)
        p50 = pred_te["p50"].values.astype(float)
        p90 = pred_te["p90"].values.astype(float)
        ts_te = test_df["t"].values.astype(float)
        ev["pinball_p10"] = round(pinball_loss(y_te, p10, 0.10), 4)
        ev["pinball_p50"] = round(pinball_loss(y_te, p50, 0.50), 4)
        ev["pinball_p90"] = round(pinball_loss(y_te, p90, 0.90), 4)
        ev["pinball_mean"] = round((ev["pinball_p10"] + ev["pinball_p50"] + ev["pinball_p90"]) / 3.0, 4)
        ev["winkler_80"] = round(winkler_score(y_te, p10, p90, alpha=0.20), 2)
        ev["crossing_rate"] = float(np.mean((p10 > p50) | (p50 > p90)))
        ci_vs_sched = day_bootstrap_ci(y_te, p50, ts_te, incumbent=np.zeros_like(y_te), n_boot=n_boot, seed=seed)
        ev["day_clustered_ci_vs_schedule"] = ci_vs_sched

    # Export artifacts (.safetensors, .meta.json, optional .onnx and track_graph_fp16.bin)
    model.save(out, export_onnx=export_onnx, export_fp16=export_fp16)

    # Parity verification on a held-out sample (exact IEEE FP32 MLX vs NumPy vs FP16)
    parity: dict = {}
    sample_df = test_df.head(min(256, len(test_df))) if not test_df.empty else train_df.head(min(256, len(train_df)))
    if not sample_df.empty:
        p_mx = model.predict(sample_df, exact_fp32=True)
        p_np = model.predict_numpy(sample_df)
        parity["mlx_vs_numpy_max_abs_sec"] = round(
            float(max((p_mx[c] - p_np[c]).abs().max() for c in ("p10", "p50", "p90"))), 6
        )
        if export_fp16 and (out / "track_graph_fp16.bin").exists():
            ok_bin, msg_bin = verify_fp16_binary(out / "track_graph_fp16.bin", out / "track_graph.meta.json")
            m16 = load_fp16_bundle(out)
            p_16 = m16.predict_numpy(sample_df)
            parity["fp16_verified"] = bool(ok_bin)
            parity["fp16_verify_msg"] = msg_bin
            parity["mlx_vs_fp16_max_abs_sec"] = round(
                float(max((p_mx[c] - p_16[c]).abs().max() for c in ("p10", "p50", "p90"))), 5
            )

    exports: dict = {
        "meta_json": "track_graph.meta.json",
        "safetensors": "track_graph.safetensors" if (out / "track_graph.safetensors").exists() else None,
        "onnx": "track_graph.onnx" if (out / "track_graph.onnx").exists() else None,
        "onnx_bytes": (out / "track_graph.onnx").stat().st_size if (out / "track_graph.onnx").exists() else None,
        "fp16_bin": "track_graph_fp16.bin" if (out / "track_graph_fp16.bin").exists() else None,
        "fp16_bytes": (out / "track_graph_fp16.bin").stat().st_size if (out / "track_graph_fp16.bin").exists() else None,
    }

    card = {
        "status": "ok",
        "model_type": "TrackGraphNet",
        "backend": model.backend,
        "device": model.device,
        "trained_at": datetime.now(NY_TZ).isoformat(),
        "train_seconds": model.train_seconds,
        "total_seconds": round(time.time() - t0, 2),
        "n_train": int(len(train_df)),
        "n_val": int(len(val_df)),
        "n_test": int(len(test_df)),
        "n_params": model.n_params,
        "n_physics_features": len(has_physics),
        "val_start_ts": split.val_start_ts,
        "test_start_ts": split.test_start_ts,
        "gap_sec": split.gap_sec,
        "cqr_horizons": len(model.cqr_by_k),
        "evaluation": ev,
        "day_clustered_ci": ci_vs_sched,
        "parity": parity,
        "exports": exports,
        "history": model.history,
    }
    if model.fusion_model is not None and model.fusion_model.ready:
        card["fusion_model"] = model.fusion_model.card
    if data_meta:
        card["data"] = data_meta

    model.card = card
    (out / "track_graph.card.json").write_text(json.dumps(card, default=str, indent=1), encoding="utf-8")
    log.info(
        "TrackGraphNet done: mae=%.2fs (sched=%.2fs) cov=%.3f cross=%.4f fp16=%sB -> %s",
        ev.get("mae_model", float("nan")),
        ev.get("mae_schedule", float("nan")),
        ev.get("coverage_p10_p90", float("nan")),
        ev.get("crossing_rate", float("nan")),
        exports.get("fp16_bytes"),
        out,
    )
    return model


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Train TrackGraphNet on Apple MLX GPU with ONNX & FP16 export.")
    ap.add_argument("--lake", default="data/lake", help="local Parquet lake directory")
    ap.add_argument("--gtfs", default="data/gtfs_subway.zip", help="fallback single-pick GTFS zip")
    ap.add_argument("--gtfs-cache", default="data/gtfs", help="multi-pick GTFS cache directory")
    ap.add_argument("--features-dir", default="data/lake/features", help="prebuilt DuckDB Parquet feature partitions")
    ap.add_argument("--collector-features-dir", default=None, help="optional prebuilt collector features for Stage 2 fusion")
    ap.add_argument("--out", default="data/models_lake/track_graph", help="output directory for model, exports, and card")
    ap.add_argument("--start", default=None, help="first day YYYY-MM-DD")
    ap.add_argument("--end", default=None, help="last day YYYY-MM-DD")
    ap.add_argument("--test-from", default=None, help="first locked test day YYYY-MM-DD (default: last 20%%)")
    ap.add_argument("--val-days", type=int, default=14, help="chronological Val/CQR days immediately before --test-from")
    ap.add_argument("--gap-hours", type=float, default=4.0, help="leak-free gap buffer (hours) between splits")
    ap.add_argument("--max-k", type=int, default=DEFAULT_MAX_K)
    ap.add_argument("--d-model", type=int, default=128)
    ap.add_argument("--n-attn-layers", type=int, default=2)
    ap.add_argument("--n-heads", type=int, default=4)
    ap.add_argument("--dropout", type=float, default=0.1)
    ap.add_argument("--dtype", choices=("float32", "bfloat16"), default="float32")
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--batch-size", type=int, default=512)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--weight-decay", type=float, default=1e-4)
    ap.add_argument("--patience", type=int, default=4)
    ap.add_argument("--train-cap", type=int, default=0, help="optional max training rows (0 = all)")
    ap.add_argument("--sample", type=float, default=1.0, help="trip sampling rate when building features on the fly")
    ap.add_argument("--export-onnx", action="store_true", help="export validated track_graph.onnx (opset 17)")
    ap.add_argument("--export-fp16", action="store_true", help="export compact track_graph_fp16.bin + meta.json")
    ap.add_argument("--fusion", action="store_true", help="also fit Stage 2 LiveFeedFusionModel on collector rows")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    from mta_delay_insights.lake import Lake

    lake_path = Path(args.lake)
    lake = Lake(lake_path) if lake_path.exists() else None
    feat_dir = Path(args.features_dir) if args.features_dir else None

    avail_days: list[date] = []
    if feat_dir is not None and feat_dir.exists():
        for p in sorted(feat_dir.glob("day=*/rows.parquet")):
            try:
                avail_days.append(date.fromisoformat(p.parent.name[4:]))
            except ValueError:
                continue
    if not avail_days and lake is not None:
        avail_days = lake.days("arrivals")
    if not avail_days:
        log.error("no feature partitions or lake arrivals found")
        return 2

    first = date.fromisoformat(args.start) if args.start else avail_days[0]
    last = date.fromisoformat(args.end) if args.end else avail_days[-1]
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    test_from = date.fromisoformat(args.test_from) if args.test_from else days[max(1, int(len(days) * 0.8))]
    test_start_ts = tm._day_bounds(test_from)[0]
    val_from = test_from - timedelta(days=max(1, args.val_days)) if args.val_days and args.val_days > 0 else None
    val_start_ts = tm._day_bounds(val_from)[0] if (val_from is not None and val_from > first) else None
    gap_sec = max(0.0, float(args.gap_hours) * 3600.0)

    if feat_dir is not None and feat_dir.exists() and list(feat_dir.glob("day=*/rows.parquet")):
        import pyarrow.parquet as pq
        want_cols = set(KEY_COLUMNS) | set(TRACK_GRAPH_INPUT_FEATURES) | set(PROFILE_FEATURES) | {
            "hour", "daytype", "delta_sec", "sched_d", "t_d", "feed_excess",
        }
        val_or_test = val_from or test_from
        frames = []
        for p in sorted(feat_dir.glob("day=*/rows.parquet")):
            try:
                d_part = date.fromisoformat(p.parent.name[4:])
            except ValueError:
                continue
            if d_part < first or d_part > last:
                continue
            avail = set(pq.read_schema(p).names)
            cols = [c for c in sorted(want_cols) if c in avail]
            df_d = pd.read_parquet(p, columns=cols)
            if args.sample < 1.0 and d_part < val_or_test and len(df_d) and "trip_key" in df_d.columns:
                h = pd.util.hash_pandas_object(df_d["trip_key"], index=False, hash_key="tg_trn_salt_0001").values % 10_000
                df_d = df_d[h < max(1, int(args.sample * 10_000))]
            if len(df_d):
                frames.append(df_d)
        rows = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        del frames
        gc.collect()
        log.info("loaded %d feature rows from %s (%s..%s, train_sample=%.2f)", len(rows), feat_dir, first, last, args.sample)
    else:
        gtfs_cache_dir = Path(args.gtfs_cache) if args.gtfs_cache and Path(args.gtfs_cache).exists() else None
        static_provider = (
            MultiPickGTFS(gtfs_cache_dir, fallback_zip=args.gtfs) if gtfs_cache_dir else lib.load_static(args.gtfs)
        )
        ctx_frames = tm.load_frames(lake_path, None, first, last, lake=lake, split_ts=test_start_ts)
        fc = tm.feature_context(ctx_frames, calendar_daytype=gtfs_daytype_lookup(static_provider))
        frames = []
        for d in days:
            arr = lake.arrivals(d) if lake is not None else pd.DataFrame()
            if arr is None or arr.empty:
                continue
            dw = lake.dwells(d - timedelta(days=1), d) if lake is not None else None
            r = build_features_duckdb(
                arr, static_provider, ctx=fc, k_set=tuple(range(1, args.max_k + 1)),
                filter_phantoms=True, physics=True, stations=lake_path, dwells_df=dw,
            )
            lo, hi = tm._day_bounds(d)
            r = r[(r["t"] >= lo) & (r["t"] < hi)]
            if args.sample < 1.0 and len(r):
                h = pd.util.hash_pandas_object(r["trip_key"], index=False).values % 10_000
                r = r[h < int(args.sample * 10_000)]
            if len(r):
                frames.append(r)
        rows = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    if rows.empty:
        log.error("no feature rows loaded for %s..%s", first, last)
        return 2

    # Auto-discover merge junctions from training-span lake arrivals if available
    mj_df: pd.DataFrame | None = None
    if lake is not None:
        mj_days = [d for d in lake.days("arrivals") if first <= d < (val_from or test_from)][-7:]
        mj_parts = []
        for d in mj_days:
            a_d = lake.arrivals(d)
            if a_d is not None and not a_d.empty and "actual_track" in a_d.columns:
                mj_parts.append(a_d[["trip_key", "route_id", "stop_id", "actual_track", "arrival_ts"] + (["confidence"] if "confidence" in a_d.columns else [])])
        if mj_parts:
            mj_df = discover_merge_junctions(pd.concat(mj_parts, ignore_index=True))
            log.info("discovered %d merge junction branch edges from %d train days", len(mj_df), len(mj_days))

    coll_rows = None
    if args.fusion and args.collector_features_dir and Path(args.collector_features_dir).exists():
        import pyarrow.parquet as pq
        want_c = set(KEY_COLUMNS) | set(TRACK_GRAPH_INPUT_FEATURES) | set(PROFILE_FEATURES) | {
            "hour", "daytype", "delta_sec", "sched_d", "t_d", "feed_excess", "route_code",
        }
        c_frames = []
        for p in sorted(Path(args.collector_features_dir).glob("day=*/rows.parquet")):
            try:
                d_c = date.fromisoformat(p.parent.name[4:])
            except ValueError:
                continue
            if d_c < first or d_c > last:
                continue
            avail = set(pq.read_schema(p).names)
            cols = [c for c in sorted(want_c) if c in avail]
            df_c = pd.read_parquet(p, columns=cols)
            if "feed_excess" in df_c.columns:
                df_c = df_c[df_c["feed_excess"].notna()]
            if len(df_c):
                c_frames.append(df_c)
        if c_frames:
            coll_rows = pd.concat(c_frames, ignore_index=True)
            del c_frames
            if len(coll_rows) > 3_000_000 and "trip_key" in coll_rows.columns:
                coll_rows = _sample_whole_trips(coll_rows, 3_000_000)
            gc.collect()
            log.info("loaded %d collector rows with feed_excess for Stage 2 fusion", len(coll_rows))

    cfg = TrackGraphConfig(
        max_k=int(args.max_k),
        d_model=int(args.d_model),
        n_attn_layers=int(args.n_attn_layers),
        n_heads=int(args.n_heads),
        dropout=float(args.dropout),
        dtype=args.dtype,
    )
    data_meta = {
        "start": first.isoformat(),
        "end": last.isoformat(),
        "val_from": val_from.isoformat() if val_from else None,
        "test_from": test_from.isoformat(),
        "n_rows_total": int(len(rows)),
    }
    train_and_evaluate_track_graph(
        rows,
        test_start_ts=test_start_ts,
        val_start_ts=val_start_ts,
        gap_sec=gap_sec,
        out_dir=args.out,
        config=cfg,
        epochs=args.epochs,
        batch_size=args.batch_size,
        lr=args.lr,
        weight_decay=args.weight_decay,
        patience=args.patience,
        train_cap=args.train_cap,
        export_onnx=args.export_onnx,
        export_fp16=args.export_fp16,
        merge_junctions=mj_df,
        collector_rows=coll_rows,
        train_fusion=args.fusion,
        seed=args.seed,
        data_meta=data_meta,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
