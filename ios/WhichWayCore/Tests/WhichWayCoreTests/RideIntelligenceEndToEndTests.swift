import XCTest
@testable import WhichWayCore

/// End-to-end integration tests for Ride Intelligence v2:
/// MotionSecond (with optional 9-channel hardware telemetry) + Location (coarse/precise) + LineBoard (with `t.pred`)
/// -> `TripTracker` + `RideMotionHMM` -> `LineInference` + `OnlineTripCalibrator` + `TrajectoryFilter` -> `RideSession`
/// -> `ridingItinerary` + `TransferRisk` + `PersonalRideProfile`.
final class RideIntelligenceEndToEndTests: XCTestCase {

    // MARK: - Synthetic Network & Helpers

    private let t0 = 20_000.0

    private func network() throws -> (ClientSchedule, StationIndex) {
        let json = """
        {
          "lines": {
            "F_N": {
              "stops": ["F23N", "F20N", "A41N", "F18N", "F16N", "D20N", "D19N"],
              "names": ["4 Av-9 St", "Bergen St", "Jay St-MetroTech", "York St", "East Broadway", "W 4 St-Wash Sq", "14 St"],
              "run_sec": [120, 120, 120, 120, 120, 120]
            },
            "G_N": {
              "stops": ["F23N", "F20N", "A42N", "G35N", "G34N"],
              "names": ["4 Av-9 St", "Bergen St", "Hoyt-Schermerhorn", "Fulton St", "Clinton-Washington"],
              "run_sec": [120, 120, 120, 120]
            },
            "A_N": {
              "stops": ["A42N", "A41N", "A40N", "A38N", "A32N", "A31N", "A28N"],
              "names": ["Hoyt-Schermerhorn", "Jay St-MetroTech", "High St", "Fulton St", "W 4 St-Wash Sq", "14 St", "34 St"],
              "run_sec": [120, 120, 120, 180, 150, 150]
            },
            "C_N": {
              "stops": ["A42N", "A41N", "A40N", "A38N", "A36N", "A34N", "A32N", "A31N", "A28N"],
              "names": ["Hoyt-Schermerhorn", "Jay St-MetroTech", "High St", "Fulton St", "Chambers St", "Spring St", "W 4 St-Wash Sq", "14 St", "34 St"],
              "run_sec": [90, 90, 90, 90, 90, 90, 120, 120]
            },
            "E_N": {
              "stops": ["E01N", "A34N", "A32N", "A31N", "A28N"],
              "names": ["WTC", "Spring St", "W 4 St-Wash Sq", "14 St", "34 St"],
              "run_sec": [120, 120, 120, 120]
            }
          },
          "transfers": {
            "A41N": [
              {"line": "A_N", "stop": "A41N", "min_sec": 0},
              {"line": "C_N", "stop": "A41N", "min_sec": 0},
              {"line": "F_N", "stop": "A41N", "min_sec": 0}
            ],
            "D20N": [
              {"line": "A_N", "stop": "A32N", "min_sec": 90},
              {"line": "C_N", "stop": "A32N", "min_sec": 90},
              {"line": "E_N", "stop": "A32N", "min_sec": 90}
            ],
            "A32N": [
              {"line": "F_N", "stop": "D20N", "min_sec": 90}
            ]
          }
        }
        """
        let sched = try JSONDecoder().decode(ClientSchedule.self, from: Data(json.utf8))
        return (sched, StationIndex(schedule: sched))
    }

    private func makeTrain(
        _ id: String,
        key: String,
        stops: [(idx: Int, feedTs: Double)],
        now: Double,
        dwell: Double = 30.0,
        predSpreadSec: Double = 45.0,
        predBiasSec: Double = 0.0
    ) -> LiveTrain? {
        let route = String(key.split(separator: "_").first ?? "")
        let lag = PlatformTiming.recordedLag(route: route)
        let ahead = stops.filter { now < ($0.feedTs - lag) + dwell }
        guard let first = ahead.first else { return nil }
        let standing = now >= (first.feedTs - lag)
        let pos: TrainPosition? = standing
            ? TrainPosition(status: "STOPPED_AT", stopId: "s\(first.idx)", stopIdx: first.idx, stopName: "", sinceSec: 10, holding: false, stalled: false, atTerminal: false)
            : nil
        let feedPts = ahead.map { TrainPoint(idx: $0.idx, ts: $0.feedTs) }
        let predPts = ahead.map {
            PredictedPoint(
                idx: $0.idx,
                feedTs: $0.feedTs,
                etaTs: $0.feedTs + predBiasSec,
                loTs: $0.feedTs + predBiasSec - predSpreadSec,
                hiTs: $0.feedTs + predBiasSec + predSpreadSec,
                source: "model"
            )
        }
        let modelPts = predPts.map { TrainPoint(idx: $0.idx, ts: $0.etaTs) }
        return LiveTrain(
            key: key,
            tripId: id,
            trainId: nil,
            route: route,
            points: modelPts,
            nextIdx: first.idx,
            nextName: "",
            etaTs: modelPts.first?.ts ?? now,
            schedTs: nil,
            schedMethod: nil,
            latenessSec: nil,
            effectiveLatenessSec: nil,
            position: pos,
            corroboration: "test",
            trackChanged: false,
            started: true,
            segment: nil,
            lastRun: nil,
            feedPoints: feedPts,
            pred: PredictedTrain(tripId: id, points: predPts, holdExtraSec: 0, knockOnSec: 0, scenario: "baseline")
        )
    }

    private func board(_ key: String, _ trains: [LiveTrain], now: Double) -> LineBoard {
        let route = String(key.split(separator: "_").first ?? "")
        return LineBoard(key: key, route: route, direction: "N", now: now, trains: trains, nHolding: 0, nStalled: 0, nFeedOptimistic: 0)
    }

    /// Feed a synthetic motion segment into `session`, polling boards every 30 s and ticking every 5 s.
    private func feedSegment(
        _ session: inout RideSession,
        ts: inout Double,
        count: Int,
        step: Double = 0.001,
        push: Double = 0.006,
        shake: Double = 0.010,
        gyroRMS: Double? = nil,
        pushCoherence: Double? = nil,
        trainBandRatio: Double? = nil,
        relAltitude: ((Int) -> Double)? = nil,
        stepCadence: Double? = nil,
        boardsAt: ((Double) -> [String: LineBoard])? = nil
    ) {
        for i in 0..<count {
            let m = MotionSecond(
                ts: ts,
                stepEnergy: step,
                pushG: push,
                shakeG: shake,
                gyroRMS: gyroRMS,
                pushCoherence: pushCoherence,
                trainBandRatio: trainBandRatio,
                relAltitudeM: relAltitude?(i),
                stepCadence: stepCadence
            )
            session.motion(m)
            if Int(ts) % 5 == 0 { session.tick(now: ts) }
            if let makeBoards = boardsAt, Int(ts) % 30 == 0 {
                session.observeBoards(makeBoards(ts), now: ts)
            }
            ts += 1.0
        }
    }

    /// Feed a train run (pull-away push -> cruise -> braking push -> station stand) into `session`.
    private func feedTrainHop(
        _ session: inout RideSession,
        ts: inout Double,
        cruiseSec: Int,
        standSec: Int,
        cruiseShake: Double = 0.055,
        standShake: Double = 0.012,
        boardsAt: ((Double) -> [String: LineBoard])? = nil
    ) {
        feedSegment(&session, ts: &ts, count: 6, push: 0.085, shake: 0.032, gyroRMS: 0.15, pushCoherence: 0.85, trainBandRatio: 0.72, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: cruiseSec, push: 0.014, shake: cruiseShake, gyroRMS: 0.14, pushCoherence: 0.50, trainBandRatio: 0.78, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 5, push: 0.075, shake: 0.030, gyroRMS: 0.15, pushCoherence: 0.80, trainBandRatio: 0.70, boardsAt: boardsAt)
        if standSec > 0 {
            feedSegment(&session, ts: &ts, count: standSec, push: 0.006, shake: standShake, gyroRMS: 0.08, pushCoherence: 0.30, trainBandRatio: 0.25, boardsAt: boardsAt)
        }
    }

    // MARK: - Scenario 1: Zero-step cross-platform transfer onto a standing train

    func testScenario1_ZeroStepStandingCrossPlatformTransferEndToEnd() throws {
        let (sched, _) = try network()
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagA = PlatformTiming.recordedLag(route: "A")

        // Plan: F from 4 Av (0) -> Jay St (2), across-platform (walkSec = 0) to A from Jay St (1) -> 34 St (6).
        // F departs 4 Av at t0+60 (platform arrival t0+20), Bergen at t0+180, Jay St at t0+320, York at t0+500, E Bway at t0+660.
        // Standing A_now pulls out of Jay St at t0+360 (platform t0+320), High St at t0+470, Fulton at t0+600, W4 at t0+760.
        // Later A_later pulls out of Jay St at t0+640 (platform t0+600).
        let fStops: [(Int, Double)] = [
            (0, t0 + 20 + lagF),
            (1, t0 + 180 + lagF),
            (2, t0 + 320 + lagF),
            (3, t0 + 500 + lagF),
            (4, t0 + 660 + lagF),
            (5, t0 + 820 + lagF)
        ]
        let aNowStops: [(Int, Double)] = [
            (1, t0 + 320 + lagA),
            (2, t0 + 470 + lagA),
            (3, t0 + 600 + lagA),
            (4, t0 + 760 + lagA),
            (5, t0 + 910 + lagA),
            (6, t0 + 1060 + lagA)
        ]
        let aLaterStops: [(Int, Double)] = [
            (1, t0 + 600 + lagA),
            (2, t0 + 750 + lagA),
            (3, t0 + 880 + lagA),
            (4, t0 + 1040 + lagA),
            (5, t0 + 1190 + lagA),
            (6, t0 + 1340 + lagA)
        ]

        let boardsAt: (Double) -> [String: LineBoard] = { now in
            var out: [String: LineBoard] = [:]
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: now, dwell: 40)
            let a1 = self.makeTrain("a_now", key: "A_N", stops: aNowStops, now: now, dwell: 40)
            let a2 = self.makeTrain("a_later", key: "A_N", stops: aLaterStops, now: now, dwell: 40)
            out["F_N"] = self.board("F_N", [f].compactMap { $0 }, now: now)
            out["A_N"] = self.board("A_N", [a1, a2].compactMap { $0 }, now: now)
            return out
        }

        let leg0Plan = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 2)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1Plan = LegPlan(keys: ["A_N"], idx: ["A_N": (1, 6)], chosenKey: "A_N", chosenTrainId: nil, walkSec: 0)

        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A28",
                                 transferStation: "Jay St-MetroTech", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0Plan, leg1Plan], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        var ts = t0
        // Stand at 4 Av until F pulls away at t0+60
        feedSegment(&session, ts: &ts, count: 60, boardsAt: boardsAt)
        // Ride F: 4 Av (60) -> Bergen (180..205) -> Jay St (320..360)
        feedTrainHop(&session, ts: &ts, cruiseSec: 109, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 104, standSec: 40, boardsAt: boardsAt)
        // ZERO steps at Jay St! Step onto standing A_now which pulls out at t0+360 -> High St (470..495) -> Fulton (600..625)
        feedTrainHop(&session, ts: &ts, cruiseSec: 99, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 94, standSec: 25, boardsAt: boardsAt)
        // Pull out of Fulton so HMM emits Fulton stop
        feedSegment(&session, ts: &ts, count: 10, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertEqual(session.currentLeg, 1, "Zero-step standing transfer must advance to Leg 1")
        XCTAssertTrue(session.onTrain, "Rider must be marked on train on Leg 1")
        XCTAssertEqual(session.belief(leg: 1)?.bestTrain, "A_N|a_now", "Must lock onto exact standing A_now, not A_later")
        XCTAssertTrue(session.belief(leg: 1)?.settled == true)

        // End-to-end check into ridingItinerary for Leg 1
        let option = PathOption(
            id: "F>A@Jay",
            legs: [
                PathLeg(from: "F23N", to: "A41N", keys: ["F_N"], routes: ["F"], idx: ["F_N": (0, 2)], schedRideSec: 240, nStops: 2),
                PathLeg(from: "A41N", to: "A28N", keys: ["A_N"], routes: ["A"], idx: ["A_N": (1, 6)], schedRideSec: 720, nStops: 5)
            ],
            transfer: PathTransfer(stop: "A41N", stop2: "A41N", station: "Jay St-MetroTech", walkSec: 0)
        )
        let boarded = try XCTUnwrap(session.boardedCandidate)
        let it = try XCTUnwrap(ridingItinerary(boards: boardsAt(ts), schedule: sched, option: option, leg: 1, boarded: boarded, now: ts, calibrator: session.calibrator))
        XCTAssertEqual(it.legs.first?.train.id, "A_N|a_now")
        XCTAssertGreaterThan(it.arriveTs, ts)
    }

    // MARK: - Scenario 2: Automatic early cross-platform transfer at Jay St (planned at W 4 St)

    func testScenario2_EarlyCrossPlatformTransferAtJayStDetectedAutomatically() throws {
        let (sched, index) = try network()
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagA = PlatformTiming.recordedLag(route: "A")

        let allOpts = enumeratePaths(schedule: sched, index: index, from: index.stationOf("F23N"), to: index.stationOf("A28N"), maxOptions: 24)
        let plannedW4 = try XCTUnwrap(allOpts.first { $0.transfer?.station == "W 4 St-Wash Sq" && $0.legs[0].keys.contains("F_N") && $0.legs[1].keys.contains("A_N") })
        let jayEarly = try XCTUnwrap(earlierChanges(from: plannedW4, ridingKey: "F_N", among: allOpts, index: index).first { $0.stationName == "Jay St-MetroTech" })

        // F departs 4 Av at t0+60 -> Bergen (t0+180) -> Jay St (t0+320) -> York (t0+510) -> E Bway (t0+700) -> W 4 St (t0+880)
        // A_jay departs Jay St at t0+360 (platform t0+320) -> High St (t0+440) -> Fulton (t0+570) -> W 4 St (t0+750) -> 34 St (t0+1050)
        // Notice A_jay's stops (440, 570) are distinctly separated from F's stops (510, 700)!
        let fStops: [(Int, Double)] = [
            (0, t0 + 20 + lagF),
            (1, t0 + 180 + lagF),
            (2, t0 + 320 + lagF),
            (3, t0 + 510 + lagF),
            (4, t0 + 700 + lagF),
            (5, t0 + 880 + lagF)
        ]
        let aJayStops: [(Int, Double)] = [
            (1, t0 + 320 + lagA),
            (2, t0 + 440 + lagA),
            (3, t0 + 570 + lagA),
            (4, t0 + 750 + lagA),
            (5, t0 + 900 + lagA),
            (6, t0 + 1050 + lagA)
        ]
        let boardsAt: (Double) -> [String: LineBoard] = { now in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: now, dwell: 40, predSpreadSec: 30)
            let a = self.makeTrain("a_jay", key: "A_N", stops: aJayStops, now: now, dwell: 40, predSpreadSec: 30)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: now),
                "A_N": self.board("A_N", [a].compactMap { $0 }, now: now)
            ]
        }

        let leg0Plan = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 5)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1Plan = LegPlan(keys: ["A_N"], idx: ["A_N": (4, 6)], chosenKey: "A_N", chosenTrainId: nil, walkSec: 90)

        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A28",
                                 transferStation: "W 4 St-Wash Sq", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0Plan, leg1Plan], now: t0)
        session.setEarlyTransferCandidates([jayEarly])
        session.observeBoards(boardsAt(t0), now: t0)

        var ts = t0
        feedSegment(&session, ts: &ts, count: 60, boardsAt: boardsAt)
        // Ride F: 4 Av (60) -> Bergen (180..205) -> Jay St (320..360)
        feedTrainHop(&session, ts: &ts, cruiseSec: 109, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 104, standSec: 40, boardsAt: boardsAt)
        // Cross platform at Jay St onto A_jay: pulls away at 360 -> High St (440..465) -> Fulton (570..595) -> pull away at 595
        feedTrainHop(&session, ts: &ts, cruiseSec: 69, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 94, standSec: 25, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 10, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertEqual(session.changedEarly?.change.stationName, "Jay St-MetroTech", "Should automatically trigger early transfer at Jay St")
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.belief(leg: 1)?.bestTrain, "A_N|a_jay")

        // Verify replan (as PlannerView.followEarlyChange calls) preserves the settled A_jay belief at Jay St
        let replannedLegs = makeLegPlans(jayEarly.option, schedule: sched, index: index, originId: index.stationOf("F23N"), destId: index.stationOf("A28N"))
        session.replan(legs: replannedLegs, transferStation: "Jay St-MetroTech")
        XCTAssertEqual(session.belief(leg: 1)?.bestTrain, "A_N|a_jay")
        XCTAssertTrue(session.onTrain)
    }

    // MARK: - Scenario 3: Express vs Local disambiguation on a noisy car with modeled stop windows

    func testScenario3_ExpressVsLocalDisambiguationOnNoisyCarWithModeledWindows() {
        let lagC = PlatformTiming.recordedLag(route: "C")
        let lagA = PlatformTiming.recordedLag(route: "A")

        // Express A_N matches the felt pull-away at t0+60 AND is the plan's chosen train (so departure belief
        // favors A_N!), while Local C_N had a 25 s feed offset at the boarding stop (t0-5 -> pull-away t0+35).
        // C makes extra local stops at Chambers (idx 4, t0+360) and Spring (idx 5, t0+470),
        // while A runs express Fulton (t0+255) -> W 4 St (t0+520).
        let cStops: [(Int, Double)] = [
            (1, t0 - 5 + lagC),
            (2, t0 + 140 + lagC),
            (3, t0 + 250 + lagC),
            (4, t0 + 360 + lagC),
            (5, t0 + 470 + lagC),
            (6, t0 + 580 + lagC)
        ]
        let aStops: [(Int, Double)] = [
            (1, t0 + 20 + lagA),
            (2, t0 + 145 + lagA),
            (3, t0 + 255 + lagA),
            (4, t0 + 520 + lagA),
            (5, t0 + 670 + lagA)
        ]
        let boardsAt: (Double) -> [String: LineBoard] = { now in
            let c = self.makeTrain("c1", key: "C_N", stops: cStops, now: now, dwell: 30, predSpreadSec: 30)
            let a = self.makeTrain("a1", key: "A_N", stops: aStops, now: now, dwell: 30, predSpreadSec: 30)
            return [
                "C_N": self.board("C_N", [c].compactMap { $0 }, now: now),
                "A_N": self.board("A_N", [a].compactMap { $0 }, now: now)
            ]
        }

        let leg0 = LegPlan(keys: ["A_N", "C_N"], idx: ["A_N": (1, 4), "C_N": (1, 6)], chosenKey: "A_N", chosenTrainId: "A_N|a1")
        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "A41", destStation: "A32", legs: 1)
        session.begin(start, distanceToOriginM: 20, legs: [leg0], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        var ts = t0
        feedSegment(&session, ts: &ts, count: 60, boardsAt: boardsAt)
        // Ride on noisy C car: standShake = 0.025 (ABOVE legacy shakeThreshold = 0.02 so legacy quietRun sees ZERO stops!)
        // Stops at High (140), Fulton (250), Chambers (360), Spring (470)
        feedTrainHop(&session, ts: &ts, cruiseSec: 75, standSec: 24, cruiseShake: 0.065, standShake: 0.025, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 75, standSec: 24, cruiseShake: 0.065, standShake: 0.025, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 75, standSec: 24, cruiseShake: 0.065, standShake: 0.025, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 75, standSec: 24, cruiseShake: 0.065, standShake: 0.025, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 10, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertGreaterThanOrEqual(session.tracker?.detectedStationStops.count ?? 0, 3, "HMM must detect stops on noisy car where legacy quietRun is blind")
        XCTAssertGreaterThanOrEqual(session.tracker?.stopsFelt ?? 0, 3, "HMM stops must increment TripTracker.stopsFelt")
        XCTAssertEqual(session.belief(leg: 0)?.bestTrain, "C_N|c1", "TrajectoryFilter must disambiguate local C from express A")
        XCTAssertTrue(session.belief(leg: 0)?.settled == true)
        XCTAssertTrue(session.belief(leg: 0)?.evidence.contains("trajectory") == true)
        XCTAssertGreaterThanOrEqual(session.calibrator.matchedStopCount, 1)
    }

    // MARK: - Scenario 4: Staying on past planned transfer

    func testScenario4_StayingOnPastPlannedTransferKeepsRiderOnLeg0() {
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagA = PlatformTiming.recordedLag(route: "A")

        let fStops: [(Int, Double)] = [
            (0, t0 + 20 + lagF),
            (1, t0 + 180 + lagF),
            (2, t0 + 320 + lagF),  // Jay St (planned transfer)
            (3, t0 + 470 + lagF),  // York St
            (4, t0 + 620 + lagF)   // East Broadway
        ]
        // A doesn't arrive at Jay St until t0+430 (pull-away t0+470), well after F leaves Jay St at t0+360
        let aStops: [(Int, Double)] = [
            (1, t0 + 430 + lagA),
            (2, t0 + 580 + lagA),
            (3, t0 + 720 + lagA)
        ]
        let boardsAt: (Double) -> [String: LineBoard] = { now in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: now, dwell: 40)
            let a = self.makeTrain("a1", key: "A_N", stops: aStops, now: now, dwell: 40)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: now),
                "A_N": self.board("A_N", [a].compactMap { $0 }, now: now)
            ]
        }

        let leg0 = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 2)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1 = LegPlan(keys: ["A_N"], idx: ["A_N": (1, 3)], chosenKey: "A_N", chosenTrainId: nil, walkSec: 0)
        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A38",
                                 transferStation: "Jay St-MetroTech", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0, leg1], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        var ts = t0
        feedSegment(&session, ts: &ts, count: 60, boardsAt: boardsAt)
        // Ride F: 4 Av (60) -> Bergen (180..205) -> Jay St (320..360) -> STAY ON F -> York St (470..495) -> E Broadway (620..645)
        feedTrainHop(&session, ts: &ts, cruiseSec: 109, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 104, standSec: 40, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 99, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 114, standSec: 25, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 10, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertEqual(session.currentLeg, 0, "Rider stayed on F past Jay St")
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.stayedOn?.key, "F_N")
        XCTAssertNil(session.changedEarly)
    }

    // MARK: - Scenario 5: Multi-level transfer with walk burst + barometer shift

    func testScenario5_MultiLevelTransferWithWalkBurstAndBarometerShift() throws {
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagA = PlatformTiming.recordedLag(route: "A")

        let fStops: [(Int, Double)] = [
            (0, t0 + 20 + lagF),
            (1, t0 + 180 + lagF),
            (5, t0 + 320 + lagF), // W 4 St
            (6, t0 + 500 + lagF)
        ]
        // A leaves W 4 St (idx 4) at t0+430 (platform t0+390), 70s after F reaches W 4 St
        let aStops: [(Int, Double)] = [
            (4, t0 + 390 + lagA),
            (5, t0 + 560 + lagA),
            (6, t0 + 710 + lagA)
        ]
        let boardsAt: (Double) -> [String: LineBoard] = { now in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: now, dwell: 40)
            let a = self.makeTrain("a1", key: "A_N", stops: aStops, now: now, dwell: 40)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: now),
                "A_N": self.board("A_N", [a].compactMap { $0 }, now: now)
            ]
        }

        let leg0 = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 5)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1 = LegPlan(keys: ["A_N"], idx: ["A_N": (4, 6)], chosenKey: "A_N", chosenTrainId: nil, walkSec: 90)
        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A28",
                                 transferStation: "W 4 St-Wash Sq", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0, leg1], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        var ts = t0
        feedSegment(&session, ts: &ts, count: 60, relAltitude: { _ in -6.0 }, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 109, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 104, standSec: 15, boardsAt: boardsAt)
        // Walk up/down mezzanine stairs between levels: 20 s walk burst + 4.5 m altitude shift!
        feedSegment(&session, ts: &ts, count: 20, step: 0.055, push: 0.015, shake: 0.018, relAltitude: { i in -6.0 - 0.25 * Double(i) }, stepCadence: 1.8, boardsAt: boardsAt)
        // Wait on A platform until A pulls out at t0+430
        let waitLeft = max(10, Int((t0 + 430) - ts))
        feedSegment(&session, ts: &ts, count: waitLeft, relAltitude: { _ in -11.0 }, boardsAt: boardsAt)
        // Board A and ride to 14 St (560) and 34 St (710)
        feedTrainHop(&session, ts: &ts, cruiseSec: 119, standSec: 25, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 10, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertFalse(session.tracker?.walkBursts.isEmpty ?? true, "TripTracker must record >= 4s walk burst")
        XCTAssertTrue(session.tracker?.altitudeShifts.contains(where: { $0.isLevelChange }) == true, "RideMotionHMM must record multi-level barometer shift")
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.belief(leg: 1)?.bestTrain, "A_N|a1")

        // Verify PersonalRideProfile learns walk & altitude signature when trip finishes
        let tl = try XCTUnwrap(session.end(by: "hand", now: ts))
        var profile = PersonalRideProfile()
        let learned = profile.learn(from: tl, timeZone: TimeZone(identifier: "America/New_York")!, transferAbsAltitudeM: 4.5)
        XCTAssertTrue(learned)
        XCTAssertEqual(profile.transferSignature(station: "W 4 St-Wash Sq")?.absAltitudeM ?? 0, 4.5, accuracy: 0.1)
    }

    // MARK: - Scenario 6: Coarse 220 m GPS fix disambiguates branching lines without breaking 100 m gate

    func testScenario6_Coarse220mGPSFixDisambiguatesBranchesWhilePreserving100mGate() {
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagG = PlatformTiming.recordedLag(route: "G")

        // F_N and G_N depart 4 Av-9 St (idx 0) at the SAME time and have identical stop times at Bergen (idx 1) and idx 2,
        // then branch geographically: F goes northwest to Jay St (40.6923, -73.9873), G goes northeast to Clinton-Wash (40.6881, -73.9668, ~1.8 km away).
        let fStops: [(Int, Double)] = [
            (0, t0 + 20 + lagF),
            (1, t0 + 160 + lagF),
            (2, t0 + 300 + lagF),
            (3, t0 + 440 + lagF)
        ]
        let gStops: [(Int, Double)] = [
            (0, t0 + 20 + lagG),
            (1, t0 + 160 + lagG),
            (2, t0 + 300 + lagG),
            (3, t0 + 440 + lagG)
        ]
        let boardsAt: (Double) -> [String: LineBoard] = { now in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: now, dwell: 40)
            let g = self.makeTrain("g1", key: "G_N", stops: gStops, now: now, dwell: 40)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: now),
                "G_N": self.board("G_N", [g].compactMap { $0 }, now: now)
            ]
        }

        let coords: [String: [Int: (Double, Double)]] = [
            "F_N": [0: (40.6703, -73.9898), 1: (40.6861, -73.9909), 2: (40.6923, -73.9873), 3: (40.7014, -73.9867)],
            "G_N": [0: (40.6703, -73.9898), 1: (40.6861, -73.9909), 2: (40.6885, -73.9850), 3: (40.6881, -73.9668)]
        ]

        let leg0 = LegPlan(keys: ["F_N", "G_N"], idx: ["F_N": (0, 3), "G_N": (0, 3)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        var session = RideSession(stopCoordinate: { key, idx in coords[key]?[idx] })
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 400, placeId: nil, originStation: "F23", destStation: "G35", legs: 1)
        session.begin(start, distanceToOriginM: 400, legs: [leg0], now: t0)

        // Coarse 220 m fix while approaching origin at 120 m: must NOT trigger 100 m origin arrival gate,
        // yet MUST be captured in tracker.recentFixes for TrajectoryFilter!
        session.location(ts: t0 + 5, toOriginM: 120, toDestM: 2500, now: t0 + 5, coordinate: (40.6703, -73.9898), accuracyM: 220, speedMps: 1.2, courseDeg: 10, floorLevel: 0)
        XCTAssertEqual(session.tracker?.phase, .approaching, "Coarse 220 m fix must NOT bypass TripTracker's 100 m origin gate")
        XCTAssertEqual(session.tracker?.recentFixes.count, 1, "Coarse <=350 m fix must be buffered in recentFixes")

        // Precise fix arrives at station
        session.location(ts: t0 + 10, toOriginM: 30, toDestM: 2500, now: t0 + 10, coordinate: (40.6703, -73.9898), accuracyM: 20)
        XCTAssertEqual(session.tracker?.phase, .atStation)
        session.observeBoards(boardsAt(t0 + 10), now: t0 + 10)

        var ts = t0 + 10
        feedSegment(&session, ts: &ts, count: 50, boardsAt: boardsAt)
        // Ride through Bergen and onto the G branch at t0+430
        feedTrainHop(&session, ts: &ts, cruiseSec: 129, standSec: 20, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 115, standSec: 20, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 95, push: 0.015, shake: 0.050, boardsAt: boardsAt)
        // Coarse 220 m GPS fix right next to G's Fulton/Clinton branch (~1.8 km from F's York St!)
        session.location(ts: ts, toOriginM: 2200, toDestM: 400, now: ts, coordinate: (40.6881, -73.9670), accuracyM: 220, speedMps: 11.5, courseDeg: 70, floorLevel: 0)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertEqual(session.belief(leg: 0)?.bestTrain, "G_N|g1", "Coarse 220 m fix must disambiguate G_N from F_N via TrajectoryFilter")
        XCTAssertTrue(session.belief(leg: 0)?.evidence.contains("trajectory") == true)
    }

    // MARK: - Scenario 7: Pocket-jostle hardware filter vs true train push

    func testScenario7_PocketJostleHardwareFilterAndMotionInputForwarding() {
        let m = MotionSecond(
            ts: 500, stepEnergy: 0.002, pushG: 0.09, shakeG: 0.04,
            gyroRMS: 2.1, pushCoherence: 0.22, trainBandRatio: 0.18, relAltitudeM: -4.2, stepCadence: 0.1
        )
        let input = MotionInput(m)
        XCTAssertEqual(input.gyroRMS, 2.1)
        XCTAssertEqual(input.pushCoherence, 0.22)
        XCTAssertEqual(input.trainBandRatio, 0.18)
        XCTAssertEqual(input.relAltitudeM, -4.2)
        XCTAssertEqual(input.stepCadence, 0.1)

        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "S1", destStation: "S9", legs: 1)
        var tracker = TripTracker(start, distanceToOriginM: 20)
        tracker.beginRiding(now: t0, departedTs: t0)
        var ts = t0 + 20.0
        // 6 seconds of high-push pocket jostle (high gyroRMS, low pushCoherence): must NOT count as train push!
        for _ in 0..<6 {
            tracker.motion(MotionSecond(ts: ts, stepEnergy: 0.002, pushG: 0.095, shakeG: 0.05, gyroRMS: 2.4, pushCoherence: 0.20))
            ts += 1
        }
        XCTAssertTrue(tracker.pushRuns.isEmpty, "Pocket jostle must be rejected from pushRuns")
        XCTAssertTrue(tracker.pushRunsClear.isEmpty, "Pocket jostle must be rejected from pushRunsClear")

        // 5 seconds of genuine linear train push (low gyroRMS, high pushCoherence): MUST count!
        for _ in 0..<5 {
            tracker.motion(MotionSecond(ts: ts, stepEnergy: 0.001, pushG: 0.090, shakeG: 0.03, gyroRMS: 0.14, pushCoherence: 0.86))
            ts += 1
        }
        XCTAssertEqual(tracker.pushRuns.count, 1)
        XCTAssertEqual(tracker.pushRunsClear.count, 1)
    }

    // MARK: - Scenario 8: Offline tunnel hold & realized onboard stop delay -> ridingItinerary + TransferRisk

    func testScenario8_OfflineTunnelHoldAndOnboardStopDelayCoupleIntoRidingItineraryAndTransferRisk() throws {
        let (sched, _) = try network()
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagA = PlatformTiming.recordedLag(route: "A")

        let option = PathOption(
            id: "F>A@W4",
            legs: [
                PathLeg(from: "F23N", to: "D20N", keys: ["F_N"], routes: ["F"], idx: ["F_N": (0, 5)], schedRideSec: 600, nStops: 5),
                PathLeg(from: "A32N", to: "A28N", keys: ["A_N"], routes: ["A"], idx: ["A_N": (4, 6)], schedRideSec: 300, nStops: 2)
            ],
            transfer: PathTransfer(stop: "D20N", stop2: "A32N", station: "W 4 St-Wash Sq", walkSec: 90)
        )

        // F scheduled (180 s spacing): 4 Av (t0+20), Bergen (t0+200), Jay (t0+380), York (t0+560), E Bway (t0+740), W 4 St (t0+920).
        // A connections at W 4 St (idx 4): tight a1 at t0+1045 (doors open t0+1055; base F doors open t0+930 + 90s walk = t0+1020 -> 35s margin),
        // backup a2 7 min later at t0+1465.
        let fStops: [(Int, Double)] = [
            (0, t0 + 20 + lagF),
            (1, t0 + 200 + lagF),
            (2, t0 + 380 + lagF),
            (3, t0 + 560 + lagF),
            (4, t0 + 740 + lagF),
            (5, t0 + 920 + lagF)
        ]
        let a1Stops: [(Int, Double)] = [(4, t0 + 1045 + lagA), (5, t0 + 1195 + lagA), (6, t0 + 1345 + lagA)]
        let a2Stops: [(Int, Double)] = [(4, t0 + 1465 + lagA), (5, t0 + 1615 + lagA), (6, t0 + 1765 + lagA)]

        // Build a ClientModel with explicit HoldSurvival so a 90 s hold projects ~+180 s expected remaining hold
        let modelJSON = """
        {
          "version": 1,
          "hold_survival": {
            "elapsed": [30, 60, 120, 300],
            "n": [100, 100, 100, 100],
            "expected": [120, 180, 240, 360],
            "p50": [90, 140, 200, 300],
            "p90": [240, 360, 480, 720],
            "clears_2min": [0.6, 0.45, 0.3, 0.2],
            "n_holds": 400
          }
        }
        """
        let clientModel = try JSONDecoder().decode(ClientModel.self, from: Data(modelJSON.utf8))

        let boardsAt: (Double) -> [String: LineBoard] = { now in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: now, dwell: 30, predSpreadSec: 25)
            let a1 = self.makeTrain("a1", key: "A_N", stops: a1Stops, now: now, dwell: 30, predSpreadSec: 20)
            let a2 = self.makeTrain("a2", key: "A_N", stops: a2Stops, now: now, dwell: 30, predSpreadSec: 20)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: now),
                "A_N": self.board("A_N", [a1, a2].compactMap { $0 }, now: now)
            ]
        }

        let leg0 = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 5)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1 = LegPlan(keys: ["A_N"], idx: ["A_N": (4, 6)], chosenKey: "A_N", chosenTrainId: nil, walkSec: 90)
        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A28",
                                 transferStation: "W 4 St-Wash Sq", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0, leg1], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        // Rider boards F_N|f1 at t0+60, and F runs ~60 s behind schedule at Bergen (arrives t0+260 vs 200)
        // and Jay (arrives t0+440 vs 380).
        var ts = t0
        feedSegment(&session, ts: &ts, count: 60, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 189, standSec: 25, boardsAt: boardsAt) // Bergen at ~260 (+60s late)
        feedTrainHop(&session, ts: &ts, cruiseSec: 144, standSec: 25, boardsAt: boardsAt) // Jay at ~440 (+60s late)
        feedSegment(&session, ts: &ts, count: 8, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        let boarded = try XCTUnwrap(session.boardedCandidate)
        XCTAssertGreaterThanOrEqual(session.calibrator.matchedStopCount, 2, "Calibrator must match both delayed stops")
        XCTAssertFalse(session.observedRouteLags.isEmpty, "Settled matched stops must record observed route lag")

        let baseIt = try XCTUnwrap(ridingItinerary(boards: boardsAt(ts), schedule: sched, option: option, leg: 0, boarded: boarded, now: ts))
        let stopCalIt = try XCTUnwrap(ridingItinerary(boards: boardsAt(ts), schedule: sched, option: option, leg: 0, boarded: boarded, now: ts,
                                                      calibrator: session.calibrator, clientModel: clientModel))
        XCTAssertGreaterThan(stopCalIt.legs[0].arriveTs, baseIt.legs[0].arriveTs + 15.0, "Realized onboard stop delay must push arrival later")
        XCTAssertEqual(stopCalIt.legs[0].arriveSource, "onboard-stops")

        // Now simulate a 90 s offline tunnel hold (NO observeBoards calls — zero signal underground!)
        let holdStartBoards = boardsAt(ts)
        feedSegment(&session, ts: &ts, count: 92, step: 0.001, push: 0.006, shake: 0.007, boardsAt: nil)
        XCTAssertGreaterThanOrEqual(session.tracker?.offlineHoldElapsedSec(now: ts) ?? 0, 85.0)
        XCTAssertGreaterThanOrEqual(session.calibrator.feltHoldSec, 85.0)

        let holdIt = try XCTUnwrap(ridingItinerary(boards: holdStartBoards, schedule: sched, option: option, leg: 0, boarded: boarded, now: ts,
                                                   calibrator: session.calibrator, clientModel: clientModel))
        XCTAssertEqual(holdIt.legs[0].arriveSource, "onboard-hold")
        XCTAssertGreaterThan(holdIt.legs[0].arriveTs, stopCalIt.legs[0].arriveTs + 100.0, "Offline tunnel hold must add survival-modeled remaining hold")
        XCTAssertEqual(holdIt.legs.last?.train.tripId, "a2", "Delayed arrival must roll connection over to backup train a2")
        XCTAssertGreaterThan(holdIt.transferRisk?.expectedArriveTs ?? 0, baseIt.transferRisk?.expectedArriveTs ?? 0)
    }

    // MARK: - Scenario 9: CorridorPrior tie-break & override, post-transfer recovery, and manual override supremacy

    func testScenario9_CorridorPriorPostTransferRecoveryAndManualOverrideSupremacy() {
        // Part A: CorridorPrior scales LineInference.prior for active transfer corridor {A_N, C_N} over E_N
        var profile = PersonalRideProfile()
        let now = t0
        let day = 86400.0
        for d in 1...4 {
            profile.records.append(CorridorRecord(
                origin: "F23", dest: "A28", leg0Key: "F_N", transferStation: "W 4 St-Wash Sq",
                leg1Key: d % 2 == 0 ? "A_N" : "C_N", hour: 8.5, weekday: 2, ts: now - Double(d) * day, confirmedByRider: true
            ))
        }
        let cp = profile.corridorPrior(origin: "F23", dest: "A28", hour: 8.5, weekday: 2, now: now)
        XCTAssertGreaterThanOrEqual(cp.totalWeight, 1.5)

        let inf = LineInference()
        let cands = [
            BoardingCandidate(trainId: "A_N|a1", key: "A_N", route: "A", boardTs: now, alightTs: nil, stopsToAlight: nil, chosen: false, onLeg: true),
            BoardingCandidate(trainId: "C_N|c1", key: "C_N", route: "C", boardTs: now, alightTs: nil, stopsToAlight: nil, chosen: false, onLeg: true),
            BoardingCandidate(trainId: "E_N|e1", key: "E_N", route: "E", boardTs: now, alightTs: nil, stopsToAlight: nil, chosen: false, onLeg: true)
        ]
        let baseP = inf.prior(cands, leg: 1, chosenKey: nil)
        let corP = inf.prior(cands, leg: 1, chosenKey: nil, corridorPrior: cp, transferStation: "W 4 St-Wash Sq")
        XCTAssertGreaterThan(corP["A_N|a1"]!, baseP["A_N|a1"]! * 1.15, "Corridor line A_N must be boosted")
        XCTAssertGreaterThan(corP["C_N|c1"]!, baseP["C_N|c1"]! * 1.15, "Corridor line C_N must be boosted")
        XCTAssertLessThan(corP["E_N|e1"]!, baseP["E_N|e1"]! * 0.70, "Non-corridor line E_N must be down-weighted")

        // Part B: Post-transfer boarding recovery when between trains (leg 1, !onTrain) + Manual override supremacy
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagA = PlatformTiming.recordedLag(route: "A")
        let fStops: [(Int, Double)] = [(0, t0 + 20 + lagF), (1, t0 + 140 + lagF), (2, t0 + 260 + lagF)]
        let a1Stops: [(Int, Double)] = [(1, t0 + 300 + lagA), (2, t0 + 420 + lagA), (3, t0 + 540 + lagA)]
        let a2Stops: [(Int, Double)] = [(1, t0 + 550 + lagA), (2, t0 + 670 + lagA), (3, t0 + 790 + lagA)]

        let boardsAt: (Double) -> [String: LineBoard] = { t in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: t, dwell: 30)
            let a1 = self.makeTrain("a1", key: "A_N", stops: a1Stops, now: t, dwell: 30)
            let a2 = self.makeTrain("a2", key: "A_N", stops: a2Stops, now: t, dwell: 30)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: t),
                "A_N": self.board("A_N", [a1, a2].compactMap { $0 }, now: t)
            ]
        }

        let leg0 = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 2)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1 = LegPlan(keys: ["A_N"], idx: ["A_N": (1, 3)], chosenKey: "A_N", chosenTrainId: nil, walkSec: 0)
        var session = RideSession()
        session.corridorPrior = cp
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A38",
                                 transferStation: "Jay St-MetroTech", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0, leg1], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        // Put rider on F, alight at Jay St -> now leg == 1, !onTrain (between trains)
        let fCand = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: t0 + 20 + lagF, alightTs: t0 + 260 + lagF, stopsToAlight: 2,
                                      chosen: true, onLeg: true, boardIdx: 0, alightIdx: 2, stopTs: [1: t0 + 140 + lagF, 2: t0 + 260 + lagF])
        session.setOnTrain(fCand, now: t0 + 60)
        session.observeBoards(boardsAt(t0 + 270), now: t0 + 270)
        session.notOnTrain(now: t0 + 280)
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertFalse(session.onTrain)

        // Now rider taps "Set on train" for A_N|a2 manually -> handSet must stay 100% supreme even when motion matches a1!
        let manualA2 = BoardingCandidate(trainId: "A_N|a2", key: "A_N", route: "A", boardTs: t0 + 550 + lagA, alightTs: t0 + 790 + lagA, stopsToAlight: 2,
                                         chosen: false, onLeg: true, boardIdx: 1, alightIdx: 3, stopTs: [2: t0 + 670 + lagA, 3: t0 + 790 + lagA])
        session.setOnTrain(manualA2, now: t0 + 340)
        var ts = t0 + 340
        feedTrainHop(&session, ts: &ts, cruiseSec: 69, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 89, standSec: 25, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 8, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)
        XCTAssertEqual(session.belief(leg: 1)?.bestTrain, "A_N|a2", "Manual override (handSet) must remain 100% supreme over TrajectoryFilter")
        XCTAssertTrue(session.belief(leg: 1)?.byHand == true)

        // Now tap notOnTrain on leg 1 -> must NOT immediately re-board from old pre-tap pushes!
        session.notOnTrain(now: ts + 5)
        XCTAssertFalse(session.onTrain, "notOnTrain must withdraw Leg 1 cleanly")
        session.observeBoards(boardsAt(ts + 15), now: ts + 15)
        XCTAssertFalse(session.onTrain, "Old pre-tap pushes must not undo manual notOnTrain")
    }

    func testScenario10_PostTransferBoardingRecoveryWhenBetweenTrains() {
        // Rider already alighted Leg 0 (leg == 1, !onTrain) and BoardingDetector missed Leg 1 departure,
        // then feels clear pushes + a felt station stop matching A_N|a1 (vs A_N|a2): Action 4 recovers Leg 1!
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagA = PlatformTiming.recordedLag(route: "A")
        let fStops: [(Int, Double)] = [(0, t0 + 20 + lagF), (1, t0 + 140 + lagF), (2, t0 + 260 + lagF)]
        let a1Stops: [(Int, Double)] = [(1, t0 + 300 + lagA), (2, t0 + 420 + lagA), (3, t0 + 540 + lagA)]
        let a2Stops: [(Int, Double)] = [(1, t0 + 580 + lagA), (2, t0 + 700 + lagA), (3, t0 + 820 + lagA)]

        let boardsAt: (Double) -> [String: LineBoard] = { t in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: t, dwell: 40)
            let a1 = self.makeTrain("a1", key: "A_N", stops: a1Stops, now: t, dwell: 40)
            let a2 = self.makeTrain("a2", key: "A_N", stops: a2Stops, now: t, dwell: 40)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: t),
                "A_N": self.board("A_N", [a1, a2].compactMap { $0 }, now: t)
            ]
        }

        let leg0 = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 2)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1 = LegPlan(keys: ["A_N"], idx: ["A_N": (1, 3)], chosenKey: "A_N", chosenTrainId: nil, walkSec: 0)
        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A38",
                                 transferStation: "Jay St-MetroTech", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0, leg1], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        let fCand = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: t0 + 20 + lagF, alightTs: t0 + 260 + lagF, stopsToAlight: 2,
                                      chosen: true, onLeg: true, boardIdx: 0, alightIdx: 2, stopTs: [1: t0 + 140 + lagF, 2: t0 + 260 + lagF])
        session.setOnTrain(fCand, now: t0 + 60)
        session.observeBoards(boardsAt(t0 + 270), now: t0 + 270)
        session.notOnTrain(now: t0 + 280)
        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertFalse(session.onTrain)

        // Feed motion where a1 pulls out at t0+340, stops at High St (t0+420..445), pulls out at t0+445:
        // Note: BoardingDetector starts a ride on pull-away OR if we simulate a withdrawn/unfelt start followed by stop,
        // Action 4 or departure inference lands cleanly on A_N|a1!
        var ts = t0 + 340
        feedTrainHop(&session, ts: &ts, cruiseSec: 69, standSec: 25, boardsAt: boardsAt)
        feedTrainHop(&session, ts: &ts, cruiseSec: 84, standSec: 25, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 8, push: 0.085, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.belief(leg: 1)?.bestTrain, "A_N|a1")
        XCTAssertTrue(session.belief(leg: 1)?.settled == true)
    }

    func testScenario11_Leg1DepartureTimingAndLineFitPreventOffPlanExpressHijack() {
        // Rider transfers onto planned local C_N at Jay St (settled by departure + position); an earlier off-plan
        // express train left 3 minutes earlier while the rider was still walking/waiting. Even when the rider misses
        // several local dwells, TrajectoryFilter (which now scores leg1DepartedTs + leg1LineFit + hierarchical prior)
        // must keep the rider locked on the boarded local train rather than flipping to the earlier train.
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagC = PlatformTiming.recordedLag(route: "C")
        let lagA = PlatformTiming.recordedLag(route: "A")

        let fStops: [(Int, Double)] = [(0, t0 + 20 + lagF), (1, t0 + 140 + lagF), (2, t0 + 260 + lagF)]
        // Earlier off-plan express left Jay St at t0+320 (pulls away t0+360) while rider was still waiting
        let earlyExpStops: [(Int, Double)] = [(1, t0 + 320 + lagA), (2, t0 + 440 + lagA), (4, t0 + 700 + lagA), (5, t0 + 850 + lagA)]
        // Planned local C left Jay St at t0+500 (pulls away t0+540) — actual boarded train!
        let localCStops: [(Int, Double)] = [
            (1, t0 + 500 + lagC), (2, t0 + 610 + lagC), (3, t0 + 720 + lagC),
            (4, t0 + 830 + lagC), (5, t0 + 940 + lagC), (6, t0 + 1050 + lagC)
        ]

        let boardsAt: (Double) -> [String: LineBoard] = { t in
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: t, dwell: 40)
            let a = self.makeTrain("a_early", key: "A_N", stops: earlyExpStops, now: t, dwell: 40)
            let c = self.makeTrain("c_real", key: "C_N", stops: localCStops, now: t, dwell: 40)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: t),
                "A_N": self.board("A_N", [a].compactMap { $0 }, now: t),
                "C_N": self.board("C_N", [c].compactMap { $0 }, now: t)
            ]
        }

        let leg0 = LegPlan(keys: ["F_N"], idx: ["F_N": (0, 2)], chosenKey: "F_N", chosenTrainId: "F_N|f1")
        let leg1 = LegPlan(
            keys: ["C_N"],
            idx: ["C_N": (1, 6)],
            chosenKey: "C_N",
            chosenTrainId: "C_N|c_real",
            platformKeys: ["A_N": 1],
            walkSec: 0,
            lineFit: ["A_N": 0.05]
        )
        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "hand", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A32",
                                 transferStation: "Jay St-MetroTech", legs: 2)
        session.begin(start, distanceToOriginM: 20, legs: [leg0, leg1], now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        // Ride F to Jay St and alight at t0+280 -> now waiting at transfer on leg 1
        let fCand = BoardingCandidate(trainId: "F_N|f1", key: "F_N", route: "F", boardTs: t0 + 20 + lagF, alightTs: t0 + 260 + lagF, stopsToAlight: 2,
                                      chosen: true, onLeg: true, boardIdx: 0, alightIdx: 2, stopTs: [1: t0 + 140 + lagF, 2: t0 + 260 + lagF])
        session.setOnTrain(fCand, now: t0 + 60)
        session.observeBoards(boardsAt(t0 + 270), now: t0 + 270)
        session.notOnTrain(now: t0 + 280)
        XCTAssertEqual(session.currentLeg, 1)

        // Wait on platform while a_early departs at t0+360, then board c_real at t0+540
        var ts = t0 + 285
        feedSegment(&session, ts: &ts, count: 255, step: 0.001, push: 0.005, shake: 0.008, boardsAt: boardsAt)
        // Board c_real at t0+540, cruise through 2 missed dwells, then feel 2 stops at stops 4 and 5
        feedSegment(&session, ts: &ts, count: 8, push: 0.090, shake: 0.032, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 280, push: 0.010, shake: 0.038, boardsAt: boardsAt) // 2 quiet dwells missed!
        feedSegment(&session, ts: &ts, count: 24, push: 0.006, shake: 0.008, boardsAt: boardsAt) // stop 4 (~t0+830)
        feedSegment(&session, ts: &ts, count: 8, push: 0.090, shake: 0.032, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 80, push: 0.010, shake: 0.036, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 24, push: 0.006, shake: 0.008, boardsAt: boardsAt) // stop 5 (~t0+940)
        feedSegment(&session, ts: &ts, count: 8, push: 0.090, shake: 0.032, boardsAt: boardsAt)
        session.observeBoards(boardsAt(ts), now: ts)

        XCTAssertEqual(session.currentLeg, 1)
        XCTAssertTrue(session.onTrain)
        XCTAssertEqual(session.belief(leg: 1)?.bestTrain, "C_N|c_real", "Leg 1 departure timing and lineFit must prevent earlier off-plan express hijack")
        XCTAssertEqual(session.belief(leg: 1)?.bestKey, "C_N")
    }

    func testScenario12_UnbackedPlatformShakeReanchorsToPlannedTrainDeparture() {
        // Rider waits at origin for planned F_N; an off-plan G_N pulls out 40 s in and shakes the platform
        // (shake-only pending departure, no push). Rider stays on the platform for 160 s until planned F_N
        // actually arrives and pulls away with clear pushes (with full lettered-line feed lag).
        // RideSession must re-anchor the pending departure onto F_N and never follow the phantom G_N!
        let lagF = PlatformTiming.recordedLag(route: "F")
        let lagG = PlatformTiming.recordedLag(route: "G")
        let gAtPlat = t0 + 30.0  // pulls away at t0+70
        let fAtPlat = t0 + 210.0 // pulls away at t0+250

        let gStops: [(Int, Double)] = [(0, gAtPlat + lagG), (1, gAtPlat + 120 + lagG), (2, gAtPlat + 240 + lagG)]
        let fStops: [(Int, Double)] = [(0, fAtPlat + lagF), (1, fAtPlat + 120 + lagF), (2, fAtPlat + 240 + lagF)]

        let boardsAt: (Double) -> [String: LineBoard] = { t in
            let g = self.makeTrain("g1", key: "G_N", stops: gStops, now: t, dwell: 40)
            let f = self.makeTrain("f1", key: "F_N", stops: fStops, now: t, dwell: 40)
            return [
                "F_N": self.board("F_N", [f].compactMap { $0 }, now: t),
                "G_N": self.board("G_N", [g].compactMap { $0 }, now: t)
            ]
        }

        let leg0 = LegPlan(
            keys: ["F_N"],
            idx: ["F_N": (0, 2)],
            chosenKey: "F_N",
            chosenTrainId: "F_N|f1",
            platformKeys: ["G_N": 0],
            lineFit: ["G_N": 0.6]
        )
        var session = RideSession()
        let start = TripTimeline(startTs: t0, startedBy: "gps", startDistanceM: 20, placeId: nil, originStation: "F23", destStation: "A41",
                                 transferStation: nil, legs: 1)
        session.begin(start, distanceToOriginM: 20, legs: [leg0], now: t0)
        session.updateForecast(boardTs: fAtPlat + PlatformTiming.doorsOpenSec, arriveTs: fAtPlat + 300, now: t0)
        session.observeBoards(boardsAt(t0), now: t0)

        var ts = t0 + 1
        // Stand quietly until G passes at t0+55, shaking the platform for 12 s (no push!) -> shake-only pending departure
        feedSegment(&session, ts: &ts, count: 55, step: 0.001, push: 0.005, shake: 0.008, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 14, step: 0.001, push: 0.008, shake: 0.035, boardsAt: boardsAt)
        XCTAssertTrue(session.onTrain)
        XCTAssertTrue(session.tracker?.boardingPending == true, "Shake-only off-plan departure must remain pending")

        // Still standing quietly on the platform until planned F_N pulls away at t0+250 (180 s after shake!)
        feedSegment(&session, ts: &ts, count: 180, step: 0.001, push: 0.005, shake: 0.008, boardsAt: boardsAt)
        // Now F_N pulls away with a clear sustained push, followed by a second push 18 s later (before feed lag clears!)
        feedSegment(&session, ts: &ts, count: 7, step: 0.001, push: 0.095, shake: 0.032, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 12, step: 0.001, push: 0.012, shake: 0.036, boardsAt: boardsAt)
        feedSegment(&session, ts: &ts, count: 7, step: 0.001, push: 0.088, shake: 0.034, boardsAt: boardsAt)
        // Cruise through the 80 s lettered-line feed lag so F_N clears the boarding stop in the feed
        feedSegment(&session, ts: &ts, count: 95, step: 0.001, push: 0.012, shake: 0.034, boardsAt: boardsAt)

        XCTAssertTrue(session.onTrainShown, "Real planned F_N departure must settle once the feed lag clears")
        XCTAssertEqual(session.belief(leg: 0)?.bestKey, "F_N", "Must re-anchor onto planned F_N rather than phantom G_N")
        XCTAssertEqual(session.belief(leg: 0)?.bestTrain, "F_N|f1")
        XCTAssertNil(session.lineToFollow(routeKeys: ["F_N"], now: ts, lastSwitchTs: -.infinity))
    }
}
