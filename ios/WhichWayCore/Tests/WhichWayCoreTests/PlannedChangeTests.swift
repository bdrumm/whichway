import XCTest
@testable import WhichWayCore

/// End-to-end transfer hand-off tests covering EVERY transfer class required by AGENTS.md:
/// 1. Walk between platforms (sensors feel alighting & next boarding)
/// 2. Steps across the platform (few/unfelt steps -> one-tap override)
/// 3. Zero-step standing train at the planned transfer station (one-tap "On the <NextLine> at <Station>" override)
/// 4. Early change (before planned stop -> "Changed to the <NextLine> at <Station>")
/// 5. Staying on past the planned change (rider rides on, later change still available)
/// 6. Manual train named by hand between trains or on leg 1
final class PlannedChangeTests: XCTestCase {
    private let lagF = PlatformTiming.recordedLag(route: "F")
    private let lagA = PlatformTiming.recordedLag(route: "A")

    /// F: 4 Av (0) -> Jay St (1, across-platform to A) -> York St (2) -> W 4 St (3, walk to A).
    /// A: Hoyt (0) -> Jay St (1) -> High St (2) -> W 4 St (3) -> 14 St (4).
    private func network() throws -> (ClientSchedule, StationIndex) {
        let json = """
        {"lines": {"F_N": {"stops": ["F23N","A41N","F18N","D20N","D19N"], "names": ["4 Av-9 St","Jay St-MetroTech","York St","W 4 St-Wash Sq","14 St"], "run_sec": [480, 90, 540, 120]},
                   "A_N": {"stops": ["A42N","A41N","A40N","A32N","A31N"], "names": ["Hoyt-Schermerhorn Sts","Jay St-MetroTech","High St","W 4 St-Wash Sq","14 St"], "run_sec": [90, 120, 480, 120]}},
         "transfers": {"A41N": [{"line": "A_N", "stop": "A41N", "min_sec": 0}, {"line": "F_N", "stop": "A41N", "min_sec": 0}],
                       "D20N": [{"line": "A_N", "stop": "A32N", "min_sec": 180}],
                       "A32N": [{"line": "F_N", "stop": "D20N", "min_sec": 180}]}}
        """
        let sched = try JSONDecoder().decode(ClientSchedule.self, from: Data(json.utf8))
        return (sched, StationIndex(schedule: sched))
    }

    private func routes() throws -> (sched: ClientSchedule, index: StationIndex, plannedW4: PathOption, jayRoute: PathOption, all: [PathOption]) {
        let (sched, index) = try network()
        let all = enumeratePaths(schedule: sched, index: index, from: index.stationOf("F23N"), to: index.stationOf("A31N"), maxOptions: 24)
        let plannedW4 = try XCTUnwrap(all.first { $0.transfer?.station == "W 4 St-Wash Sq" })
        let jayRoute = try XCTUnwrap(all.first { $0.transfer?.station == "Jay St-MetroTech" })
        return (sched, index, plannedW4, jayRoute, all)
    }

    private func makeSession(option: PathOption, now: Double) -> RideSession {
        var session = RideSession()
        let tl = TripTimeline(startTs: now, startedBy: "hand", startDistanceM: 30, placeId: nil,
                              originStation: "F23", destStation: "A31", transferStation: option.transfer?.station, legs: option.legs.count)
        let plans = option.legs.enumerated().map { i, leg in
            LegPlan(keys: leg.keys, idx: leg.idx, chosenKey: leg.primaryKey, chosenTrainId: nil, origin: "F23", dest: "A31",
                    walkSec: i == 0 ? 0 : (option.transfer?.plannedSec ?? 0))
        }
        session.begin(tl, distanceToOriginM: 30, legs: plans, now: now, firstRunSec: 300)
        return session
    }

    private func train(_ id: String, key: String, points: [(Int, Double)], nextIdx: Int? = nil, position: TrainPosition? = nil) -> LiveTrain {
        LiveTrain(key: key, tripId: id, trainId: nil, route: String(key.split(separator: "_")[0]),
                  points: points.map { TrainPoint(idx: $0.0, ts: $0.1) },
                  nextIdx: nextIdx ?? points.first?.0 ?? 0, nextName: "", etaTs: points.first?.1 ?? 0,
                  schedTs: nil, schedMethod: nil, latenessSec: nil, effectiveLatenessSec: nil,
                  position: position, corroboration: "", trackChanged: false, started: true, segment: nil, lastRun: nil)
    }

    // 1. Planned change offered approaching, at, and within +10 min of planned station (including fallback to alightTs).
    func testPlannedChangeOfferWindowAndCopy() throws {
        let (_, index, plannedW4, jayRoute, all) = try routes()

        let w4Offers = changeOffers(from: plannedW4, ridingKey: "F_N", among: all, index: index)
        XCTAssertEqual(w4Offers.map(\.stationName), ["Jay St-MetroTech", "W 4 St-Wash Sq"])
        let planned = try XCTUnwrap(w4Offers.last)
        XCTAssertTrue(planned.isPlanned)
        XCTAssertEqual(planned.buttonLabel, "On the A at W 4 St-Wash Sq")
        XCTAssertEqual(w4Offers.first?.isPlanned, false)
        XCTAssertEqual(w4Offers.first?.buttonLabel, "Changed to the A at Jay St-MetroTech")

        // On Jay St route (planned change IS Jay St across-platform), there are no earlier changes, ONLY the planned change.
        let jayOffers = changeOffers(from: jayRoute, ridingKey: "F_N", among: all, index: index)
        XCTAssertEqual(jayOffers.count, 1)
        XCTAssertTrue(jayOffers[0].isPlanned)
        XCTAssertEqual(jayOffers[0].buttonLabel, "On the A at Jay St-MetroTech")

        // Feed time at W 4 St = 2700 -> atPlatform = 2620.
        let atW4 = PlatformTiming.atPlatform(2700, route: "F")
        let fApproaching = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: 1500, alightTs: 2700,
                                             stopsToAlight: 3, chosen: true, onLeg: true, boardIdx: 0, alightIdx: 3,
                                             stopTs: [1: 2000, 2: 2200, 3: 2700], progressIdx: 3)
        // Approaching W 4 St (`progressIdx == 3`) offers planned change even 120s out!
        XCTAssertEqual(earlyChangeOffer(w4Offers, train: fApproaching, now: atW4 - 120)?.change, planned)
        // At W 4 St and up to +10 min (600s) still offers planned change.
        XCTAssertEqual(earlyChangeOffer(w4Offers, train: fApproaching, now: atW4)?.change, planned)
        XCTAssertEqual(earlyChangeOffer(w4Offers, train: fApproaching, now: atW4 + 600)?.change, planned)
        XCTAssertNil(earlyChangeOffer(w4Offers, train: fApproaching, now: atW4 + 601), "expired after +10 min")

        // Even after feed drops stop 3 from stopTs, planned change still fires from `alightTs`!
        let fStopDropped = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: 1500, alightTs: 2700,
                                             stopsToAlight: 3, chosen: true, onLeg: true, boardIdx: 0, alightIdx: 3,
                                             stopTs: [:], progressIdx: 4)
        XCTAssertEqual(earlyChangeOffer(w4Offers, train: fStopDropped, now: atW4 + 180)?.change, planned)
        XCTAssertEqual(earlyChangeAlightTs(planned, train: fStopDropped, now: atW4 + 180),
                       PlatformTiming.doorsOpen(2700, route: "F") + TransferTiming.stepAcrossSec)
    }

    // 2. Zero-step standing train at planned transfer station (Nov 10/11 failure class):
    // Rider steps straight onto an A train ALREADY STANDING at Jay St with zero steps detected, taps "On the A at Jay St-MetroTech".
    func testZeroStepStandingTrainAtPlannedTransferHandsOffCleanly() throws {
        let (sched, index, _, jayRoute, all) = try routes()
        var session = makeSession(option: jayRoute, now: 1000)

        let fBoardTs = 1500.0
        let fJayFeedTs = 1980.0
        let fCand = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: fBoardTs, alightTs: fJayFeedTs,
                                      stopsToAlight: 1, chosen: true, onLeg: true, boardIdx: 0, alightIdx: 1,
                                      stopTs: [1: fJayFeedTs], progressIdx: 1)
        session.setOnTrain(fCand, now: 1520)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.currentLeg, 0)

        // Train pulls into Jay St (atPlatform = 1980 - lagF). Rider steps onto standing A train with zero walking steps.
        let now = PlatformTiming.atPlatform(fJayFeedTs, route: "F") + 25
        let offers = changeOffers(from: jayRoute, ridingKey: "F_N", among: all, index: index)
        let offer = try XCTUnwrap(earlyChangeOffer(offers, train: fCand, now: now))
        XCTAssertTrue(offer.change.isPlanned)
        XCTAssertEqual(offer.change.buttonLabel, "On the A at Jay St-MetroTech")

        let alightTs = earlyChangeAlightTs(offer.change, train: fCand, now: now)
        session.offerEarlyChange(offer.change, alightTs: alightTs)
        session.takeEarlyChange(now: now)

        // Leg 0 closed cleanly at Jay St without forcing "Not on train" back to 4 Av!
        let changed = try XCTUnwrap(session.changedEarly)
        XCTAssertTrue(changed.change.isPlanned)
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertFalse(session.onTrain)

        // A train is currently STOPPED_AT Jay St (idx 1), not yet departed (`nextIdx == 1`).
        let standingPos = TrainPosition(status: "STOPPED_AT", stopId: "A41N", stopIdx: 1, stopName: "Jay St-MetroTech",
                                        sinceSec: 15, holding: false, stalled: false, atTerminal: false)
        let standingA = train("a_standing", key: "A_N", points: [(1, now + 10), (2, now + 130), (3, now + 610), (4, now + 730)],
                              nextIdx: 1, position: standingPos)
        let boards = ["A_N": LineBoard(key: "A_N", route: "A", direction: "N", now: now, trains: [standingA], nHolding: 0, nStalled: 0, nFeedOptimistic: 0)]

        let resolved = connectionAfterChange(changed.change, alightTs: changed.alightTs, boards: boards, schedule: sched, now: now)
        let boardedA = try XCTUnwrap(resolved.boarded, "standing train at transfer platform must be resolved immediately")
        XCTAssertEqual(boardedA.trainId, "A_N|a_standing")

        session.setOnTrain(boardedA, now: now)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertEqual(session.boardedCandidate?.trainId, "A_N|a_standing")
        XCTAssertEqual(session.boardedCandidate?.route, "A")
    }

    // 3. Walk between platforms (sensors feel alighting walk -> leg 1 pull-away boards connection).
    func testWalkBetweenPlatformsHandOffEndToEnd() throws {
        let (_, _, plannedW4, _, _) = try routes()
        var session = makeSession(option: plannedW4, now: 1000)

        let fBoardTs = 1030.0 + lagF
        let fW4Ts = 1430.0 + lagF
        let aW4Ts = 1520.0 + lagA
        let f1 = train("f1", key: "F_N", points: [(0, fBoardTs), (1, fBoardTs + 150), (2, fBoardTs + 240), (3, fW4Ts)])
        let a1 = train("a1", key: "A_N", points: [(3, aW4Ts), (4, aW4Ts + 120)])
        session.observeBoards([
            "F_N": LineBoard(key: "F_N", route: "F", direction: "N", now: 1000, trains: [f1], nHolding: 0, nStalled: 0, nFeedOptimistic: 0),
            "A_N": LineBoard(key: "A_N", route: "A", direction: "N", now: 1000, trains: [a1], nHolding: 0, nStalled: 0, nFeedOptimistic: 0)
        ], now: 1000)

        var ts = 1000.0
        func step(_ n: Int, push: Double = 0.005, shake: Double = 0.005, walking: Bool = false) {
            for _ in 0..<n {
                session.motion(MotionSecond(ts: ts, stepEnergy: walking ? 0.06 : 0.002, pushG: push, shakeG: shake))
                if Int(ts) % 5 == 0 { session.tick(now: ts) }
                ts += 1
            }
        }
        // Wait at 4 Av, feel F pull away (backed by feed), ride to W 4 St with intermediate push/stops, walk 25s between platforms.
        step(30)
        step(6, push: 0.08, shake: 0.03)
        step(150, shake: 0.04)
        step(10)
        step(6, push: 0.08, shake: 0.03)
        step(230, shake: 0.04)
        // Walk 120s between platforms at W 4 St (planned 3:00 walk), then wait 60s at the A platform.
        step(15)
        step(120, walking: true)
        XCTAssertFalse(session.onTrain, "walk between platforms closes leg 0")
        XCTAssertEqual(session.currentLeg, 1)

        // Feed polls A arriving & leaving W 4 St after the walk, then feel A pull away.
        let aPullTs = ts + 65
        let aFeedW4 = PlatformTiming.feedTs(doorsOpen: aPullTs - PlatformTiming.dwellSec + PlatformTiming.doorsOpenSec, route: "A")
        let aReady = train("a1", key: "A_N", points: [(3, aFeedW4), (4, aFeedW4 + 120)])
        session.observeBoards(["A_N": LineBoard(key: "A_N", route: "A", direction: "N", now: ts, trains: [aReady], nHolding: 0, nStalled: 0, nFeedOptimistic: 0)], now: ts)
        step(65)
        step(6, push: 0.08, shake: 0.03)
        step(20, shake: 0.04)
        session.observeBoards(["A_N": LineBoard(key: "A_N", route: "A", direction: "N", now: ts, trains: [train("a1", key: "A_N", points: [(4, aFeedW4 + 120)], nextIdx: 4)], nHolding: 0, nStalled: 0, nFeedOptimistic: 0)], now: ts)
        XCTAssertTrue(session.onTrain, "pull-away on leg 1 boards the connecting train")
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertEqual(session.boardedCandidate?.route, "A")
    }

    // 4. Steps across the platform at an earlier stop (Jay St instead of planned W 4 St), connecting train already departed.
    func testEarlyChangeAcrossPlatformConnectsToDepartedTrain() throws {
        let (sched, index, plannedW4, _, all) = try routes()
        var session = makeSession(option: plannedW4, now: 1000)

        let fJayFeedTs = 2000.0
        let fCand = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: 1500, alightTs: 2700,
                                      stopsToAlight: 3, chosen: true, onLeg: true, boardIdx: 0, alightIdx: 3,
                                      stopTs: [1: fJayFeedTs, 2: 2200, 3: 2700], progressIdx: 2)
        session.setOnTrain(fCand, now: 1520)

        let now = PlatformTiming.atPlatform(fJayFeedTs, route: "F") + 150
        let offers = changeOffers(from: plannedW4, ridingKey: "F_N", among: all, index: index)
        let offer = try XCTUnwrap(earlyChangeOffer(offers, train: fCand, now: now))
        XCTAssertFalse(offer.change.isPlanned)
        XCTAssertEqual(offer.change.stationName, "Jay St-MetroTech")

        let alightTs = earlyChangeAlightTs(offer.change, train: fCand, now: now)
        session.offerEarlyChange(offer.change, alightTs: alightTs)
        session.takeEarlyChange(now: now)
        let changed = try XCTUnwrap(session.changedEarly)

        // A train already departed Jay St (idx 1) and is heading to High St (idx 2, 120s run after Jay St).
        let aDepartJayTs = alightTs + 30
        let departedA = train("a_gone", key: "A_N", points: [(2, aDepartJayTs + 120), (3, aDepartJayTs + 600), (4, aDepartJayTs + 720)], nextIdx: 2)
        let boards = ["A_N": LineBoard(key: "A_N", route: "A", direction: "N", now: now, trains: [departedA], nHolding: 0, nStalled: 0, nFeedOptimistic: 0)]

        let resolved = connectionAfterChange(changed.change, alightTs: changed.alightTs, boards: boards, schedule: sched, now: now)
        let boardedA = try XCTUnwrap(resolved.boarded)
        XCTAssertEqual(boardedA.trainId, "A_N|a_gone")
        session.setOnTrain(boardedA, now: now)
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.boardedCandidate?.trainId, "A_N|a_gone")
    }

    // 5. Staying on past the planned change (rider stays on F past Jay St -> later W 4 St change remains available).
    func testStayingOnPastPlannedChangeKeepsLaterChangesNameable() throws {
        let (_, index, _, jayRoute, all) = try routes()
        let listed = changesOnTheWay(from: jayRoute, ridingKey: "F_N", among: all, index: index)
        XCTAssertEqual(listed.map(\.stationName), ["W 4 St-Wash Sq"])

        // When planned change at Jay St is offered, `changesToName` puts it first without dropping W 4 St!
        let planned = try XCTUnwrap(plannedChange(for: jayRoute, ridingKey: "F_N", index: index))
        let ordered = changesToName(listed, offered: planned)
        XCTAssertEqual(ordered.map(\.stationName), ["Jay St-MetroTech", "W 4 St-Wash Sq"])
        XCTAssertTrue(ordered[0].isPlanned)
        XCTAssertFalse(ordered[1].isPlanned)
    }

    // 6. Manual train named by hand between trains puts the rider cleanly on leg 1.
    func testManualTrainNamedByHandBetweenTrainsBoardsLeg1() throws {
        let (_, _, plannedW4, _, _) = try routes()
        var session = makeSession(option: plannedW4, now: 1000)

        let fCand = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: 1500, alightTs: 2700,
                                      stopsToAlight: 3, chosen: true, onLeg: true, boardIdx: 0, alightIdx: 3, stopTs: [3: 2700], progressIdx: 3)
        session.setOnTrain(fCand, now: 1520)
        // Rider gets off at W 4 St (unfelt -> taps "Not on train" after F reached W 4 St).
        session.notOnTrain(now: 2800, changes: [])
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertFalse(session.onTrain)

        // Rider manually picks the A train from the "Your train" sheet.
        let manualA = BoardingCandidate(trainId: "A_N|a_manual", key: "A_N", route: "A", boardTs: 2850, alightTs: 2970,
                                        stopsToAlight: 1, chosen: false, onLeg: true, boardIdx: 3, alightIdx: 4, stopTs: [4: 2970], progressIdx: 4)
        session.setOnTrain(manualA, now: 2860)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertEqual(session.boardedCandidate?.trainId, "A_N|a_manual")
        XCTAssertEqual(session.boardedCandidate?.route, "A")
    }
}
