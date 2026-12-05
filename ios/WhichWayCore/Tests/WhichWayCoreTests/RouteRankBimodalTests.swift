import XCTest
@testable import WhichWayCore

/// Risk-adjusted bimodal ranking (`J = E[A] + 0.30 * (Q_0.9 - E[A])`), Arrive-By mode (`max P(A <= T*)`),
/// `TransferRiskSummary` propagation onto `Itinerary` / `RouteLanes`, causal `rerouteReason`, proactive
/// `walkAdvice`, and learned per-station margins in `TransferHeadroom`.
final class RouteRankBimodalTests: XCTestCase {
    private let lagF = PlatformTiming.recordedLag(route: "F")
    private let lagA = PlatformTiming.recordedLag(route: "A")
    private let lagR = PlatformTiming.recordedLag(route: "R")

    func testRiskAdjustedRankingPrefersReliableDirectOverFragileTightTransfer() throws {
        // Fragile 50/50 tight transfer: planned arrive 1950, miss jumps +540s (+9 min) to 2490.
        let leg1 = LegWindow(p10: 940, p50: 1000, p90: 1120)
        let c1 = ConnectionOption(id: "a1", route: "A", boardTs: 1120, arrive: LegWindow(p10: 1920, p50: 1950, p90: 1990))
        let c2 = ConnectionOption(id: "a2", route: "A", boardTs: 1660, arrive: LegWindow(p10: 2460, p50: 2490, p90: 2530))
        let transferRes = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 120, connections: [c1, c2]))
        let transferSummary = TransferRisk.summary(from: transferRes, station: "W 4 St-Wash Sq", plannedArriveTs: 1950, missBranchArriveTs: 2490)

        // Reliable direct train arrives 90s later than the transfer's best case (2040 vs 1950), tight window (2010..2090).
        let directWin = LegWindow(p10: 2010, p50: 2040, p90: 2090)
        let directSummary = TransferRiskSummary(
            catchProb: 1.0, expectedArriveTs: directWin.mean, p90ArriveTs: directWin.p90,
            missPenaltySec: 0, missBranchArriveTs: nil, causalReason: nil, station: nil,
            components: [ArrivalMixtureComponent(prob: 1.0, arrive: directWin)]
        )

        let fragile = RankedRoute(id: "F>A", arriveTs: 1950, expectedSec: 1200, affinity: nil, risk: transferSummary)
        let direct = RankedRoute(id: "F_direct", arriveTs: 2040, expectedSec: 1290, affinity: nil, risk: directSummary)

        XCTAssertEqual(transferSummary.catchProb, 0.5, accuracy: 1e-4)
        XCTAssertTrue(transferSummary.showsMissBranch)
        XCTAssertEqual(transferSummary.catchCallout, "50% catch at W 4 St-Wash Sq · miss +9m")

        // J(direct) ~= 2043 + 0.30*(2090-2043) ~= 2057 << J(fragile) ~= 2224 + 0.30*(2516-2224) ~= 2312
        let jDirect = try XCTUnwrap(RouteRank.riskAdjustedTs(direct))
        let jFragile = try XCTUnwrap(RouteRank.riskAdjustedTs(fragile))
        XCTAssertLessThan(jDirect, jFragile)
        XCTAssertEqual(RouteRank.order([fragile, direct]).map(\.id), ["F_direct", "F>A"])
    }

    func testComfortableTransferStillBeatsSlowerDirectRoute() throws {
        let leg1 = LegWindow(p10: 970, p50: 1000, p90: 1040)
        let c1 = ConnectionOption(id: "a1", route: "A", boardTs: 1300, arrive: LegWindow(p10: 1820, p50: 1850, p90: 1890))
        let c2 = ConnectionOption(id: "a2", route: "A", boardTs: 1840, arrive: LegWindow(p10: 2360, p50: 2390, p90: 2430))
        let res = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 60, connections: [c1, c2]))
        let transferSummary = TransferRisk.summary(from: res, station: "Jay St", plannedArriveTs: 1850, missBranchArriveTs: 2390)

        let directWin = LegWindow(p10: 2080, p50: 2120, p90: 2180)
        let directSummary = TransferRiskSummary(
            catchProb: 1.0, expectedArriveTs: directWin.mean, p90ArriveTs: directWin.p90,
            missPenaltySec: 0, missBranchArriveTs: nil, causalReason: nil, station: nil,
            components: [ArrivalMixtureComponent(prob: 1.0, arrive: directWin)]
        )
        let fastSafe = RankedRoute(id: "F>A", arriveTs: 1850, expectedSec: 1100, affinity: nil, risk: transferSummary)
        let slowDirect = RankedRoute(id: "F", arriveTs: 2120, expectedSec: 1370, affinity: nil, risk: directSummary)

        XCTAssertGreaterThan(transferSummary.catchProb, 0.99)
        XCTAssertFalse(transferSummary.showsMissBranch)
        XCTAssertNil(transferSummary.catchCallout)
        XCTAssertEqual(RouteRank.order([slowDirect, fastSafe]).map(\.id), ["F>A", "F"])
    }

    func testArriveByModeMaximizesOnTimeProbability() throws {
        // Fragile 50/50 transfer: 50% arrives ~1950, 50% arrives ~2500.
        let leg1 = LegWindow(p10: 940, p50: 1000, p90: 1120)
        let c1 = ConnectionOption(id: "a1", route: "A", boardTs: 1120, arrive: LegWindow(p10: 1920, p50: 1950, p90: 1990))
        let c2 = ConnectionOption(id: "a2", route: "A", boardTs: 1670, arrive: LegWindow(p10: 2470, p50: 2500, p90: 2540))
        let res = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 120, connections: [c1, c2]))
        let fragileRisk = TransferRisk.summary(from: res, station: "W 4 St", plannedArriveTs: 1950, missBranchArriveTs: 2500)

        let directWin = LegWindow(p10: 2020, p50: 2060, p90: 2110)
        let directRisk = TransferRiskSummary(
            catchProb: 1.0, expectedArriveTs: directWin.mean, p90ArriveTs: directWin.p90,
            missPenaltySec: 0, missBranchArriveTs: nil, causalReason: nil, station: nil,
            components: [ArrivalMixtureComponent(prob: 1.0, arrive: directWin)]
        )
        let fragile = RankedRoute(id: "F>A", arriveTs: 1950, expectedSec: 1200, affinity: 0.7, risk: fragileRisk)
        let direct = RankedRoute(id: "R", arriveTs: 2060, expectedSec: 1310, affinity: 0.3, risk: directRisk)

        // Deadline 2160: direct is >98% safe while fragile transfer (even though usual!) is only ~50% safe.
        let safeOrder = RouteRank.order([fragile, direct], arriveByTs: 2160)
        XCTAssertEqual(safeOrder.map(\.id), ["R", "F>A"])
        XCTAssertGreaterThan(try XCTUnwrap(RouteRank.arriveByProb(direct, deadlineTs: 2160)), 0.95)
        XCTAssertEqual(try XCTUnwrap(RouteRank.arriveByProb(fragile, deadlineTs: 2160)), 0.50, accuracy: 0.02)

        // Tight deadline 1990: direct is almost impossible (~2%), fragile transfer gives ~45% shot -> fragile leads!
        let tightOrder = RouteRank.order([direct, fragile], arriveByTs: 1990)
        XCTAssertEqual(tightOrder.map(\.id), ["F>A", "R"])

        let badge = RouteRank.arriveByBadge(prob: 0.90, deadlineTs: 2160)
        XCTAssertTrue(badge.contains("Arrive by ") && badge.contains("90% safe"), badge)
    }

    func testRouteLanesPropagatesTransferRiskAndExtendsClockForMissBranch() throws {
        let json = """
        {"lines": {"F_N": {"stops": ["f0","f1","f2"], "names": ["Bergen","W 4 St","34 St"], "run_sec": [300, 600]},
                   "A_N": {"stops": ["a1","a2"], "names": ["W 4 St","34 St"], "run_sec": [240]}}}
        """
        let sched = try JSONDecoder().decode(ClientSchedule.self, from: Data(json.utf8))
        // F arrives W 4 St at 1500 (doorsOpen), with prediction window 1440..1620 (asymmetric delay risk).
        let fFeedW4 = 1500.0 + lagF - PlatformTiming.doorsOpenSec
        let predF = PredictedTrain(
            tripId: "f1",
            points: [
                PredictedPoint(idx: 0, feedTs: 1200 + lagF - PlatformTiming.doorsOpenSec, etaTs: 1200 + lagF - PlatformTiming.doorsOpenSec, loTs: 1180 + lagF - PlatformTiming.doorsOpenSec, hiTs: 1230 + lagF - PlatformTiming.doorsOpenSec, source: "model"),
                PredictedPoint(idx: 1, feedTs: fFeedW4, etaTs: fFeedW4, loTs: fFeedW4 - 60, hiTs: fFeedW4 + 120, source: "model"),
                PredictedPoint(idx: 2, feedTs: fFeedW4 + 600, etaTs: fFeedW4 + 600, loTs: fFeedW4 + 540, hiTs: fFeedW4 + 700, source: "model")
            ],
            holdExtraSec: 0, knockOnSec: 0, scenario: "baseline"
        )
        var fTrain = LiveTrain(
            key: "F_N", tripId: "f1", trainId: nil, route: "F",
            points: [TrainPoint(idx: 0, ts: 1200 + lagF - PlatformTiming.doorsOpenSec), TrainPoint(idx: 1, ts: fFeedW4), TrainPoint(idx: 2, ts: fFeedW4 + 600)],
            nextIdx: 0, nextName: "Bergen", etaTs: 1200 + lagF - PlatformTiming.doorsOpenSec, schedTs: nil, schedMethod: nil, latenessSec: nil,
            effectiveLatenessSec: nil, position: nil, corroboration: "", trackChanged: false, started: true, segment: nil, lastRun: nil
        )
        fTrain.pred = predF
        // A leaves W 4 St at 1650 (only 30s margin after 120s walk -> ~65% catch), next A at 2130 (+8 min miss penalty).
        let a1Feed = 1650.0 + lagA - PlatformTiming.doorsOpenSec
        let a2Feed = 2130.0 + lagA - PlatformTiming.doorsOpenSec
        let a1 = LiveTrain(key: "A_N", tripId: "a1", trainId: nil, route: "A", points: [TrainPoint(idx: 0, ts: a1Feed), TrainPoint(idx: 1, ts: a1Feed + 240)],
                           nextIdx: 0, nextName: "W 4 St", etaTs: a1Feed, schedTs: nil, schedMethod: nil, latenessSec: nil, effectiveLatenessSec: nil,
                           position: nil, corroboration: "", trackChanged: false, started: true, segment: nil, lastRun: nil)
        let a2 = LiveTrain(key: "A_N", tripId: "a2", trainId: nil, route: "A", points: [TrainPoint(idx: 0, ts: a2Feed), TrainPoint(idx: 1, ts: a2Feed + 240)],
                           nextIdx: 0, nextName: "W 4 St", etaTs: a2Feed, schedTs: nil, schedMethod: nil, latenessSec: nil, effectiveLatenessSec: nil,
                           position: nil, corroboration: "", trackChanged: false, started: true, segment: nil, lastRun: nil)
        let boards = [
            "F_N": LineBoard(key: "F_N", route: "F", direction: "N", now: 1000, trains: [fTrain], nHolding: 0, nStalled: 0, nFeedOptimistic: 0),
            "A_N": LineBoard(key: "A_N", route: "A", direction: "N", now: 1000, trains: [a1, a2], nHolding: 0, nStalled: 0, nFeedOptimistic: 0)
        ]
        var xferOpt = PathOption(
            id: "F>A",
            legs: [
                PathLeg(from: "f0", to: "f1", keys: ["F_N"], routes: ["F"], idx: ["F_N": (0, 1)], schedRideSec: 300, nStops: 1),
                PathLeg(from: "a1", to: "a2", keys: ["A_N"], routes: ["A"], idx: ["A_N": (0, 1)], schedRideSec: 240, nStops: 1)
            ],
            transfer: PathTransfer(stop: "f1", stop2: "a1", station: "W 4 St", walkSec: 120)
        )
        xferOpt.schedSec = 660; xferOpt.wait2Sec = 240

        let it = try XCTUnwrap(pathTrips(boards: boards, schedule: sched, option: xferOpt, now: 1000).first)
        let risk = try XCTUnwrap(it.transferRisk)
        XCTAssertLessThan(risk.catchProb, 0.90)
        XCTAssertGreaterThan(risk.catchProb, 0.50)
        XCTAssertEqual(risk.missPenaltySec, 480, accuracy: 1.0)
        XCTAssertTrue(risk.showsMissBranch)
        XCTAssertTrue(try XCTUnwrap(risk.catchCallout).contains("W 4 St"))
        XCTAssertTrue(try XCTUnwrap(risk.catchCallout).contains("+8m"))

        let lanes = routeLanes(current: xferOpt, currentIt: it, alternatives: [], arriveByTs: 2050, at: nil, now: 1000, station: { $0 })
        let lane = try XCTUnwrap(lanes.lanes.first)
        XCTAssertEqual(lane.risk, risk)
        XCTAssertNotNil(lane.arriveByProb)
        XCTAssertGreaterThanOrEqual(lanes.endTs, try XCTUnwrap(risk.missBranchArriveTs), "clock extends to cover miss-branch tail")
    }

    func testCausalRerouteReasonReflectsHoldAlertAndTransferRisk() throws {
        let json = """
        {"lines": {"F_N": {"stops": ["f0","f1","f2"], "names": ["Bergen","Jay St","14 St"], "run_sec": [120, 480]},
                   "R_N": {"stops": ["r0","r1"], "names": ["Bergen","14 St"], "run_sec": [300]}}}
        """
        let sched = try JSONDecoder().decode(ClientSchedule.self, from: Data(json.utf8))
        let fHeld = LiveTrain(
            key: "F_N", tripId: "f1", trainId: nil, route: "F",
            points: [TrainPoint(idx: 0, ts: 1400 + lagF), TrainPoint(idx: 2, ts: 2300 + lagF)],
            nextIdx: 0, nextName: "Bergen", etaTs: 1400 + lagF, schedTs: nil, schedMethod: nil, latenessSec: 240,
            effectiveLatenessSec: 240,
            position: TrainPosition(status: "STOPPED_AT", stopId: "f0", stopIdx: 0, stopName: "Bergen", sinceSec: 245, holding: true, stalled: false, atTerminal: false),
            corroboration: "", trackChanged: false, started: true, segment: nil, lastRun: nil
        )
        let rFast = LiveTrain(
            key: "R_N", tripId: "r1", trainId: nil, route: "R",
            points: [TrainPoint(idx: 0, ts: 1300 + lagR), TrainPoint(idx: 1, ts: 2000 + lagR)],
            nextIdx: 0, nextName: "Bergen", etaTs: 1300 + lagR, schedTs: nil, schedMethod: nil, latenessSec: 0,
            effectiveLatenessSec: 0, position: nil, corroboration: "", trackChanged: false, started: true, segment: nil, lastRun: nil
        )
        let boards = [
            "F_N": LineBoard(key: "F_N", route: "F", direction: "N", now: 1000, trains: [fHeld], nHolding: 1, nStalled: 0, nFeedOptimistic: 0),
            "R_N": LineBoard(key: "R_N", route: "R", direction: "N", now: 1000, trains: [rFast], nHolding: 0, nStalled: 0, nFeedOptimistic: 0)
        ]
        var cur = PathOption(id: "F", legs: [PathLeg(from: "f0", to: "f2", keys: ["F_N"], routes: ["F"], idx: ["F_N": (0, 2)], schedRideSec: 600, nStops: 2)], transfer: nil)
        cur.schedSec = 600
        var alt = PathOption(id: "R", legs: [PathLeg(from: "r0", to: "r1", keys: ["R_N"], routes: ["R"], idx: ["R_N": (0, 1)], schedRideSec: 300, nStops: 1)], transfer: nil)
        alt.schedSec = 300

        let f = try XCTUnwrap(fasterRoute(current: cur, options: [cur, alt], at: .toOrigin(reachTs: nil), boards: boards, schedule: sched,
                                          station: { ["f0": "Bergen", "r0": "Bergen", "f2": "14 St", "r1": "14 St"][$0] ?? $0 }, now: 1000))
        XCTAssertEqual(f.option.id, "R")
        XCTAssertEqual(f.reason, "F held 4m at Bergen → R is 5m faster")
    }

    func testProactiveWalkAdviceAndAmberThresholdUnderTwoMinutes() {
        // 400m at 80 m/min = 5 min walk; train boards in 10 min -> 5 min slack -> not tight.
        let comfy = walkAdvice(meters: 400, walkSpeedMPerMin: 80, accessSec: 0, placeName: nil, placeUsualSec: nil, boardTs: 1600, now: 1000)
        XCTAssertFalse(comfy.tight)
        XCTAssertTrue(comfy.text.contains("Leave by ") && comfy.text.contains("(in 5 min)"), comfy.text)

        // Train boards in 6 min -> 1 min slack (< 2 min) -> amber highlight (`tight == true`).
        let amber = walkAdvice(meters: 400, walkSpeedMPerMin: 80, accessSec: 0, placeName: "Home", placeUsualSec: nil, boardTs: 1360, now: 1000)
        XCTAssertTrue(amber.tight)
        XCTAssertTrue(amber.text.hasPrefix("Home: Leave by ") && amber.text.contains("(in 1 min)"), amber.text)

        // Train boards in 3 min -> negative slack -> "Leave now" and tight.
        let late = walkAdvice(meters: 400, walkSpeedMPerMin: 80, accessSec: 0, placeName: nil, placeUsualSec: nil, boardTs: 1180, now: 1000)
        XCTAssertTrue(late.tight)
        XCTAssertTrue(late.text.hasPrefix("Leave now"), late.text)
    }

    func testTransferHeadroomSurfacesLearnedPerStationMargins() throws {
        var pm = PersonalModel()
        let key = PersonalModel.pairKey(station: "Jay St", stops: "A41>A41")
        var stat = PaceStat()
        stat.add(18); stat.add(18)
        pm.transferPair = [key: stat]

        let leg1 = PathLeg(from: "F23N", to: "A41N", keys: ["F_N"], routes: ["F"], idx: ["F_N": (0, 1)], schedRideSec: 300, nStops: 1)
        let leg2 = PathLeg(from: "A41N", to: "A31N", keys: ["A_N"], routes: ["A"], idx: ["A_N": (1, 3)], schedRideSec: 420, nStops: 2)
        let opt = PathOption(id: "F>A", legs: [leg1, leg2], transfer: PathTransfer(stop: "A41N", stop2: "A41N", station: "Jay St", walkSec: 18))

        let h = try XCTUnwrap(TransferHeadroom.of(option: opt, itinerary: nil, rideLeg: 0, personal: pm))
        XCTAssertTrue(h.learned)
        XCTAssertEqual(h.changeText, "your usual 0:18 across")
        XCTAssertTrue(h.detail.contains("your usual 0:18 across"), h.detail)

        // With no learned data (< 2 samples), default copy remains unchanged.
        let unlearned = try XCTUnwrap(TransferHeadroom.of(option: opt, itinerary: nil, rideLeg: 0, personal: PersonalModel()))
        XCTAssertFalse(unlearned.learned)
        XCTAssertEqual(unlearned.changeText, "across the platform")
    }
}
