"""The R2 mirror (pipeline/mirror.py) against a fake bucket: windows, incremental sync, pruning, coverage, push, and a
site build from the mirror that matches the branch-layout build. Synthetic data only."""
import os

os.environ.setdefault("MOTO_S3_CUSTOM_ENDPOINTS", "https://testaccount.r2.cloudflarestorage.com")   # before moto loads its S3 URLs

import io
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from moto import mock_aws

from mta_delay_insights.sources.gtfs_static import NY_TZ
from pipeline import build_site, mirror
from tests.conftest import START
from tests.test_build_from_data import build_args, make_branch_dir

ENV = {"R2_ACCOUNT_ID": "testaccount", "R2_ACCESS_KEY_ID": "testing", "R2_SECRET_ACCESS_KEY": "testing", "R2_BUCKET": "whichway-lake-test"}


@pytest.fixture
def r2(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("R2_ENDPOINT_URL", raising=False)
    with mock_aws():
        import boto3
        # the bucket exists already (R2 buckets are made in the dashboard); the fake wants a region to create it in
        boto3.client("s3", region_name="us-east-1", endpoint_url=f"https://{ENV['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                     aws_access_key_id="testing", aws_secret_access_key="testing").create_bucket(Bucket=ENV["R2_BUCKET"])
        s3 = mirror.client()
        yield s3, ENV["R2_BUCKET"]


def _gz_csv(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.to_csv(buf, index=False, compression="gzip")
    return buf.getvalue()


def _upload_dir(s3, bucket: str, src: Path, manifest_rows: dict[str, int] | None = None) -> list[str]:
    """Every file of a branch-layout directory under its own key, plus the engine's manifest.json with row counts."""
    keys = []
    for p in sorted(src.rglob("*")):
        if p.is_file() and ".git" not in p.parts:
            key = p.relative_to(src).as_posix()
            s3.put_object(Bucket=bucket, Key=key, Body=p.read_bytes())
            keys.append(key)
    if manifest_rows is not None:
        days = {d: {"arrivals_all": {"rows": n, "written_ts": 0, "final": True, "rewrites": 1, "etag": None}} for d, n in manifest_rows.items()}
        s3.put_object(Bucket=bucket, Key="manifest.json", Body=json.dumps({"days": days}).encode())
        keys.append("manifest.json")
    return keys


def _snapshots(t0: float, feeds=("1234567S", "ace")) -> pd.DataFrame:
    """A poll log: ten polls 30 s apart, a ten-minute hole, five more; two feeds polled at the same instants."""
    ts = [t0 + 30 * i for i in range(10)] + [t0 + 870 + 30 * i for i in range(5)]
    rows = [{"feed": f, "fetched_at": t, "feed_ts": t - 5, "n_trip_updates": 100, "n_vehicles": 90, "n_arrivals_emitted": 3} for t in ts for f in feeds]
    return pd.DataFrame(rows)


# ---- the plan ---------------------------------------------------------------- #
def test_plan_applies_the_windows():
    today = date(2026, 10, 31)
    d = lambda i: (today - timedelta(days=i)).isoformat()
    remote = {f"arrivals_all/{d(i)}.csv.gz": {"etag": f"a{i}", "size": 10} for i in range(0, 50)}
    remote |= {f"snapshots/{d(i)}.csv.gz": {"etag": f"s{i}", "size": 5} for i in (0, 6, 7)}
    remote |= {f"holds/{d(i)}.csv.gz": {"etag": f"h{i}", "size": 5} for i in (29, 30)}
    remote |= {f"arrivals/{d(i)}.csv.gz": {"etag": f"c{i}", "size": 5} for i in (119, 120)}
    remote |= {"context/events.csv.gz": {"etag": "x", "size": 1}, "config/stops_of_interest.json": {"etag": "y", "size": 1}, "gtfs/v1.zip": {"etag": "g", "size": 1},
               "manifest.json": {"etag": "m", "size": 1}, "runs.json": {"etag": "r", "size": 1}, "stations.json": {"etag": "t", "size": 1},
               "reports/631N.json": {"etag": "q", "size": 1}, "arrivals_all/backfill_manifest.json": {"etag": "b", "size": 1}}
    local = {f"arrivals_all/{d(0)}.csv.gz": {"etag": "a0", "size": 10},            # current: kept
             f"arrivals_all/{d(1)}.csv.gz": {"etag": "stale", "size": 10},         # rewritten remotely: fetched again
             f"arrivals_all/{d(2)}.csv.gz": {"etag": "a2", "size": 999},           # same etag, other size: fetched again
             "arrivals_all/2026-09-01.csv.gz": {"etag": "old", "size": 10},        # outside the window: pruned
             "reports/631N.json": {"etag": "q", "size": 1}}                        # not mirrored: pruned
    p = mirror.plan(remote, local, today=today)
    assert p["keep"] == [f"arrivals_all/{d(0)}.csv.gz"]
    assert f"arrivals_all/{d(1)}.csv.gz" in p["download"] and f"arrivals_all/{d(2)}.csv.gz" in p["download"]
    assert f"arrivals_all/{d(44)}.csv.gz" in p["download"] and f"arrivals_all/{d(45)}.csv.gz" not in p["download"], "45 days of arrivals_all"
    assert f"snapshots/{d(6)}.csv.gz" in p["download"] and f"snapshots/{d(7)}.csv.gz" not in p["download"], "7 days of snapshots"
    assert f"holds/{d(29)}.csv.gz" in p["download"] and f"holds/{d(30)}.csv.gz" not in p["download"], "30 days of holds"
    assert f"arrivals/{d(119)}.csv.gz" in p["download"] and f"arrivals/{d(120)}.csv.gz" not in p["download"], "120 days of arrivals"
    for k in ("context/events.csv.gz", "config/stops_of_interest.json", "gtfs/v1.zip", "manifest.json", "runs.json", "stations.json"):
        assert k in p["download"], k
    assert "reports/631N.json" not in p["download"] and "arrivals_all/backfill_manifest.json" not in p["download"]
    assert p["prune"] == ["arrivals_all/2026-09-01.csv.gz", "reports/631N.json"]
    assert p["download"] == sorted(p["download"]), "deterministic order"
    capped = mirror.windows_capped(10)
    assert capped["arrivals_all"] == 10 and capped["snapshots"] == 7 and capped["context"] is None
    assert mirror.key_parts("alerts/2026-10-30.json.gz") == ("alerts", "2026-10-30") and mirror.key_parts("runs.json") == ("runs.json", None)


# ---- sync -------------------------------------------------------------------- #
def test_sync_is_incremental_and_prunes(r2, tmp_path):
    s3, bucket = r2
    today = date(2026, 10, 31)
    src = tmp_path / "src"
    for i in range(3):
        day = (today - timedelta(days=i)).isoformat()
        (src / "arrivals_all").mkdir(parents=True, exist_ok=True)
        (src / "arrivals_all" / f"{day}.csv.gz").write_bytes(_gz_csv(pd.DataFrame({"trip_key": [f"t{i}"], "stop_id": ["631N"], "arrival_ts": [1.0]})))
    (src / "arrivals_all" / "2026-09-01.csv.gz").write_bytes(_gz_csv(pd.DataFrame({"trip_key": ["old"]})))     # beyond 45 days
    (src / "context").mkdir(); (src / "context" / "events.csv.gz").write_bytes(_gz_csv(pd.DataFrame({"a": [1]})))
    (src / "runs.json").write_text("[]")
    (src / "reports").mkdir(); (src / "reports" / "631N.json").write_text("{}")
    _upload_dir(s3, bucket, src, manifest_rows={today.isoformat(): 61_000, (today - timedelta(days=1)).isoformat(): 59_000})
    dest = tmp_path / "mirror"
    out = mirror.sync(dest, s3, bucket, today=today)
    assert out["downloaded"] == 6 and out["kept"] == 0 and out["errors"] == {}, out
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file() and p.name != mirror.MANIFEST) == [
        f"arrivals_all/{(today - timedelta(days=2)).isoformat()}.csv.gz", f"arrivals_all/{(today - timedelta(days=1)).isoformat()}.csv.gz",
        f"arrivals_all/{today.isoformat()}.csv.gz", "context/events.csv.gz", "manifest.json", "runs.json"]
    m = mirror.load_manifest(dest)
    assert m["files"][f"arrivals_all/{today.isoformat()}.csv.gz"]["rows"] == 61_000 and m["files"]["runs.json"]["rows"] is None
    assert all(v["etag"] and v["size"] > 0 and v["at"] > 0 for v in m["files"].values())
    # nothing changed: nothing fetched
    out = mirror.sync(dest, s3, bucket, today=today)
    assert out["downloaded"] == 0 and out["kept"] == 6
    # pushing back what sync brought down, untouched, uploads nothing (the build pushes whole prefixes)
    assert mirror.push(dest, prefixes=["arrivals_all/", "context/"], keys=["runs.json"], s3=s3, bucket=bucket)["pushed"] == []
    # today's file rewritten by the engine (a new ETag): fetched again, whole
    newer = _gz_csv(pd.DataFrame({"trip_key": ["t0", "t9"], "stop_id": ["631N", "629N"], "arrival_ts": [1.0, 2.0]}))
    s3.put_object(Bucket=bucket, Key=f"arrivals_all/{today.isoformat()}.csv.gz", Body=newer)
    (dest / "runs.json").unlink()                                                    # a file lost locally comes back too
    out = mirror.sync(dest, s3, bucket, today=today)
    assert out["downloaded"] == 2 and out["kept"] == 4
    assert (dest / "arrivals_all" / f"{today.isoformat()}.csv.gz").read_bytes() == newer and (dest / "runs.json").exists()
    assert not list(dest.rglob("*.tmp-*")), "no temporary files left behind"
    # two months on, every day file is outside its window: listed as prunable, deleted only with --prune
    later = today + timedelta(days=60)
    out = mirror.sync(dest, s3, bucket, today=later)
    assert out["prunable"] == 3 and out["pruned"] == 0 and (dest / "arrivals_all" / f"{today.isoformat()}.csv.gz").exists()
    out = mirror.sync(dest, s3, bucket, today=later, prune=True)
    assert out["pruned"] == 3 and not list((dest / "arrivals_all").glob("*.csv.gz"))
    assert not any(k.startswith("arrivals_all/") for k in mirror.load_manifest(dest)["files"])
    # a partial sync (one prefix) never prunes what it did not look at
    out = mirror.sync(dest, s3, bucket, today=today, prefixes=["arrivals_all"])
    assert out["downloaded"] == 3 and out["prunable"] == 0 and (dest / "context" / "events.csv.gz").exists()
    # --days caps the windows
    out = mirror.sync(dest, s3, bucket, today=today, days=1, prune=True)
    assert sorted(p.name for p in (dest / "arrivals_all").glob("*.csv.gz")) == [f"{today.isoformat()}.csv.gz"]


# ---- coverage ---------------------------------------------------------------- #
def test_coverage_days_and_intervals(tmp_path):
    dest = tmp_path / "mirror"
    (dest / "arrivals_all").mkdir(parents=True)
    three = _gz_csv(pd.DataFrame({"trip_key": ["a", "b", "c"], "stop_id": ["631N"] * 3, "arrival_ts": [1.0, 2.0, 3.0]}))
    (dest / "arrivals_all" / "2026-10-29.csv.gz").write_bytes(three)      # the manifest says it is full
    (dest / "arrivals_all" / "2026-10-30.csv.gz").write_bytes(three)      # no manifest entry: counted from the file
    (dest / "arrivals_all" / "2026-10-31.csv.gz").write_bytes(three)      # the manifest says it is a stub
    m = mirror.load_manifest(dest)
    m["files"] = {"arrivals_all/2026-10-29.csv.gz": {"etag": "x", "size": 1, "rows": 240_000, "at": 0},
                  "arrivals_all/2026-10-31.csv.gz": {"etag": "y", "size": 1, "rows": 1, "at": 0}}
    mirror.save_manifest(dest, m)
    assert mirror.coverage_days(dest) == ["2026-10-29"]
    assert mirror.coverage_days(dest, min_rows=3) == ["2026-10-29", "2026-10-30"], "the file's own count when the manifest has none"
    assert mirror.coverage_days(dest, min_rows=4) == ["2026-10-29"]
    t0 = datetime(2026, 10, 30, 8, 0, tzinfo=NY_TZ).timestamp()
    (dest / "snapshots").mkdir()
    (dest / "snapshots" / "2026-10-30.csv.gz").write_bytes(_gz_csv(_snapshots(t0)))
    (dest / "snapshots" / "2026-10-23.csv.gz").write_bytes(_gz_csv(_snapshots(t0 - 7 * 86400)))
    iv = mirror.coverage_intervals(dest, days=7)
    assert iv == [(t0 - 7 * 86400, t0 - 7 * 86400 + 270), (t0 - 7 * 86400 + 870, t0 - 7 * 86400 + 990), (t0, t0 + 270), (t0 + 870, t0 + 990)]
    assert mirror.coverage_intervals(dest, days=1) == [(t0, t0 + 270), (t0 + 870, t0 + 990)]
    assert mirror.coverage_intervals(dest, days=1, max_gap_sec=700) == [(t0, t0 + 990)], "a larger gap allowance joins the halves"
    assert mirror.merge_intervals([(0, 10), (5, 20), (30, 40), (40, 45)]) == [(0.0, 20.0), (30.0, 45.0)]
    cov = mirror.build_coverage(dest, snapshot_days=7)
    day = datetime(2026, 10, 29, tzinfo=NY_TZ).timestamp()
    assert (day, day + 86400) in cov and (t0, t0 + 270) in cov and cov == mirror.merge_intervals(cov)
    assert mirror.coverage_intervals(tmp_path / "nothing") == [] and mirror.coverage_days(tmp_path / "nothing") == []


# ---- push and pull ----------------------------------------------------------- #
def test_push_uploads_changed_files_only(r2, tmp_path):
    s3, bucket = r2
    src = tmp_path / "mirror"
    (src / "context").mkdir(parents=True)
    (src / "context" / "events.csv.gz").write_bytes(_gz_csv(pd.DataFrame({"a": [1]})))
    (src / "context" / "weather_daily.csv.gz").write_bytes(_gz_csv(pd.DataFrame({"b": [2]})))
    (src / "runs.json").write_text(json.dumps([{"ts": 1.0, "kind": "context"}], indent=0))
    out = mirror.push(src, prefixes=["context/"], keys=["runs.json"], s3=s3, bucket=bucket)
    assert sorted(out["pushed"]) == ["context/events.csv.gz", "context/weather_daily.csv.gz", "runs.json"] and out["errors"] == {}
    assert s3.get_object(Bucket=bucket, Key="runs.json")["Body"].read() == (src / "runs.json").read_bytes()
    assert s3.get_object(Bucket=bucket, Key="context/events.csv.gz")["ContentType"] == "application/gzip"
    out = mirror.push(src, prefixes=["context/"], keys=["runs.json"], s3=s3, bucket=bucket)
    assert out["pushed"] == [] and len(out["skipped"]) == 3, "unchanged files are not uploaded again"
    (src / "runs.json").write_text(json.dumps([{"ts": 1.0, "kind": "context"}, {"ts": 2.0, "kind": "context"}], indent=0))
    out = mirror.push(src, prefixes=["context/"], keys=["runs.json"], s3=s3, bucket=bucket)
    assert out["pushed"] == ["runs.json"] and len(out["skipped"]) == 2
    assert mirror.push(src, keys=["runs.json"], s3=s3, bucket=bucket, force=True)["pushed"] == ["runs.json"]
    m = mirror.load_manifest(src)
    assert set(m["pushed"]) == {"context/events.csv.gz", "context/weather_daily.csv.gz", "runs.json"} and all(v["sha256"] for v in m["pushed"].values())
    # what we uploaded is what the bucket holds: a sync afterwards fetches nothing
    out = mirror.sync(src, s3, bucket, today=date(2026, 10, 31))
    assert out["downloaded"] == 0 and out["kept"] == 3
    # a remote prefix (the GTFS versions go under gtfs/)
    (src / "v1.zip").write_bytes(b"PK-not-really")
    out = mirror.push(src, keys=["v1.zip"], remote_prefix="gtfs/", s3=s3, bucket=bucket)
    assert out["pushed"] == ["gtfs/v1.zip"] and s3.head_object(Bucket=bucket, Key="gtfs/v1.zip")["ContentLength"] == 13
    assert "gtfs/v1.zip" in mirror.load_manifest(src)["pushed"]
    # pull one object (the nightly catalog before a build)
    s3.put_object(Bucket=bucket, Key="stations.json", Body=b'{"stops": []}')
    p = mirror.pull(tmp_path / "m2", "stations.json", s3, bucket)
    assert p == tmp_path / "m2" / "stations.json" and p.read_text() == '{"stops": []}' and "stations.json" in mirror.load_manifest(tmp_path / "m2")["files"]
    with pytest.raises(Exception):
        mirror.pull(tmp_path / "m2", "missing.json", s3, bucket)
    st = mirror.status(src, s3, bucket)
    assert st["remote"]["tables"]["context"]["objects"] == 2 and st["remote"]["tables"]["gtfs"]["objects"] == 1 and st["local"]["files"] >= 3


# ---- a build from the mirror ------------------------------------------------- #
def test_build_from_mirror_matches_branch_build(static, mini_gtfs_dir, tmp_path, r2):
    """The branch layout uploaded to the bucket (as the engine's compactor writes it, with its manifest's row counts),
    mirrored, and built: the grand-central-n report counts the same arrivals as the build from the branch directory,
    with the coverage now taken from the mirror (full days from the manifest, polls from the snapshot log)."""
    s3, bucket = r2
    branch, targets_path, days = make_branch_dir(static, tmp_path / "branch")
    t0 = datetime.combine(START + timedelta(days=6), datetime.min.time(), NY_TZ).timestamp()
    (branch / "snapshots").mkdir()
    (branch / "snapshots" / (START + timedelta(days=6)).isoformat()).with_suffix(".csv.gz").write_bytes(_gz_csv(_snapshots(t0)))
    _upload_dir(s3, bucket, branch, manifest_rows={d: 70_000 for d in days})
    today = START + timedelta(days=10)
    mdir = tmp_path / "mirror"
    out = mirror.sync(mdir, s3, bucket, today=today)
    assert out["errors"] == {} and (mdir / mirror.MANIFEST).exists() and not (mdir / "arrivals_all" / "backfill_manifest.json").exists()
    assert mirror.coverage_days(mdir) == days
    now = datetime.combine(today, datetime.min.time(), NY_TZ)
    from_branch = build_site.build_from_data(build_args(branch, targets_path, mini_gtfs_dir, tmp_path / "s_branch", skip_learned=True, now=now))
    from_mirror = build_site.build_from_data(build_args(mdir, targets_path, mini_gtfs_dir, tmp_path / "s_mirror", skip_learned=True, now=now))
    rb = json.loads((tmp_path / "s_branch" / "data" / "reports" / "grand-central-n.json").read_text())
    rm = json.loads((tmp_path / "s_mirror" / "data" / "reports" / "grand-central-n.json").read_text())
    assert rb["status"] == rm["status"] == "ok" and rb["arrival_count"] == rm["arrival_count"] > 1000
    assert from_branch["targets"][0]["arrival_count"] == from_mirror["targets"][0]["arrival_count"]
    sb = json.loads((tmp_path / "s_branch" / "data" / "status.json").read_text())
    sm = json.loads((tmp_path / "s_mirror" / "data" / "status.json").read_text())
    assert sm["datasets"]["coverage_source"] == "mirror" and sb["datasets"]["coverage_source"] == "backfill"
    assert sm["datasets"]["backfill_days"] == len(days) == sb["datasets"]["backfill_days"]
    # six consecutive full days merge into one interval that the poll log's first stretch abuts; its second stands alone
    assert sm["datasets"]["coverage_intervals"] == len(mirror.build_coverage(mdir)) == 2
    assert sm["arrivals_total"] == sb["arrivals_total"] and sm["datasets"]["network_arrivals"] == sb["datasets"]["network_arrivals"]


def test_runs_json_push_keeps_records_the_engine_wrote_meanwhile(r2, tmp_path):
    """Two writers append to runs.json (the engine's compactor hourly, the Action's steps): a push merges with the
    bucket's copy instead of overwriting a record written after our sync."""
    s3, bucket = r2
    s3.put_object(Bucket=bucket, Key="runs.json", Body=json.dumps([{"ts": 10.0, "kind": "collect", "source": "engine"}]).encode())
    src = tmp_path / "mirror"
    mirror.sync(src, s3, bucket, today=date(2026, 10, 31))
    # the engine compacts again while the Action runs
    s3.put_object(Bucket=bucket, Key="runs.json", Body=json.dumps([{"ts": 10.0, "kind": "collect", "source": "engine"},
                                                                   {"ts": 3610.0, "kind": "collect", "source": "engine"}]).encode())
    runs = json.loads((src / "runs.json").read_text())
    runs.append({"ts": 1800.0, "kind": "context"})
    (src / "runs.json").write_text(json.dumps(runs))
    assert mirror.push(src, keys=["runs.json"], s3=s3, bucket=bucket)["pushed"] == ["runs.json"]
    remote = json.loads(s3.get_object(Bucket=bucket, Key="runs.json")["Body"].read())
    assert [(r["ts"], r["kind"]) for r in remote] == [(10.0, "collect"), (1800.0, "context"), (3610.0, "collect")]
    assert mirror.merge_runs([{"ts": i} for i in range(600)], [], keep=500)[0]["ts"] == 100
