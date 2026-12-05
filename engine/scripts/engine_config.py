#!/usr/bin/env python3
"""Write ``config/stops_of_interest.json`` for the engine: the stops ``pipeline/targets.json`` resolves to.

    python engine/scripts/engine_config.py --out data/engine-seed/merged

The file goes under ``<out>/config/`` so the seed upload (engine/scripts/seed_r2.sh) carries it to the bucket.
The engine samples ETAs at ``sample_stops`` and derives the ``arrivals/`` and ``dwells/`` subsets from
``stops``; both are the same list, from ``pipeline/lib.py::stops_and_feeds`` (targets, their upstream stops,
terminals and every journey leg's stops). Republish whenever targets.json changes.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mta_delay_insights.sources.gtfs_static import NY_TZ  # noqa: E402
from pipeline import lib  # noqa: E402

DEFAULT_TARGETS = "pipeline/targets.json"


def build(static, targets: dict, targets_path: str = DEFAULT_TARGETS) -> dict:
    stops, _feeds, _resolved = lib.stops_and_feeds(static, targets)
    stops = sorted(stops)
    return {"generated_at": datetime.now(NY_TZ).isoformat(timespec="seconds"), "targets": targets_path,
            "stops": stops, "sample_stops": list(stops)}


def write(out_dir: Path, cfg: dict) -> Path:
    f = Path(out_dir) / "config" / "stops_of_interest.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(cfg, indent=1))
    return f


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True, help="directory laid out like the bucket; the file goes under config/")
    ap.add_argument("--gtfs", default="data/gtfs_subway.zip")
    ap.add_argument("--targets", default=None, help=f"targets.json (default: {DEFAULT_TARGETS})")
    args = ap.parse_args(argv)
    static = lib.load_static(args.gtfs)
    cfg = build(static, lib.load_targets(args.targets), args.targets or DEFAULT_TARGETS)
    f = write(Path(args.out), cfg)
    print(f"{f}: {len(cfg['stops'])} stops of interest from {cfg['targets']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
