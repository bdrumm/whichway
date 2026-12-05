"""The static-GTFS selector (pipeline/gtfs.py): the version whose calendar covers the service date, fetched when the
published file changed, cached by version; the Oct 31 / Nov 1 rollover, the supplemented fallback, the warning
fallback, the index on disk. Two mini feeds with adjacent calendar spans stand in for the MTA's periods."""
import io
import json
import os
import zipfile
from datetime import date
from pathlib import Path

import pytest

from mta_delay_insights import config, synthetic
from mta_delay_insights.sources.gtfs_static import StaticGTFS
from pipeline import gtfs as gtfs_mod


def _zip_with_version(src_dir: Path, feed_version: str) -> bytes:
    """The mini feed as zip bytes with its own feed_version (build_mini_gtfs writes the same one every time)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(src_dir.iterdir()):
            if f.name == "feed_info.txt":
                header, row = f.read_text().splitlines()[:2]
                cols, vals = header.split(","), row.split(",")
                vals[cols.index("feed_version")] = feed_version
                zf.writestr(f.name, header + "\n" + ",".join(vals) + "\n")
            else:
                zf.write(f, f.name)
    return buf.getvalue()


class _Resp:
    def __init__(self, status: int, headers: dict, content: bytes):
        self.status_code, self.headers, self.content = status, headers, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeHTTP:
    """The MTA's S3 bucket: a file per URL with an ETag, 304 on a matching If-None-Match, 404 for what is not there."""

    def __init__(self):
        self.files: dict[str, tuple[bytes, str]] = {}
        self.calls: list[tuple[str, dict]] = []

    def set(self, source: str, data: bytes, etag: str) -> None:
        self.files[config.STATIC_GTFS_URLS[source]] = (data, etag)

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        if url not in self.files:
            return _Resp(404, {}, b"")
        data, etag = self.files[url]
        if (headers or {}).get("If-None-Match") == etag:
            return _Resp(304, {"ETag": etag}, b"")
        return _Resp(200, {"ETag": etag, "Last-Modified": "Sat, 31 Oct 2026 10:00:00 GMT"}, data)


class Offline:
    def get(self, *a, **k):
        raise ConnectionError("no network")


@pytest.fixture(scope="module")
def feeds(tmp_path_factory):
    d = tmp_path_factory.mktemp("gtfs_versions")
    oct_dir = synthetic.build_mini_gtfs(d / "oct", date(2026, 10, 1), date(2026, 10, 31))
    nov_dir = synthetic.build_mini_gtfs(d / "nov", date(2026, 11, 1), date(2026, 11, 30))
    return {"oct": _zip_with_version(oct_dir, "SEP26-2026-10"), "nov": _zip_with_version(nov_dir, "NOV26-2026-11"), "oct_dir": oct_dir}


def test_calendar_span_and_covers(feeds, tmp_path):
    assert StaticGTFS.calendar_span(feeds["oct"]) == (date(2026, 10, 1), date(2026, 10, 31))
    assert StaticGTFS.calendar_span(feeds["oct_dir"]) == (date(2026, 10, 1), date(2026, 10, 31)), "from a directory too"
    z = tmp_path / "nov.zip"; z.write_bytes(feeds["nov"])
    assert StaticGTFS.calendar_span(z) == (date(2026, 11, 1), date(2026, 11, 30))
    st = StaticGTFS.load(feeds["nov"])
    assert st.covers(date(2026, 11, 1)) and st.covers(date(2026, 11, 30)) and not st.covers(date(2026, 10, 31))
    assert gtfs_mod.version_name(feeds["oct"], (date(2026, 10, 1), date(2026, 10, 31))) == "SEP26-2026-10"
    # calendar_dates additions widen the span; feed_info stands in when there is no calendar
    with_dates = {"calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nW,1,1,1,1,1,0,0,20261101,20261130\n",
                  "calendar_dates.txt": "service_id,date,exception_type\nX,20261031,1\nW,20261225,2\n"}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, s in with_dates.items():
            zf.writestr(n, s)
    assert StaticGTFS.calendar_span(buf.getvalue()) == (date(2026, 10, 31), date(2026, 11, 30))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("feed_info.txt", "feed_publisher_name,feed_version,feed_start_date,feed_end_date\nx,v,20260901,20260930\n")
    assert StaticGTFS.calendar_span(buf.getvalue()) == (date(2026, 9, 1), date(2026, 9, 30))


def test_select_prefers_the_latest_fetch_that_covers():
    versions = {"old": {"start": "2026-10-01", "end": "2026-10-31", "fetched_at": 1.0},
                "fix": {"start": "2026-10-01", "end": "2026-10-31", "fetched_at": 2.0},
                "nov": {"start": "2026-11-01", "end": "2026-11-30", "fetched_at": 3.0}}
    assert gtfs_mod.select(versions, date(2026, 10, 31)) == ("fix", None)
    assert gtfs_mod.select(versions, date(2026, 11, 1)) == ("nov", None)
    name, warning = gtfs_mod.select(versions, date(2026, 12, 1))
    assert name == "nov" and "no cached schedule covers 2026-12-01" in warning
    assert gtfs_mod.select({}, date(2026, 12, 1))[0] is None


def test_select_checks_the_calendar_when_it_can(feeds, tmp_path):
    """November's file with a stray calendar row that spans October but runs on no weekday: its span covers Oct 31,
    its calendar has no service that day, so October's version wins although November's was fetched later."""
    stray = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(feeds["nov"])) as src, zipfile.ZipFile(stray, "w", zipfile.ZIP_DEFLATED) as dst:
        for n in src.namelist():
            data = src.read(n)
            if n == "calendar.txt":
                data += b"Stray,0,0,0,0,0,0,0,20261001,20261031\n"
            dst.writestr(n, data)
    assert StaticGTFS.calendar_span(stray.getvalue()) == (date(2026, 10, 1), date(2026, 11, 30))
    assert not StaticGTFS.calendar_covers(stray.getvalue(), date(2026, 10, 31)) and StaticGTFS.calendar_covers(stray.getvalue(), date(2026, 11, 2))
    assert StaticGTFS.calendar_covers(feeds["oct_dir"], date(2026, 10, 31))
    cache = tmp_path / "gtfs"
    http = FakeHTTP()
    http.set("subway", feeds["oct"], '"oct"')
    gtfs_mod.ensure(cache, date(2026, 10, 15), session=http, sources=("subway",))
    http.set("subway", stray.getvalue(), '"stray"')
    sel = gtfs_mod.ensure(cache, date(2026, 10, 31), session=http, sources=("subway",))
    assert sel["version"] == "SEP26-2026-10" and sel["warning"] is None
    assert gtfs_mod.ensure(cache, date(2026, 11, 2), session=http, sources=("subway",))["version"] == "NOV26-2026-11"
    assert gtfs_mod.service_date(gtfs_mod.datetime(2026, 11, 1, 2, 30, tzinfo=gtfs_mod.NY_TZ)) == date(2026, 10, 31), "before 03:00 it is still yesterday's service"
    assert gtfs_mod.service_date(gtfs_mod.datetime(2026, 11, 1, 3, 0, tzinfo=gtfs_mod.NY_TZ)) == date(2026, 11, 1)


def test_rollover_oct31_to_nov1(feeds, tmp_path):
    cache = tmp_path / "gtfs"
    http = FakeHTTP()
    http.set("subway", feeds["oct"], '"oct"')
    sel = gtfs_mod.ensure(cache, date(2026, 10, 15), session=http, sources=("subway",))
    assert sel["version"] == "SEP26-2026-10" and sel["warning"] is None and sel["fetched"] == ["SEP26-2026-10"]
    assert Path(sel["path"]) == cache / "SEP26-2026-10.zip" and Path(sel["path"]).exists()
    # Oct 31: the MTA has published November's file. The build must keep running on October's schedule.
    http.set("subway", feeds["nov"], '"nov"')
    sel = gtfs_mod.ensure(cache, date(2026, 10, 31), session=http, sources=("subway",))
    assert sel["fetched"] == ["NOV26-2026-11"], "the new version is cached"
    assert sel["version"] == "SEP26-2026-10" and sel["warning"] is None, "but not selected while October still runs"
    assert (cache / "NOV26-2026-11.zip").exists() and (cache / "SEP26-2026-10.zip").exists()
    # Nov 1: November's, nothing fetched (304 on the conditional GET)
    sel = gtfs_mod.ensure(cache, date(2026, 11, 1), session=http, sources=("subway",))
    assert sel["version"] == "NOV26-2026-11" and sel["fetched"] == [] and sel["warning"] is None
    assert http.calls[-1][1].get("If-None-Match") == '"nov"' and http.calls[-1][1].get("If-Modified-Since")
    # the index persists across runs; list shows both versions and the selection; status.json carries the record
    idx = json.loads((cache / gtfs_mod.INDEX).read_text())
    assert set(idx["versions"]) == {"SEP26-2026-10", "NOV26-2026-11"} and idx["sources"]["subway"]["etag"] == '"nov"'
    assert idx["selected"]["version"] == "NOV26-2026-11" and idx["versions"]["SEP26-2026-10"]["start"] == "2026-10-01"
    lv = gtfs_mod.list_versions(cache)
    assert [v["version"] for v in lv] == ["SEP26-2026-10", "NOV26-2026-11"] and [v["selected"] for v in lv] == [False, True]
    status = json.loads((cache / gtfs_mod.STATUS).read_text())
    assert status["version"] == "NOV26-2026-11" and status["service_date"] == "2026-11-01" and status["warning"] is None
    # offline afterwards: the cache decides, the failure is recorded
    sel = gtfs_mod.ensure(cache, date(2026, 10, 20), session=Offline(), sources=("subway",))
    assert sel["version"] == "SEP26-2026-10" and "subway" in sel["errors"]
    with pytest.raises(Exception):
        gtfs_mod.ensure(tmp_path / "empty", date(2026, 10, 20), session=Offline(), sources=("subway",))
    # the site build reads the selection beside the chosen file
    from pipeline.build_site import gtfs_selection
    assert gtfs_selection(cache / "SEP26-2026-10.zip")["version"] == "SEP26-2026-10" and gtfs_selection(cache / "NOV26-2026-11.zip") is None
    assert gtfs_selection(None) is None


def test_supplemented_fallback_then_warning(feeds, tmp_path):
    cache = tmp_path / "gtfs"
    http = FakeHTTP()
    http.set("subway", feeds["nov"], '"nov"')
    http.set("subway_supplemented", feeds["oct"], '"sup"')
    sel = gtfs_mod.ensure(cache, date(2026, 10, 31), session=http)
    assert sel["version"] == "SEP26-2026-10" and sel["source"] == "subway_supplemented" and sel["warning"] is None
    assert sorted(sel["fetched"]) == ["NOV26-2026-11", "SEP26-2026-10"]
    sup_url = config.STATIC_GTFS_URLS["subway_supplemented"]
    assert [u for u, _ in http.calls].count(sup_url) == 1
    sel = gtfs_mod.ensure(cache, date(2026, 11, 2), session=http)
    assert sel["version"] == "NOV26-2026-11" and [u for u, _ in http.calls].count(sup_url) == 1, "the supplemented feed is asked for only when needed"
    # nothing covers the date and the supplemented feed is not there either: the newest by start, with a warning
    cache2 = tmp_path / "gtfs2"
    http2 = FakeHTTP()
    http2.set("subway", feeds["nov"], '"nov"')
    sel = gtfs_mod.ensure(cache2, date(2026, 10, 31), session=http2)
    assert sel["version"] == "NOV26-2026-11" and "no cached schedule covers 2026-10-31" in sel["warning"] and "subway_supplemented" in sel["errors"]
    assert json.loads((cache2 / gtfs_mod.STATUS).read_text())["warning"] == sel["warning"]
    # a republished version string over another period keeps both files
    http2.set("subway", _zip_with_version(feeds["oct_dir"], "NOV26-2026-11"), '"re"')
    sel = gtfs_mod.ensure(cache2, date(2026, 10, 31), session=http2, sources=("subway",))
    assert sel["warning"] is None and sel["version"].startswith("NOV26-2026-11_") and len(json.loads((cache2 / gtfs_mod.INDEX).read_text())["versions"]) == 2


def test_link_adopts_the_file_in_use_and_cli_prints_the_path(feeds, tmp_path, monkeypatch, capsys):
    link = tmp_path / "data" / "gtfs_subway.zip"
    link.parent.mkdir()
    link.write_bytes(feeds["oct"])                      # the file a Mac has been building with
    os.utime(link, (1_700_000_000, 1_700_000_000))
    cache = tmp_path / "data" / "gtfs"
    http = FakeHTTP()
    http.set("subway", feeds["nov"], '"nov"')
    sel = gtfs_mod.ensure(cache, date(2026, 10, 31), session=http, sources=("subway",), link=link)
    assert sel["version"] == "SEP26-2026-10" and sel["source"] == "adopted", "the schedule in use joins the cache and still wins for October"
    assert link.is_symlink() and link.resolve() == Path(sel["path"]).resolve()
    assert StaticGTFS.calendar_span(link) == (date(2026, 10, 1), date(2026, 10, 31))
    sel = gtfs_mod.ensure(cache, date(2026, 11, 3), session=http, sources=("subway",), link=link)
    assert link.resolve() == (cache / "NOV26-2026-11.zip").resolve() and sel["fetched"] == []
    # the CLI prints the chosen path alone on stdout (a shell takes it: GTFS=$(python -m pipeline.gtfs ensure ...))
    monkeypatch.setattr(gtfs_mod, "requests", http)
    assert gtfs_mod.main(["ensure", "--cache", str(cache), "--service-date", "2026-10-02", "--no-supplemented"]) == 0
    assert capsys.readouterr().out.strip() == str(cache / "SEP26-2026-10.zip")
    assert gtfs_mod.main(["list", "--cache", str(cache)]) == 0
    assert [v["version"] for v in json.loads(capsys.readouterr().out)] == ["SEP26-2026-10", "NOV26-2026-11"]


def test_gtfs_cache_resolves_multi_pick_and_caches_loads(feeds, tmp_path, monkeypatch):
    cache_dir = tmp_path / "gtfs"
    http = FakeHTTP()
    http.set("subway", feeds["oct"], '"oct"')
    gtfs_mod.ensure(cache_dir, date(2026, 10, 15), session=http, sources=("subway",))
    http.set("subway", feeds["nov"], '"nov"')
    gtfs_mod.ensure(cache_dir, date(2026, 11, 1), session=http, sources=("subway",))

    loads: list[Path] = []
    orig_load = StaticGTFS.load

    def counting_load(src):
        loads.append(Path(src))
        return orig_load(src)

    monkeypatch.setattr(StaticGTFS, "load", classmethod(lambda cls, src: counting_load(src)))

    cache = gtfs_mod.GTFSCache(cache_dir)
    g_oct1 = cache.static_for(date(2026, 10, 10))
    g_oct2 = cache(date(2026, 10, 31))
    assert g_oct1 is g_oct2 and g_oct1.covers(date(2026, 10, 31)) and not g_oct1.covers(date(2026, 11, 1))
    g_nov1 = cache.static_for(date(2026, 11, 1))
    g_nov2 = cache(date(2026, 11, 20))
    assert g_nov1 is g_nov2 and g_nov1 is not g_oct1 and g_nov1.covers(date(2026, 11, 1))
    assert len(loads) == 2 and cache.loaded_count == 2, "each pick zip is loaded only once across multiple days"

    # LRU eviction with max_cached=1
    small = gtfs_mod.GTFSCache(cache_dir, max_cached=1)
    small.static_for(date(2026, 10, 10))
    small.static_for(date(2026, 11, 5))
    assert small.loaded_count == 1

    # Fallback zip when cache_dir is empty or lacks coverage
    fb_path = tmp_path / "fallback_oct.zip"
    fb_path.write_bytes(feeds["oct"])
    empty_cache = gtfs_mod.GTFSCache(tmp_path / "missing_dir", fallback_zip=fb_path)
    assert empty_cache.static_for(date(2026, 10, 15)).covers(date(2026, 10, 15))
    # Also works on an unindexed directory containing raw *.zip files
    raw_dir = tmp_path / "raw_zips"
    raw_dir.mkdir()
    (raw_dir / "a.zip").write_bytes(feeds["oct"])
    (raw_dir / "b.zip").write_bytes(feeds["nov"])
    raw_cache = gtfs_mod.GTFSCache(raw_dir)
    assert raw_cache(date(2026, 10, 20)).covers(date(2026, 10, 20))
    assert raw_cache(date(2026, 11, 10)).covers(date(2026, 11, 10))
