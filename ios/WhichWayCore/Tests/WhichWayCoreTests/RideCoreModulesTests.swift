import XCTest
@testable import WhichWayCore

final class RideCoreModulesTests: XCTestCase {

    // MARK: - Helpers

    private func makeCandidate(
        id: String,
        key: String,
        route: String,
        boardTs: Double,
        boardIdx: Int = 0,
        alightIdx: Int? = nil,
        alightTs: Double? = nil,
        stopTs: [Int: Double] = [:],
        chosen: Bool = false,
        onLeg: Bool = true,
        samePlatform: Bool = true,
        progressIdx: Int? = nil
    ) -> BoardingCandidate {
        BoardingCandidate(
            trainId: id,
            key: key,
            route: route,
            boardTs: boardTs,
            alightTs: alightTs,
            stopsToAlight: alightIdx.map { $0 - boardIdx },
            chosen: chosen,
            onLeg: onLeg,
            boardIdx: boardIdx,
            alightIdx: alightIdx,
            stoppedAtBoardTs: nil,
            stopTs: stopTs,
            progressIdx: progressIdx,
            samePlatform: samePlatform,
            stoodAt: [:],
            atOrigin: false
        )
    }

    private func feedSegment(
        _ hmm: inout RideMotionHMM,
        startTs: Double,
        count: Int,
        step: Double = 0.002,
        push: Double = 0.015,
        shake: Double = 0.030,
        gyroRMS: Double? = nil,
        pushCoherence: Double? = nil,
        trainBandRatio: Double? = nil,
        relAltitude: ((Int) -> Double)? = nil,
        stepCadence: Double? = nil
    ) -> Double {
        for i in 0..<count {
            let ts = startTs + Double(i)
            hmm.feed(MotionInput(
                ts: ts,
                stepEnergy: step,
                pushG: push,
                shakeG: shake,
                gyroRMS: gyroRMS,
                pushCoherence: pushCoherence,
                trainBandRatio: trainBandRatio,
                relAltitudeM: relAltitude?(i),
                stepCadence: stepCadence
            ))
        }
        return startTs + Double(count)
    }

    // MARK: - 1. RideMotionHMM Tests

    func testHMMDetectsStopsOnNoisyCarWhereLegacyFixedRuleIsBlind() {
        // Subway car with 0.045g standing shake (legacy shakeG < 0.02 rule detects 0 stops) and 0.068g cruising shake.
        var hmm = RideMotionHMM()
        var t = 1000.0
        // Pull-away 1
        t = feedSegment(&hmm, startTs: t, count: 6, push: 0.085, shake: 0.068)
        // Cruise 1 (30s)
        t = feedSegment(&hmm, startTs: t, count: 30, push: 0.028, shake: 0.068)
        // Station stop 1 (24s, noisy car floor = 0.045g!)
        let stop1Expected = t
        t = feedSegment(&hmm, startTs: t, count: 24, push: 0.010, shake: 0.045)
        // Pull-away 2
        t = feedSegment(&hmm, startTs: t, count: 6, push: 0.090, shake: 0.068)
        // Cruise 2 (35s)
        t = feedSegment(&hmm, startTs: t, count: 35, push: 0.030, shake: 0.070)
        // Station stop 2 (22s, noisy car floor = 0.044g!)
        let stop2Expected = t
        t = feedSegment(&hmm, startTs: t, count: 22, push: 0.011, shake: 0.044)
        // Pull-away 3
        _ = feedSegment(&hmm, startTs: t, count: 6, push: 0.088, shake: 0.068)

        XCTAssertEqual(hmm.detectedStops.count, 2, "Adaptive relative-shake detector should find both stops on a 0.045g car")
        XCTAssertEqual(hmm.detectedStops[0].startTs, stop1Expected, accuracy: 4.0)
        XCTAssertEqual(hmm.detectedStops[1].startTs, stop2Expected, accuracy: 4.0)
        XCTAssertGreaterThan(hmm.onTrainProbability, 0.70)
    }

    func testHMMStrictlyRejectsLongCruisingStretchBetweenPushes() {
        // Per CV validation: a 50s cruising stretch with high shake between two pushes must NOT become a false stop.
        var hmm = RideMotionHMM()
        var t = 2000.0
        t = feedSegment(&hmm, startTs: t, count: 6, push: 0.085, shake: 0.065)
        // 50s of quiet-push cruising with full cruising shake (0.065g)
        t = feedSegment(&hmm, startTs: t, count: 50, push: 0.015, shake: 0.065)
        // Second push (e.g., track grade acceleration)
        _ = feedSegment(&hmm, startTs: t, count: 6, push: 0.085, shake: 0.065)

        XCTAssertEqual(hmm.detectedStops.count, 0, "Long cruising stretch with high shake must be rejected regardless of duration")
    }

    func testHMMPocketJostleRejectionAndTelemetryGate() {
        var hmm = RideMotionHMM()
        var t = 3000.0
        // Stand on platform
        t = feedSegment(&hmm, startTs: t, count: 15, step: 0.001, push: 0.008, shake: 0.006, gyroRMS: 0.05, pushCoherence: 0.25, stepCadence: 0.0)
        XCTAssertEqual(hmm.dominantState, .stillPlatform)

        // High-gyro, low-coherence pocket jostle with 0.09g apparent push must be rejected!
        let jostleInput = MotionInput(
            ts: t, stepEnergy: 0.002, pushG: 0.090, shakeG: 0.035,
            gyroRMS: 1.8, pushCoherence: 0.30, trainBandRatio: 0.20, stepCadence: 0.0
        )
        XCTAssertFalse(hmm.isClearTrainPush(jostleInput))
        t = feedSegment(&hmm, startTs: t, count: 6, step: 0.002, push: 0.090, shake: 0.035, gyroRMS: 1.8, pushCoherence: 0.30)
        XCTAssertTrue(hmm.clearPushTimes.isEmpty, "Pocket jostles must not emit clear train pushes")
        XCTAssertNotEqual(hmm.dominantState, .trainPush)

        // High step cadence boosts walking
        t = feedSegment(&hmm, startTs: t, count: 6, step: 0.010, push: 0.020, shake: 0.020, trainBandRatio: 0.20, stepCadence: 1.6)
        XCTAssertEqual(hmm.dominantState, .walking)

        // Clean unidirectional train push followed by high train-band cruising
        t = feedSegment(&hmm, startTs: t, count: 5, step: 0.001, push: 0.085, shake: 0.045, gyroRMS: 0.12, pushCoherence: 0.88, trainBandRatio: 0.72, stepCadence: 0.0)
        XCTAssertEqual(hmm.clearPushTimes.count, 1)
        XCTAssertEqual(hmm.dominantState, .trainPush)

        _ = feedSegment(&hmm, startTs: t, count: 10, step: 0.001, push: 0.022, shake: 0.055, gyroRMS: 0.10, pushCoherence: 0.40, trainBandRatio: 0.78, stepCadence: 0.0)
        XCTAssertEqual(hmm.dominantState, .trainCruise)
        XCTAssertGreaterThan(hmm.onTrainProbability, 0.75)
    }

    func testHMMRefractoryMergesCruisingLullIntoStrongerStop() {
        var hmm = RideMotionHMM()
        var t = 4000.0
        // Initial pull-away + cruise to establish 0.065g cruising shake
        t = feedSegment(&hmm, startTs: t, count: 6, push: 0.085, shake: 0.065)
        t = feedSegment(&hmm, startTs: t, count: 20, push: 0.035, shake: 0.065)
        // Brief 11s weaker lull (slightly lower shake) followed by braking push
        t = feedSegment(&hmm, startTs: t, count: 11, push: 0.012, shake: 0.050)
        t = feedSegment(&hmm, startTs: t, count: 4, push: 0.075, shake: 0.055)
        // Real station stop 15s later (25s long, very quiet 0.014g shake) — within 45s refractory of the lull
        let realStopStart = t
        t = feedSegment(&hmm, startTs: t, count: 25, push: 0.008, shake: 0.014)
        // Pull-away out of station
        _ = feedSegment(&hmm, startTs: t, count: 5, push: 0.090, shake: 0.065)

        XCTAssertEqual(hmm.detectedStops.count, 1, "45s refractory should keep only the higher-scoring real stop")
        XCTAssertEqual(hmm.detectedStops[0].startTs, realStopStart, accuracy: 4.0)
        XCTAssertGreaterThan(hmm.detectedStops[0].durationSec, 20.0)
    }

    func testHMMBarometerShiftDetectionAndOfflineHoldTimer() {
        var hmm = RideMotionHMM()
        var t = 5000.0

        // 1. Descend 6.0m into subway over 12s
        t = feedSegment(&hmm, startTs: t, count: 13, step: 0.04, push: 0.01, shake: 0.01, relAltitude: { i in -0.5 * Double(i) })
        // Flat on platform for 5s
        t = feedSegment(&hmm, startTs: t, count: 5, step: 0.001, push: 0.008, shake: 0.006, relAltitude: { _ in -6.0 })
        XCTAssertEqual(hmm.altitudeShifts.count, 1)
        XCTAssertEqual(hmm.altitudeShifts[0].kind, .descendToSubway)
        XCTAssertEqual(hmm.altitudeShifts[0].deltaMeters, -6.0, accuracy: 0.2)

        // 2. Flat cross-platform noise (< 1.5m) emits no new shift
        t = feedSegment(&hmm, startTs: t, count: 12, step: 0.002, push: 0.01, shake: 0.008, relAltitude: { i in -6.0 + 0.4 * sin(Double(i)) })
        XCTAssertEqual(hmm.altitudeShifts.count, 1)

        // 3. Mezzanine level change (-3.0m) emits .levelChange
        t = feedSegment(&hmm, startTs: t, count: 11, step: 0.04, push: 0.01, shake: 0.01, relAltitude: { i in -6.0 - 0.3 * Double(i) })
        t = feedSegment(&hmm, startTs: t, count: 5, step: 0.001, push: 0.008, shake: 0.006, relAltitude: { _ in -9.0 })
        XCTAssertEqual(hmm.altitudeShifts.count, 2)
        XCTAssertEqual(hmm.altitudeShifts[1].kind, .levelChange)
        XCTAssertTrue(hmm.altitudeShifts[1].isLevelChange)

        // 4. Ride + unplanned 60s tunnel hold on noisy 0.045g car
        t = feedSegment(&hmm, startTs: t, count: 6, push: 0.09, shake: 0.068, relAltitude: { _ in -9.0 })
        t = feedSegment(&hmm, startTs: t, count: 20, push: 0.03, shake: 0.068, relAltitude: { _ in -9.0 })
        t = feedSegment(&hmm, startTs: t, count: 60, push: 0.01, shake: 0.045, relAltitude: { _ in -9.0 })
        let stand = hmm.isCurrentlyStandingAtStation(now: t)
        XCTAssertNotNil(stand)
        XCTAssertGreaterThanOrEqual(hmm.offlineHoldElapsedSec(now: t), 55.0)

        // 5. Ascend +6.0m to street (walking clears hold and triggers .ascendToStreet)
        t = feedSegment(&hmm, startTs: t, count: 13, step: 0.05, push: 0.01, shake: 0.01, relAltitude: { i in -9.0 + 0.5 * Double(i) })
        XCTAssertEqual(hmm.offlineHoldElapsedSec(now: t), 0.0)
        XCTAssertEqual(hmm.altitudeShifts.last?.kind, .ascendToStreet)
        XCTAssertGreaterThanOrEqual(hmm.recentAltitudeDeltaM ?? 0.0, 4.0)
    }

    func testHMMWeightsCodableAndMotionSecondConvenienceInit() throws {
        let data = try JSONEncoder().encode(MotionHMMWeights.default)
        let decoded = try JSONDecoder().decode(MotionHMMWeights.self, from: data)
        XCTAssertEqual(decoded, MotionHMMWeights.default)
        XCTAssertTrue(decoded.isValid)

        var hmm = RideMotionHMM(weights: decoded)
        let legacy = MotionSecond(ts: 100.0, stepEnergy: 0.001, pushG: 0.008, shakeG: 0.006)
        let upd = hmm.feed(legacy)
        XCTAssertEqual(upd.stateProbs.count, 5)
        XCTAssertEqual(upd.stateProbs.reduce(0, +), 1.0, accuracy: 1e-9)
    }

    // MARK: - 2. PersonalRideProfile Tests

    func testPersonalRideProfileCorridorPriorWeightingAndCorridorLineSet() {
        var profile = PersonalRideProfile()
        let now = 1_750_000_000.0
        let day = 86400.0

        // Morning weekday commutes: F_N -> change at Jay St onto A_N (3x, 1 confirmed) or C_N (2x)
        profile.records = [
            CorridorRecord(origin: "F24", dest: "A28", leg0Key: "F_N", transferStation: "Jay St-MetroTech", leg1Key: "A_N", hour: 8.5, weekday: 2, ts: now - 1 * day, confirmedByRider: true),
            CorridorRecord(origin: "F24", dest: "A28", leg0Key: "F_N", transferStation: "Jay St-MetroTech", leg1Key: "A_N", hour: 8.7, weekday: 3, ts: now - 3 * day, confirmedByRider: false),
            CorridorRecord(origin: "F24", dest: "A28", leg0Key: "F_N", transferStation: "Jay St-MetroTech", leg1Key: "C_N", hour: 8.6, weekday: 4, ts: now - 5 * day, confirmedByRider: false),
            CorridorRecord(origin: "F24", dest: "A28", leg0Key: "F_N", transferStation: "Jay St-MetroTech", leg1Key: "C_N", hour: 8.4, weekday: 5, ts: now - 8 * day, confirmedByRider: false),
            // One older weekend/evening ride via W 4 St onto E_N (120 days ago = 2 half-lives -> 0.25x recency, 0.4x weekend, 0.25x hour)
            CorridorRecord(origin: "F24", dest: "A28", leg0Key: "G_N", transferStation: "W 4 St-Wash Sq", leg1Key: "E_N", hour: 20.0, weekday: 1, ts: now - 120 * day, confirmedByRider: false),
        ]

        let prior = profile.corridorPrior(origin: "F24", dest: "A28", hour: 8.5, weekday: 2, now: now)
        XCTAssertGreaterThan(prior.totalWeight, 3.5)
        XCTAssertGreaterThan(prior.leg0Share("F_N"), 0.85)
        XCTAssertGreaterThan(prior.transferStationShare("Jay St-MetroTech"), 0.85)
        XCTAssertLessThan(prior.transferStationShare("W 4 St-Wash Sq"), 0.15)
        XCTAssertEqual(prior.transferCorridorLines["Jay St-MetroTech"], Set(["A_N", "C_N"]))
        XCTAssertTrue(prior.isInTransferCorridor(at: "Jay St-MetroTech", key: "A_N"))
        XCTAssertTrue(prior.isInTransferCorridor(at: "Jay St-MetroTech", key: "C_N"))
        XCTAssertFalse(prior.isInTransferCorridor(at: "Jay St-MetroTech", key: "E_N"))

        // Confirmed ride carries 1.5x weight vs identical unconfirmed ride
        let wConf = profile.recordWeight(profile.records[0], hour: 8.5, weekday: 2, now: now)
        var unconf = profile.records[0]; unconf.confirmedByRider = false
        let wUnconf = profile.recordWeight(unconf, hour: 8.5, weekday: 2, now: now)
        XCTAssertEqual(wConf / wUnconf, 1.5, accuracy: 1e-6)
    }

    func testPersonalRideProfileLagShrinkageSignaturesMigrationAndCodable() throws {
        var profile = PersonalRideProfile()
        // F default recordedLag is 80s; observe 100s (+20s residual) repeatedly -> shrinks smoothly toward +20s
        profile.recordRouteLag(route: "F", observedLagSec: 100.0)
        let after1 = profile.routeLagOffsetSec(route: "F")
        XCTAssertGreaterThan(after1, 4.0)
        XCTAssertLessThan(after1, 7.0) // 20 * (1 / 4) = 5.0

        for _ in 0..<8 { profile.recordRouteLag(route: "F", observedLagSec: 100.0) }
        let after9 = profile.routeLagOffsetSec(route: "F")
        XCTAssertGreaterThan(after9, 13.0)
        XCTAssertLessThanOrEqual(after9, 20.0)

        // Outlier +400s lag is clipped to +35s max bound
        var outlierProfile = PersonalRideProfile()
        for _ in 0..<20 { outlierProfile.recordRouteLag(route: "A", observedLagSec: 500.0) }
        XCTAssertLessThanOrEqual(outlierProfile.routeLagOffsetSec(route: "A"), 35.0)

        // Transfer signature + sensor baseline bounds
        profile.recordTransferSignature(station: "W 4 St-Wash Sq", stops: "D20>A32", walkSec: 52.0, absAltitudeM: 4.8)
        let sig = profile.transferSignature(station: "W 4 St-Wash Sq", stops: "D20>A32")
        XCTAssertEqual(sig?.walkSec ?? 0, 52.0, accuracy: 0.1)
        XCTAssertEqual(sig?.absAltitudeM ?? 0, 4.8, accuracy: 0.1)

        profile.updateSensorBaselines(quietShake: 0.99, walkStep: 5.0, pushAmp: 9.0)
        XCTAssertLessThanOrEqual(profile.quietShakeFloor, 0.055)
        XCTAssertLessThanOrEqual(profile.walkStepEnergy, 0.250)
        XCTAssertLessThanOrEqual(profile.pushAmplitude, 0.160)

        // Codable round-trip + empty JSON backward-compatibility
        let encoded = try JSONEncoder().encode(profile)
        let decoded = try JSONDecoder().decode(PersonalRideProfile.self, from: encoded)
        XCTAssertEqual(decoded, profile)

        let emptyDecoded = try JSONDecoder().decode(PersonalRideProfile.self, from: Data("{}".utf8))
        XCTAssertEqual(emptyDecoded.records.count, 0)
        XCTAssertEqual(emptyDecoded.quietShakeFloor, PersonalRideProfile.defaultQuietShakeFloor)

        // Migration from legacy RouteHabits
        let habits = RouteHabits(rides: [
            RouteRide(
                origin: "F24", dest: "A28", transfer: "Jay St-MetroTech",
                legs: [RiddenLeg(leg: 0, key: "F_N", from: "F24"), RiddenLeg(leg: 1, key: "A_N", from: "Jay St-MetroTech")],
                ts: 1_750_000_000, hour: 8.5, weekday: 2
            )
        ])
        let migrated = PersonalRideProfile.fromRouteHabits(habits)
        XCTAssertEqual(migrated.records.count, 1)
        XCTAssertEqual(migrated.records[0].leg0Key, "F_N")
        XCTAssertEqual(migrated.records[0].transferStation, "Jay St-MetroTech")
        XCTAssertEqual(migrated.records[0].leg1Key, "A_N")
    }

    // MARK: - 3. OnlineTripCalibrator Tests

    func testOnlineTripCalibratorKalmanConvergenceAndOutlierResistance() {
        var cal = OnlineTripCalibrator(personalRouteLagOffset: 0.0)
        // Route F base lag = 80s; true feed lag on this trip = 100s (+20s residual)
        for _ in 0..<8 {
            cal.observeLag(observedLagSec: 100.0, route: "F")
        }
        XCTAssertGreaterThan(cal.lagOffsetSec, 17.5)
        XCTAssertLessThanOrEqual(cal.lagOffsetSec, 20.1)

        // Adjusted platform time subtracts (80 + lagOffsetSec)
        let beforeOutlier = cal.lagOffsetSec
        XCTAssertEqual(cal.adjustedPlatformTs(feedTs: 1100.0, route: "F"), 1100.0 - 80.0 - beforeOutlier, accuracy: 0.01)
        XCTAssertEqual(cal.adjustedPullAwayTs(feedTs: 1100.0, route: "F"), 1100.0 - 80.0 - beforeOutlier + PlatformTiming.dwellSec, accuracy: 0.01)

        // Single extreme +350s glitch shifts lagOffsetSec by at most gain * (35 - current) (~4.3s)
        cal.observeLag(observedLagSec: 450.0, route: "F")
        XCTAssertLessThan(cal.lagOffsetSec - beforeOutlier, 6.0)
        XCTAssertLessThanOrEqual(cal.lagOffsetSec, 40.0)
    }

    func testOnlineTripCalibratorOfflineHoldAppliesRemainingHoldAndAvoidsDoubleCount() throws {
        // Build a ClientModel with explicit hold_survival curve via JSON decoding
        let json = """
        {
          "version": 4,
          "hold_survival": {
            "elapsed": [0, 60, 120, 300],
            "n": [500, 400, 250, 100],
            "expected": [240, 210, 180, 150],
            "p50": [150, 130, 110, 90],
            "p90": [540, 480, 420, 360],
            "clears_2min": [0.40, 0.45, 0.50, 0.55],
            "n_holds": 500
          }
        }
        """
        let model = try JSONDecoder().decode(ClientModel.self, from: Data(json.utf8))
        let rem60 = model.remainingHold(elapsed: 60.0)
        XCTAssertEqual(rem60.expected, 210.0, accuracy: 0.1)

        var cal = OnlineTripCalibrator()
        cal.setFeltHold(seconds: 60.0)

        // Case 1: Feed has NOT reflected the hold (baseArriveTs == feedArriveTs == 1600)
        let adj = cal.adjustArrival(
            baseArriveTs: 1600.0,
            baseLoTs: 1540.0,
            baseHiTs: 1700.0,
            feedArriveTs: 1600.0,
            now: 1000.0,
            clientModel: model,
            route: "F"
        )
        XCTAssertEqual(adj.source, "onboard-hold")
        XCTAssertEqual(adj.arriveTs, 1600.0 + 210.0, accuracy: 1.0)
        XCTAssertEqual(adj.loTs, 1540.0 + 130.0, accuracy: 1.0)
        XCTAssertEqual(adj.hiTs, 1700.0 + 480.0, accuracy: 1.0)
        XCTAssertLessThanOrEqual(adj.loTs, adj.arriveTs)
        XCTAssertLessThanOrEqual(adj.arriveTs, adj.hiTs)

        // Case 2: Predictor already baked +220s hold cushion into baseArriveTs vs feedArriveTs -> no double count
        let alreadyReflected = cal.adjustArrival(
            baseArriveTs: 1820.0,
            baseLoTs: 1740.0,
            baseHiTs: 2100.0,
            feedArriveTs: 1600.0,
            now: 1000.0,
            clientModel: model,
            route: "F"
        )
        XCTAssertEqual(alreadyReflected.arriveTs, 1820.0, accuracy: 1.0)
    }

    // MARK: - 4. TrajectoryFilter Tests (Scenarios a–g)

    func testScenarioA_ZeroStepCrossPlatformTransferOntoStandingTrainLocksOntoExactLeg1() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 } // work cleanly in platform-aligned seconds

        // F train departs origin at t=1000 (boardTs = 960 -> pullAway = 1000), arrives W 4 St (idx 3) at 1300 (feed 1282)
        let fTrain = makeCandidate(
            id: "F_N|t1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, alightIdx: 3, alightTs: 1282,
            stopTs: [1: 1082, 2: 1182, 3: 1282, 4: 1382, 5: 1482],
            chosen: true, onLeg: true
        )
        // Standing A_now pulls out of W 4 St at t=1315 (15s after F arrives! boardTs = 1275 -> pullAway = 1315)
        let aNow = makeCandidate(
            id: "A_N|now", key: "A_N", route: "A",
            boardTs: 1275, boardIdx: 10, alightIdx: 12, alightTs: 1602,
            stopTs: [11: 1442, 12: 1602], // stops at 1460, 1620
            chosen: true, onLeg: true
        )
        // Later A_later pulls out at t=1495 (boardTs = 1455 -> pullAway = 1495)
        let aLater = makeCandidate(
            id: "A_N|later", key: "A_N", route: "A",
            boardTs: 1455, boardIdx: 10, alightIdx: 12, alightTs: 1782,
            stopTs: [11: 1622, 12: 1782], // stops at 1640, 1800
            chosen: false, onLeg: true
        )

        let plannedW4 = TrajectoryTransferOption(
            station: "W 4 St-Wash Sq",
            stopIdx: 3,
            acrossPlatform: true,
            plannedWalkSec: 0,
            isPlanned: true,
            leg1Candidates: [aNow, aLater],
            plannedLeg1Keys: ["A_N", "C_N"]
        )

        // Rider takes ZERO steps onto standing A_now; feels stops on F (1100, 1200) then on A_now (1462, 1618)
        let evidence = TrajectoryEvidence(
            now: 1660,
            leg0DepartedTs: 1002,
            feltStops: [
                DetectedStationStop(startTs: 1100, endTs: 1122, durationSec: 22, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1202, endTs: 1224, durationSec: 22, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1462, endTs: 1484, durationSec: 22, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1618, endTs: 1640, durationSec: 22, confidence: 0.90, commotion: 0.1),
            ],
            walkBursts: [] // zero steps!
        )

        let post = filter.evaluate(leg0Candidates: [fTrain], transferOptions: [plannedW4], evidence: evidence)
        if case .transferred(let l0, let st, _, _, let l1, let planned) = post.bestHypothesis {
            XCTAssertEqual(l0.trainId, "F_N|t1")
            XCTAssertEqual(st, "W 4 St-Wash Sq")
            XCTAssertEqual(l1.trainId, "A_N|now")
            XCTAssertTrue(planned)
        } else {
            XCTFail("Expected .transferred onto standing A_N|now, got \(post.bestHypothesis)")
        }
        XCTAssertEqual(post.bestTransfer?.leg1?.trainId, "A_N|now")
        XCTAssertGreaterThan(post.confidence, 0.80)
        XCTAssertGreaterThan(post.leg1TrainProbs["A_N|now"] ?? 0, 0.80)
    }

    func testScenarioB_EarlyCrossPlatformTransferAtJayStDetectedAutomatically() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 }

        // Plan: F to W 4 St (idx 5, t=1550). Rider actually steps across at Jay St (idx 2, t=1200) onto A_early!
        let fTrain = makeCandidate(
            id: "F_N|t1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, alightIdx: 5, alightTs: 1532,
            stopTs: [1: 1082, 2: 1182, 3: 1262, 4: 1362, 5: 1532], // Jay=1200, York=1280, E Bway=1380, W4=1550
            chosen: true, onLeg: true
        )
        // Early A at Jay St pulls out at 1215 (boardTs=1175), stops at High=1315, Fulton=1470
        let aEarly = makeCandidate(
            id: "A_N|jay", key: "A_N", route: "A",
            boardTs: 1175, boardIdx: 20, alightIdx: 25, alightTs: 1782,
            stopTs: [21: 1297, 22: 1452], // stops at 1315, 1470
            chosen: false, onLeg: true
        )

        let jayOpt = TrajectoryTransferOption(
            station: "Jay St-MetroTech",
            stopIdx: 2,
            acrossPlatform: true,
            plannedWalkSec: 0,
            isPlanned: false,
            leg1Candidates: [aEarly],
            plannedLeg1Keys: ["A_N", "C_N"]
        )
        let w4Opt = TrajectoryTransferOption(
            station: "W 4 St-Wash Sq",
            stopIdx: 5,
            acrossPlatform: true,
            plannedWalkSec: 0,
            isPlanned: true,
            leg1Candidates: [],
            plannedLeg1Keys: ["A_N", "C_N"]
        )

        // Personal corridor prior reflects rider usually transfers early at Jay St onto {A_N, C_N}
        let prior = CorridorPrior(
            leg0Shares: ["F_N": 0.95],
            transferStationShares: ["Jay St-MetroTech": 0.85, "W 4 St-Wash Sq": 0.15],
            transferLineShares: ["Jay St-MetroTech": ["A_N": 0.60, "C_N": 0.40]],
            transferCorridorLines: ["Jay St-MetroTech": ["A_N", "C_N"]],
            totalWeight: 6.0
        )

        // Rider feels Jay St stop (1200) and then A_early stops at High St (1317) and Fulton (1468) with zero steps!
        let evidence = TrajectoryEvidence(
            now: 1500,
            leg0DepartedTs: 1000,
            feltStops: [
                DetectedStationStop(startTs: 1100, endTs: 1122, durationSec: 22, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1200, endTs: 1220, durationSec: 20, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1317, endTs: 1338, durationSec: 21, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1468, endTs: 1490, durationSec: 22, confidence: 0.90, commotion: 0.1),
            ],
            clearPushTimes: [1216],
            walkBursts: [],
            personalPrior: prior
        )

        let post = filter.evaluate(leg0Candidates: [fTrain], transferOptions: [jayOpt, w4Opt], evidence: evidence)
        if case .transferred(_, let st, _, _, let l1, let planned) = post.bestHypothesis {
            XCTAssertEqual(st, "Jay St-MetroTech")
            XCTAssertEqual(l1.trainId, "A_N|jay")
            XCTAssertFalse(planned)
        } else {
            XCTFail("Expected early transfer at Jay St onto A_N|jay, got \(post.bestHypothesis)")
        }
        XCTAssertGreaterThan(post.transferProbability(at: "Jay St-MetroTech"), 0.80)
    }

    func testScenarioC_ExpressVsLocalDisambiguationOnLeg0AndLeg1() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 }

        // Leg 0: Local C makes 4 stops (1120, 1240, 1360, 1480); Express A makes 2 stops (1240, 1480)
        let localC = makeCandidate(
            id: "C_N|1", key: "C_N", route: "C",
            boardTs: 960, boardIdx: 0,
            stopTs: [1: 1102, 2: 1222, 3: 1342, 4: 1462],
            chosen: false, onLeg: true
        )
        let expressA = makeCandidate(
            id: "A_N|1", key: "A_N", route: "A",
            boardTs: 960, boardIdx: 0,
            stopTs: [2: 1222, 4: 1462],
            chosen: true, onLeg: true
        )

        // Sub-case 1: Rider feels all 4 local stops -> Local C crushes Express A despite Express A being chosen!
        let localEv = TrajectoryEvidence(
            now: 1520,
            leg0DepartedTs: 1000,
            feltStops: [
                DetectedStationStop(startTs: 1122, endTs: 1142, durationSec: 20, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1241, endTs: 1261, durationSec: 20, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1358, endTs: 1378, durationSec: 20, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1481, endTs: 1501, durationSec: 20, confidence: 0.90, commotion: 0.1),
            ]
        )
        let postLocal = filter.evaluate(leg0Candidates: [expressA, localC], evidence: localEv)
        XCTAssertEqual(postLocal.bestHypothesis, .leg0(train: localC))
        XCTAssertGreaterThan(postLocal.leg0TrainProbs["C_N|1"] ?? 0, 0.95)

        // Sub-case 2: Rider feels only the 2 express stops (no local stops) -> Express A wins!
        let expressEv = TrajectoryEvidence(
            now: 1520,
            leg0DepartedTs: 1000,
            feltStops: [
                DetectedStationStop(startTs: 1242, endTs: 1262, durationSec: 20, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1479, endTs: 1499, durationSec: 20, confidence: 0.90, commotion: 0.1),
            ]
        )
        let postExpress = filter.evaluate(leg0Candidates: [expressA, localC], evidence: expressEv)
        XCTAssertEqual(postExpress.bestHypothesis, .leg0(train: expressA))
        XCTAssertGreaterThan(postExpress.leg0TrainProbs["A_N|1"] ?? 0, 0.80)

        // Sub-case 3: Leg 1 Express vs Local disambiguation after a transfer
        let fLeg0 = makeCandidate(
            id: "F_N|1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, alightIdx: 1, alightTs: 1182,
            stopTs: [1: 1182, 2: 1600], chosen: true, onLeg: true
        )
        let leg1Express = makeCandidate(
            id: "A_N|exp", key: "A_N", route: "A",
            boardTs: 1180, boardIdx: 5, // pulls away at 1220
            stopTs: [7: 1402], // 1 stop at 1420
            chosen: true, onLeg: true
        )
        let leg1Local = makeCandidate(
            id: "C_N|loc", key: "C_N", route: "C",
            boardTs: 1180, boardIdx: 5, // pulls away at 1220
            stopTs: [6: 1302, 7: 1402, 8: 1502], // 3 stops: 1320, 1420, 1520
            chosen: false, onLeg: true
        )
        let xferOpt = TrajectoryTransferOption(
            station: "Jay St-MetroTech", stopIdx: 1, acrossPlatform: true, isPlanned: true,
            leg1Candidates: [leg1Express, leg1Local], plannedLeg1Keys: ["A_N", "C_N"]
        )
        let leg1Ev = TrajectoryEvidence(
            now: 1550,
            leg0DepartedTs: 1000,
            feltStops: [
                DetectedStationStop(startTs: 1200, endTs: 1218, durationSec: 18, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1322, endTs: 1342, durationSec: 20, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1419, endTs: 1440, durationSec: 21, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1521, endTs: 1541, durationSec: 20, confidence: 0.90, commotion: 0.1),
            ]
        )
        let postLeg1 = filter.evaluate(leg0Candidates: [fLeg0], transferOptions: [xferOpt], evidence: leg1Ev)
        XCTAssertEqual(postLeg1.bestTransfer?.leg1?.trainId, "C_N|loc")
        XCTAssertGreaterThan(postLeg1.leg1TrainProbs["C_N|loc"] ?? 0, 0.95)
    }

    func testScenarioD_StayingOnPastPlannedTransferWinsCleanly() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 }

        // F train arrives planned transfer W 4 St (idx 2) at 1300, pulls out at 1322, stops at 14 St (1410) & 23 St (1510)
        let fTrain = makeCandidate(
            id: "F_N|t1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, alightIdx: 2, alightTs: 1282,
            stopTs: [1: 1132, 2: 1282, 3: 1392, 4: 1492], // 1150, 1300, 1410, 1510
            chosen: true, onLeg: true, progressIdx: 5
        )
        // Connecting A leaves W 4 St later at 1380 and only stops at 34 St (1590)
        let aConn = makeCandidate(
            id: "A_N|1", key: "A_N", route: "A",
            boardTs: 1340, boardIdx: 10, // pullAway = 1380
            stopTs: [11: 1572], // 1590
            chosen: true, onLeg: true
        )
        let planned = TrajectoryTransferOption(
            station: "W 4 St-Wash Sq", stopIdx: 2, acrossPlatform: true, isPlanned: true,
            leg1Candidates: [aConn], plannedLeg1Keys: ["A_N"]
        )

        // Rider stays on F: feels push at 1323 (F leaving W 4 St) and stops at 1411 & 1509!
        let evidence = TrajectoryEvidence(
            now: 1550,
            leg0DepartedTs: 1000,
            feltStops: [
                DetectedStationStop(startTs: 1150, endTs: 1170, durationSec: 20, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1300, endTs: 1320, durationSec: 20, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1411, endTs: 1431, durationSec: 20, confidence: 0.90, commotion: 0.1),
                DetectedStationStop(startTs: 1509, endTs: 1529, durationSec: 20, confidence: 0.90, commotion: 0.1),
            ],
            clearPushTimes: [1323]
        )

        let post = filter.evaluate(leg0Candidates: [fTrain], transferOptions: [planned], evidence: evidence)
        if case .stayedOn(let l0, let st, let idx) = post.bestHypothesis {
            XCTAssertEqual(l0.trainId, "F_N|t1")
            XCTAssertEqual(st, "W 4 St-Wash Sq")
            XCTAssertEqual(idx, 2)
        } else {
            XCTFail("Expected .stayedOn past W 4 St, got \(post.bestHypothesis)")
        }
        XCTAssertGreaterThan(post.confidence, 0.90)
    }

    func testScenarioE_MultiLevelTransferWithWalkAndBarometerBeatsSamePlatform() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 }

        let leg0 = makeCandidate(
            id: "F_N|1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, alightIdx: 2, alightTs: 1282,
            stopTs: [1: 1132, 2: 1282], chosen: true, onLeg: true
        )
        // Two connecting trains leaving at the exact same moment (t=1370) from different levels of the complex
        let samePlatTrain = makeCandidate(
            id: "E_N|same", key: "E_N", route: "E",
            boardTs: 1330, boardIdx: 10, stopTs: [11: 1482], chosen: false, onLeg: true
        )
        let multiLevelTrain = makeCandidate(
            id: "L_E|stairs", key: "L_E", route: "L",
            boardTs: 1330, boardIdx: 20, stopTs: [21: 1482], chosen: false, onLeg: true
        )

        let samePlatOpt = TrajectoryTransferOption(
            station: "14 St (same platform)", stopIdx: 2, acrossPlatform: true, plannedWalkSec: 0, isPlanned: false,
            leg1Candidates: [samePlatTrain]
        )
        let multiLevelOpt = TrajectoryTransferOption(
            station: "14 St-L (mezzanine)", stopIdx: 2, acrossPlatform: false, plannedWalkSec: 90, isPlanned: false,
            personalAbsAltitudeM: 5.0,
            leg1Candidates: [multiLevelTrain]
        )

        // Rider walks 65s and descends -5.0m on stairs between 1302 and 1365
        let evidence = TrajectoryEvidence(
            now: 1520,
            leg0DepartedTs: 1000,
            feltStops: [
                DetectedStationStop(startTs: 1150, endTs: 1170, durationSec: 20, confidence: 0.85, commotion: 0.1),
                DetectedStationStop(startTs: 1500, endTs: 1520, durationSec: 20, confidence: 0.85, commotion: 0.1),
            ],
            walkBursts: [(startTs: 1302, durationSec: 65)],
            altitudeShifts: [BarometerShift(startTs: 1310, endTs: 1340, deltaMeters: -5.0, kind: .descendToSubway)]
        )

        let post = filter.evaluate(leg0Candidates: [leg0], transferOptions: [samePlatOpt, multiLevelOpt], evidence: evidence)
        if case .transferred(_, let st, _, _, let l1, _) = post.bestHypothesis {
            XCTAssertEqual(st, "14 St-L (mezzanine)")
            XCTAssertEqual(l1.trainId, "L_E|stairs")
        } else {
            XCTFail("Expected multi-level transfer onto L_E|stairs, got \(post.bestHypothesis)")
        }
        XCTAssertGreaterThan(post.transferProbability(at: "14 St-L (mezzanine)"), 0.95)
        XCTAssertLessThan(post.transferProbability(at: "14 St (same platform)"), 0.05)
    }

    func testScenarioF_Coarse220mGPSFixRulesOutWrongBranch1500mAway() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 }

        // Two branches depart simultaneously with identical stop times, but diverge 1.5 km apart spatially
        let branchA = makeCandidate(
            id: "F_N|1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, stopTs: [1: 1182], chosen: true, onLeg: true
        )
        let branchB = makeCandidate(
            id: "G_N|1", key: "G_N", route: "G",
            boardTs: 960, boardIdx: 0, stopTs: [1: 1182], chosen: false, onLeg: true
        )

        // ~0.0135 deg latitude ≈ 1500 m
        let coords: [String: (lat: Double, lon: Double)] = [
            "F_N|0": (40.6700, -73.9900),
            "F_N|1": (40.6835, -73.9900),
            "G_N|0": (40.6700, -73.9900),
            "G_N|1": (40.6700, -73.9722), // ~1.5 km east
        ]

        // Single coarse 220m GPS fix near G_N|1 (1.5 km away from F_N|1)
        let evidence = TrajectoryEvidence(
            now: 1220,
            leg0DepartedTs: 1000,
            gpsFixes: [(ts: 1200, lat: 40.6704, lon: -73.9725, accuracyM: 220.0, speedMps: nil)],
            stopCoordinate: { key, idx in coords["\(key)|\(idx)"] }
        )

        let post = filter.evaluate(leg0Candidates: [branchA, branchB], evidence: evidence)
        XCTAssertEqual(post.bestHypothesis, .leg0(train: branchB))
        XCTAssertGreaterThan(post.leg0TrainProbs["G_N|1"] ?? 0, 0.95)
        XCTAssertLessThan(post.leg0TrainProbs["F_N|1"] ?? 1, 0.05)

        // Fix worse than 350m accuracy is safely ignored (chosen branchA keeps tie)
        let tooCoarseEv = TrajectoryEvidence(
            now: 1220,
            leg0DepartedTs: 1000,
            gpsFixes: [(ts: 1200, lat: 40.6704, lon: -73.9725, accuracyM: 450.0, speedMps: nil)],
            stopCoordinate: { key, idx in coords["\(key)|\(idx)"] }
        )
        let postIgnored = filter.evaluate(leg0Candidates: [branchA, branchB], evidence: tooCoarseEv)
        XCTAssertEqual(postIgnored.bestHypothesis, .leg0(train: branchA))
    }

    func testScenarioG_PersonalCorridorPriorBreaksTieYetYieldsToContradictoryEvidence() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 }

        // Simultaneous departure tie between F_N and G_N (neither marked chosen)
        let fTrain = makeCandidate(
            id: "F_N|1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, stopTs: [1: 1182], chosen: false, onLeg: true
        )
        let gTrain = makeCandidate(
            id: "G_N|1", key: "G_N", route: "G",
            boardTs: 960, boardIdx: 0, stopTs: [1: 1182], chosen: false, onLeg: true
        )

        let strongFPrior = CorridorPrior(
            leg0Shares: ["F_N": 0.92, "G_N": 0.08],
            transferStationShares: [:],
            transferLineShares: [:],
            transferCorridorLines: [:],
            totalWeight: 10.0
        )

        // 1. Pure simultaneous departure tie -> personal corridor prior cleanly selects F_N!
        let tieEv = TrajectoryEvidence(now: 1030, leg0DepartedTs: 1000, personalPrior: strongFPrior)
        let postTie = filter.evaluate(leg0Candidates: [fTrain, gTrain], evidence: tieEv)
        XCTAssertEqual(postTie.bestHypothesis, .leg0(train: fTrain))
        XCTAssertGreaterThan(postTie.leg0TrainProbs["F_N|1"] ?? 0, 0.70)

        // 2. Contradictory GPS fix 1.5 km away on G_N overrides the bounded personal prior cleanly!
        let coords: [String: (lat: Double, lon: Double)] = [
            "F_N|0": (40.6700, -73.9900),
            "F_N|1": (40.6835, -73.9900),
            "G_N|0": (40.6700, -73.9900),
            "G_N|1": (40.6700, -73.9722),
        ]
        let overrideEv = TrajectoryEvidence(
            now: 1220,
            leg0DepartedTs: 1000,
            gpsFixes: [(ts: 1200, lat: 40.6702, lon: -73.9722, accuracyM: 180.0, speedMps: nil)],
            personalPrior: strongFPrior,
            stopCoordinate: { key, idx in coords["\(key)|\(idx)"] }
        )
        let postOverride = filter.evaluate(leg0Candidates: [fTrain, gTrain], evidence: overrideEv)
        XCTAssertEqual(postOverride.bestHypothesis, .leg0(train: gTrain))
        XCTAssertGreaterThan(postOverride.leg0TrainProbs["G_N|1"] ?? 0, 0.90)
    }

    func testPersonalRideProfileLearnFromTimeline() {
        var profile = PersonalRideProfile()
        let nyTZ = TimeZone(identifier: "America/New_York")!
        // Synthetic weekday morning trip: 2026-10-14 08:30 EDT (Wednesday, weekday = 4)
        let startTs = 1791981000.0
        var timeline = TripTimeline(
            startTs: startTs,
            startedBy: "gps",
            originStation: "F24",
            destStation: "A28",
            transferStation: "Jay St-MetroTech",
            transferStops: "F20>A41",
            legs: 2
        )
        timeline.events = [
            MotionEvent(kind: .departed, ts: startTs + 120),
            MotionEvent(kind: .alighted, ts: startTs + 600),
            MotionEvent(kind: .departed, ts: startTs + 625),
            MotionEvent(kind: .alighted, ts: startTs + 1200),
        ]
        timeline.walkingSecondsBetweenTrains = 18.0
        timeline.boarded = [
            BoardedLeg(leg: 0, key: "F_N", trainId: "F_N|1", chosenKey: "F_N", confidence: 0.92, verdict: .onPlan, evidence: ["departure", "stops"]),
            BoardedLeg(leg: 1, key: "A_N", trainId: "A_N|1", chosenKey: "C_N", confidence: 1.0, verdict: .switched, evidence: ["hand"]),
        ]

        let ok = profile.learn(
            from: timeline,
            timeZone: nyTZ,
            transferAbsAltitudeM: 0.6,
            routeLagObs: [("F", 96.0), ("A", 85.0)]
        )
        XCTAssertTrue(ok)
        XCTAssertEqual(profile.records.count, 1)
        XCTAssertTrue(profile.records[0].confirmedByRider)
        XCTAssertEqual(profile.records[0].transferStation, "Jay St-MetroTech")
        XCTAssertEqual(profile.transferSignature(station: "Jay St-MetroTech", stops: "F20>A41")?.walkSec ?? 0, 18.0, accuracy: 0.1)
        XCTAssertEqual(profile.transferSignature(station: "Jay St-MetroTech", stops: "F20>A41")?.absAltitudeM ?? -1, 0.6, accuracy: 0.1)
        XCTAssertGreaterThan(profile.routeLagOffsetSec(route: "F"), 0.0)
    }

    func testOnlineTripCalibratorRealizedOnboardStopProgressAdjustment() {
        var cal = OnlineTripCalibrator()
        // F train base lag = 80s; stopTs in feed time -> expected platform times: idx 1 at 1100, idx 2 at 1200, idx 3 at 1300
        let stopTs: [Int: Double] = [1: 1180, 2: 1280, 3: 1380]
        // Rider feels all 3 stops running +120s behind schedule (progressIdx = 1 so feed hasn't passed stops yet)
        let feltStops = [
            DetectedStationStop(startTs: 1220, endTs: 1240, durationSec: 20, confidence: 0.9, commotion: 0.1),
            DetectedStationStop(startTs: 1320, endTs: 1340, durationSec: 20, confidence: 0.9, commotion: 0.1),
            DetectedStationStop(startTs: 1420, endTs: 1440, durationSec: 20, confidence: 0.9, commotion: 0.1),
        ]
        cal.updateProgress(feltStops: feltStops, stopTs: stopTs, route: "F", boardIdx: 0, progressIdx: 1)
        XCTAssertEqual(cal.lastMatchedStopIdx, 3)
        XCTAssertEqual(cal.matchedStopCount, 3)
        XCTAssertEqual(cal.lagOffsetSec, 0.0, accuracy: 0.01, "Unpassed stale feed times must not corrupt lagOffsetSec")

        let adj = cal.adjustArrival(
            baseArriveTs: 1800, baseLoTs: 1740, baseHiTs: 1900, feedArriveTs: 1800,
            now: 1450, clientModel: nil, route: "F"
        )
        XCTAssertEqual(adj.source, "onboard-stops")
        XCTAssertGreaterThan(adj.arriveTs, 1840) // conservatively shrunk positive shift (~50s)
        XCTAssertLessThan(adj.arriveTs, 1920)
        XCTAssertEqual(adj.matchedStopIdx, 3)
    }

    func testTrajectoryFilterWaitingStatesCausalityAndModeledWindows() {
        var filter = TrajectoryFilter()
        filter.recordedLag = { _ in 0.0 }

        let leg0 = makeCandidate(
            id: "F_N|1", key: "F_N", route: "F",
            boardTs: 960, boardIdx: 0, alightIdx: 2, alightTs: 1282,
            stopTs: [1: 1132, 2: 1282, 3: 1432], chosen: true, onLeg: true
        )

        // 1. Before any departure or push -> .waitingAtOrigin wins
        let prePost = filter.evaluate(leg0Candidates: [leg0], evidence: TrajectoryEvidence(now: 990))
        XCTAssertEqual(prePost.bestHypothesis, .waitingAtOrigin)

        // 2. Causal gate rejects a connecting train that already pulled away before leg0 arrived
        let alreadyGoneLeg1 = makeCandidate(
            id: "A_N|gone", key: "A_N", route: "A",
            boardTs: 1240, boardIdx: 10, // pulls away at 1280 < leg0 arrives at 1300!
            stopTs: [11: 1400], chosen: true, onLeg: true
        )
        let xferOpt = TrajectoryTransferOption(
            station: "Jay St-MetroTech", stopIdx: 2, acrossPlatform: true, isPlanned: true,
            leg1Candidates: [alreadyGoneLeg1]
        )
        // Walk off at Jay St (1300) and wait silently past 1480 while leg0 moves past stop 3 (1450)
        let waitEv = TrajectoryEvidence(
            now: 1490,
            leg0DepartedTs: 1000,
            feltStops: [DetectedStationStop(startTs: 1150, endTs: 1170, durationSec: 20, confidence: 0.9, commotion: 0.1)],
            walkBursts: [(startTs: 1302, durationSec: 12)]
        )
        let waitPost = filter.evaluate(leg0Candidates: [leg0], transferOptions: [xferOpt], evidence: waitEv)
        XCTAssertNil(waitPost.leg1TrainProbs["A_N|gone"], "Causally infeasible leg1 train must be excluded")
        if case .waitingAtTransfer(_, let st, _, _, _) = waitPost.bestHypothesis {
            XCTAssertEqual(st, "Jay St-MetroTech")
        } else {
            XCTFail("Expected .waitingAtTransfer at Jay St, got \(waitPost.bestHypothesis)")
        }

        // 3. Modeled stop windows with tight adaptive sigma vs wide sigma
        let c1 = makeCandidate(id: "F_N|a", key: "F_N", route: "F", boardTs: 960, boardIdx: 0, stopTs: [1: 1182], chosen: false, onLeg: true)
        let c2 = makeCandidate(id: "G_N|b", key: "G_N", route: "G", boardTs: 960, boardIdx: 0, stopTs: [1: 1182], chosen: false, onLeg: true)
        let winEv = TrajectoryEvidence(
            now: 1250,
            leg0DepartedTs: 1000,
            feltStops: [DetectedStationStop(startTs: 1125, endTs: 1145, durationSec: 20, confidence: 0.9, commotion: 0.1)],
            modeledStopWindows: [
                "F_N|a": [1: (p50: 1125, lo: 1095, hi: 1155)], // dead-on modeled arrival
                "G_N|b": [1: (p50: 1230, lo: 1200, hi: 1260)], // 105s off modeled arrival
            ]
        )
        let winPost = filter.evaluate(leg0Candidates: [c1, c2], evidence: winEv)
        XCTAssertEqual(winPost.bestHypothesis, .leg0(train: c1))
        XCTAssertGreaterThan(winPost.leg0TrainProbs["F_N|a"] ?? 0, 0.90)
    }
}
