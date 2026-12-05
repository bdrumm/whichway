"""The map app's geometry and schedule-position fallback (site/map/geo.js, site/map/engine.js)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = """
import { buildLine } from "%(geo)s";
import { scheduledTrains, cumRun, routeHealth } from "%(engine)s";
// an L-shaped line: three stops north along a street, then two east; the shape bends at the corner
const geo = { coords: [[40.70, -74.00], [40.71, -74.00], [40.72, -74.00], [40.72, -73.99], [40.72, -73.98]],
  shape: [[40.72, -73.98], [40.72, -73.99], [40.72, -74.00], [40.715, -74.00], [40.70, -74.00]] };   // exported the other way round
const L = buildLine(geo);
const line = { stops: ["A", "B", "C", "D", "E"], names: ["a", "b", "c", "d", "e"], run_sec: [60, 60, 120, 120] };
const cum = cumRun(line);
const now = 10000;
// one trip reaching the last stop 180 s from now: 180 s of running left puts it a quarter of the way from c to d... (c->d is 120 s, d->e 120 s)
const trains = scheduledTrains(line, [["t1", 4, now + 180], ["t2", 4, now - 10], ["t3", 4, now + 9999]], cum, now);
const health = routeHealth({ lines: { X_N: { key: "X_N", route: "X", mode: "live" } }, trains: [{ route: "X", dir: "N", late: 400, position: { holding: true, stalled: false } }, { route: "X", dir: "N", late: 30, position: null }], events: [], alerts: [] });
console.log(JSON.stringify({ n: L.n, at0: L.at(0), at2: L.at(2), at15: L.at(1.5), at25: L.at(2.5), between: L.between(1, 3), trains, health: health.get("X") }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_geometry_and_scheduled_positions(tmp_path):
    h = tmp_path / "h.mjs"
    h.write_text(HARNESS % {"geo": (ROOT / "site/map/geo.js").as_uri(), "engine": (ROOT / "site/map/engine.js").as_uri()})
    out = json.loads(subprocess.run(["node", str(h)], capture_output=True, text=True, check=True).stdout)
    assert out["n"] == 5
    assert out["at0"] == pytest.approx([-74.00, 40.70])
    assert out["at2"] == pytest.approx([-74.00, 40.72], abs=1e-6)          # the corner stop sits on the shape
    assert out["at15"] == pytest.approx([-74.00, 40.715], abs=1e-4)        # halfway between b and c, on the street
    assert out["at25"] == pytest.approx([-73.995, 40.72], abs=1e-4)        # halfway between c and d, along the cross street
    b = out["between"]
    assert b[0] == pytest.approx([-74.00, 40.71], abs=1e-6) and b[-1] == pytest.approx([-73.99, 40.72], abs=1e-6)
    assert [-74.00, 40.72] in [[round(x, 6) for x in p] for p in b]          # the track bends through the corner
    trains = {t["trip_id"]: t for t in out["trains"]}
    assert set(trains) == {"t1"}                                            # finished and not-yet-started trips are not drawn
    assert trains["t1"]["idx"] == pytest.approx(2.5)                        # 180 s left: halfway from c to d
    assert [p[0] for p in trains["t1"]["points"]] == [3, 4]
    assert trains["t1"]["points"][-1][1] == 10180
    hx = out["health"]
    assert hx["trains"] == 2 and hx["holding"] == 1 and hx["status"] in ("degraded", "disrupted")


GAPS_HARNESS = """
import { cumRun, serviceGaps, schedGapAt } from "%(engine)s";
const line = { stops: ["A", "B", "C", "D", "E", "F"], names: ["a", "b", "c", "d", "e", "f"], run_sec: [120, 120, 120, 120, 120] };
const cum = cumRun(line), now = 100000;
// trips reaching the last stop every `hw` seconds around now: [stem, last idx, ts at the last stop]
const timetable = hw => Array.from({ length: 40 }, (_, k) => [`t${k}`, 5, now - 10 * hw + k * hw]);
const tr = (id, pts) => ({ trip_id: id, points: pts.map(([i, dt]) => [i, now + dt]) });
// x is 8 min behind w at d: on schedule. y is 25 min behind x at d: two trains of the 8-min timetable are missing
const trains = [tr("w", [[4, 60], [5, 180]]), tr("x", [[3, 100], [4, 540], [5, 660]]), tr("y", [[2, 0], [3, 1600], [4, 2040]])];
const peak = serviceGaps(line, timetable(480), cum, trains);
// the same trains against a 20-min midday timetable: a 25-min wait is not a gap
const midday = serviceGaps(line, timetable(1200), cum, trains);
// a train that has not left the terminal area is not compared
const atOrigin = serviceGaps(line, timetable(480), cum, [trains[0], tr("z", [[1, 0], [4, 3000]])]);
console.log(JSON.stringify({ peak: peak.map(g => ({ ahead: g.ahead.trip_id, behind: g.behind.trip_id, stop: g.stop_idx, wait: g.wait, hw: g.hw, missing: g.missing, severity: g.severity })),
  midday: midday.length, atOrigin: atOrigin.length, sg: schedGapAt(cum, timetable(600), 3, now, now + 1200) }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_service_gaps_follow_the_timetable_at_the_stop(tmp_path):
    h = tmp_path / "g.mjs"
    h.write_text(GAPS_HARNESS % {"engine": (ROOT / "site/map/engine.js").as_uri()})
    out = json.loads(subprocess.run(["node", str(h)], capture_output=True, text=True, check=True).stdout)
    assert out["peak"] == [{"ahead": "x", "behind": "y", "stop": 3, "wait": 1500, "hw": pytest.approx(480, rel=0.15), "missing": 3, "severity": "medium"}]
    assert out["midday"] == 0
    assert out["atOrigin"] == 0
    assert out["sg"]["longest"] == 600 and out["sg"]["hw"] == pytest.approx(600, rel=0.1)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_atlas_app_js_wires_predict_board_and_null_guards():
    app_src = (ROOT / "site/map/app.js").read_text()
    # Syntax-check app.js as an ES module with node --check
    r = subprocess.run(["node", "--check", str(ROOT / "site/map/app.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    # predictBoard wired into stationBoard, lineDetail stringline, and renderRoute
    assert "predictBoard" in app_src and "function predictedBoard(" in app_src
    assert "headway_cv_peak != null" in app_src and "headway_cv_offpeak != null" in app_src
    assert "lm.mae_feed != null" in app_src and "lm.mae_model != null" in app_src


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_web_and_atlas_ux_quick_wins():
    for js_rel in ("site/app.js", "site/charts.js", "site/rt-client.js", "site/map/app.js"):
        r = subprocess.run(["node", "--check", str(ROOT / js_rel)], capture_output=True, text=True)
        assert r.returncode == 0, f"{js_rel}: {r.stderr}"

    index_html = (ROOT / "site/index.html").read_text()
    map_html = (ROOT / "site/map/index.html").read_text()
    site_app = (ROOT / "site/app.js").read_text()
    map_app = (ROOT / "site/map/app.js").read_text()
    charts_js = (ROOT / "site/charts.js").read_text()

    # Unified WhichWay brand
    assert "<title>WhichWay</title>" in index_html
    assert "<span>WhichWay</span>" in index_html
    assert "<title>WhichWay Atlas</title>" in map_html
    assert "WhichWay <span>Atlas</span>" in map_html
    assert 'cats.push("WhichWay")' in map_app

    # Mobile-visible Reports link in Atlas header
    assert 'href="../" title="The classic report pages">Reports</a>' in map_html
    assert 'class="icon-btn hide-sm" href="../"' not in map_html

    # Stale branch URL fixed & model_manifest.json freshness rendered on #/data and #/model
    assert "claude/train-delay-analysis-framework" not in site_app
    assert "blob/main/docs/METHODOLOGY.md" in site_app
    assert "model_manifest.json" in site_app and "bundleFreshness" in site_app

    # Train speeds in mph (matching iOS)
    assert "km/h" not in site_app and "km/h" not in map_app
    assert "mph" in site_app and "mph" in map_app

    # Touch/tap support alongside hover in charts.js
    assert charts_js.count('"pointerdown"') >= 4


BIMODAL_HARNESS = """
import { legWindow, evaluateTransferRisk, directArrivalRisk, riskAdjustedTs, computeArriveByPlan } from "%(engine)s";
const w = legWindow(940, 1000, 1180);
const leg1 = legWindow(940, 1000, 1120);
const c1 = { id: "a1", route: "A", boardTs: 1120, arrive: legWindow(1920, 1950, 1990) };
const c2 = { id: "a2", route: "A", boardTs: 1660, arrive: legWindow(2460, 2490, 2530) };
const xfer = evaluateTransferRisk({ leg1Arrive: leg1, walkSec: 120, connections: [c2, c1] });
const direct = directArrivalRisk(2010, 2040, 2090);
const jXfer = riskAdjustedTs(xfer, 1950);
const jDirect = riskAdjustedTs(direct, 2040);

const entries = [
  { o: { id: "F>A", sched_sec: 1200, legs: [{ routes: ["F"] }, { routes: ["A"] }] }, hw1Sec: 480, hw2Sec: 480,
    itineraries: [{ it: { board_ts: 700, arrive_ts: 1950 }, risk: xfer, score: jXfer }] },
  { o: { id: "R", sched_sec: 1290, legs: [{ routes: ["R"] }] }, hw1Sec: 480, hw2Sec: 0,
    itineraries: [{ it: { board_ts: 750, arrive_ts: 2040 }, risk: direct, score: jDirect }] },
];
const livePlan = computeArriveByPlan({ entries, deadlineTs: 2160, now: 600, targetProb: 0.90 });
const futurePlan = computeArriveByPlan({ entries, deadlineTs: 10000, now: 600, targetProb: 0.90 });
console.log(JSON.stringify({
  wCdf10: w.cdf(940), wCdf50: w.cdf(1000), wCdf90: w.cdf(1180), wMean: w.mean,
  catchProb: xfer.catchProb, missPenaltySec: xfer.missPenaltySec, showsMissBranch: xfer.showsMissBranch,
  expectedArriveTs: xfer.expectedArriveTs, p90ArriveTs: xfer.p90ArriveTs,
  arriveBy2200: xfer.arriveByProb(2200),
  jXfer, jDirect,
  livePlan: { mode: livePlan.mode, meetsTarget: livePlan.meetsTarget, optionId: livePlan.option.id, prob: livePlan.prob, leaveByTs: livePlan.leaveByTs },
  futurePlan: { mode: futurePlan.mode, optionId: futurePlan.option.id, budgetGtTypical: futurePlan.budgetSec > futurePlan.typicalSec, leaveByTs: futurePlan.leaveByTs },
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_bimodal_transfer_risk_matches_swift_and_arrive_by(tmp_path):
    h = tmp_path / "bimodal.mjs"
    h.write_text(BIMODAL_HARNESS % {"engine": (ROOT / "site/map/engine.js").as_uri()})
    out = json.loads(subprocess.run(["node", str(h)], capture_output=True, text=True, check=True).stdout)
    assert out["wCdf10"] == pytest.approx(0.1, abs=1e-5)
    assert out["wCdf50"] == pytest.approx(0.5, abs=1e-5)
    assert out["wCdf90"] == pytest.approx(0.9, abs=1e-5)
    assert out["wMean"] > 1000
    assert out["catchProb"] == pytest.approx(0.5, abs=1e-5)
    assert out["missPenaltySec"] == pytest.approx(540, abs=1e-3)
    assert out["showsMissBranch"] is True
    assert out["arriveBy2200"] == pytest.approx(0.5, abs=1e-3)
    assert out["jDirect"] < out["jXfer"]
    assert out["livePlan"]["mode"] == "live"
    assert out["livePlan"]["meetsTarget"] is True
    assert out["livePlan"]["optionId"] == "R"
    assert out["livePlan"]["prob"] > 0.95
    assert out["futurePlan"]["mode"] == "schedule"
    assert out["futurePlan"]["budgetGtTypical"] is True
    assert out["futurePlan"]["leaveByTs"] < 10000


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_web_unified_4_mode_nav_and_atlas_planner_features():
    for js_rel in ("site/app.js", "site/map/app.js", "site/map/engine.js"):
        r = subprocess.run(["node", "--check", str(ROOT / js_rel)], capture_output=True, text=True)
        assert r.returncode == 0, f"{js_rel}: {r.stderr}"

    index_html = (ROOT / "site/index.html").read_text()
    styles_css = (ROOT / "site/styles.css").read_text()
    site_app = (ROOT / "site/app.js").read_text()
    map_app = (ROOT / "site/map/app.js").read_text()

    # 12 -> 4 consolidated topbar navigation
    assert index_html.count("data-nav=") == 4
    for label in ("Plan &amp; Map", "Lines", "Stations", "System &amp; Model"):
        assert label in index_html

    # 100% of legacy hash routes preserved in site/app.js
    for key in ("travel:", "plan:", "live:", "line:", "lines:", "alerts:", "disruptions:", "model:", "data:", "routes:", "station:"):
        assert key in site_app

    # .best-route replaces .worse on best-route highlights
    assert "tr.best-route" in styles_css
    assert 'i === 0 ? "best-route"' in site_app
    assert 'i === 0 ? "worse"' not in site_app

    # Atlas planner features: 80% window, bimodal transfer risk, hold scenarios, saved commutes, Arrive-By calculator
    assert "likely ${hhmm(risk.p10ArriveTs)}" in map_app
    assert "evaluateTransferRisk" in map_app and "computeArriveByPlan" in map_app
    assert "hold_persists" in map_app and "clears_now" in map_app
    assert "whichway.savedCommutes.v1" in map_app and "localStorage" in map_app
    assert "arrive-by-input" in map_app


