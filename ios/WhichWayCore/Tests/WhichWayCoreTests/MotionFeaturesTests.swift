import Foundation
import XCTest
@testable import WhichWayCore

final class MotionFeaturesTests: XCTestCase {
    private let fs = 25.0

    /// Exact legacy `MotionSampler` math for parity verification.
    private func legacySummarize(ts: Double, samples: [RawMotionSample]) -> (stepEnergy: Double, pushG: Double, shakeG: Double) {
        var vert: [Double] = [], hx: [Double] = [], hy: [Double] = [], hz: [Double] = []
        for s in samples {
            let gn = (s.gx * s.gx + s.gy * s.gy + s.gz * s.gz).squareRoot()
            guard gn > 0 else { continue }
            let gx = s.gx / gn, gy = s.gy / gn, gz = s.gz / gn
            let v = s.vx * gx + s.vy * gy + s.vz * gz
            vert.append(v)
            hx.append(s.vx - v * gx)
            hy.append(s.vy - v * gy)
            hz.append(s.vz - v * gz)
        }
        let n = Double(vert.count)
        let mv = vert.reduce(0, +) / n
        let stepEnergy = vert.reduce(0) { $0 + ($1 - mv) * ($1 - mv) } / n
        let mx = hx.reduce(0, +) / n, my = hy.reduce(0, +) / n, mz = hz.reduce(0, +) / n
        let push = (mx * mx + my * my + mz * mz).squareRoot()
        var dev = 0.0
        for i in 0..<hx.count {
            let dx = hx[i] - mx, dy = hy[i] - my, dz = hz[i] - mz
            dev += dx * dx + dy * dy + dz * dz
        }
        return (stepEnergy, push, (dev / n).squareRoot())
    }

    // MARK: - (a) Parity with legacy MotionSampler

    func testExactParityOnStepEnergyPushGAndShakeG() {
        var samples: [RawMotionSample] = []
        for i in 0..<25 {
            let t = Double(i) / fs
            // Tilted, non-unit gravity vector (phone angled inside a jacket pocket)
            let gx = 0.42, gy = -1.26, gz = -0.63
            let vx = 0.06 + 0.04 * sin(2 * .pi * 2.0 * t) + 0.02 * cos(2 * .pi * 7.0 * t)
            let vy = -0.03 + 0.09 * cos(2 * .pi * 1.5 * t)
            let vz = 0.05 + 0.03 * sin(2 * .pi * 6.0 * t)
            samples.append(RawMotionSample(vx: vx, vy: vy, vz: vz, gx: gx, gy: gy, gz: gz, rx: 0.05, ry: -0.02, rz: 0.01))
        }

        let expected = legacySummarize(ts: 1234.5, samples: samples)
        let actual = summarizeMotionSecond(ts: 1234.5, samples: samples, sampleRateHz: fs)

        XCTAssertEqual(actual.ts, 1234.5)
        XCTAssertEqual(actual.stepEnergy, expected.stepEnergy, accuracy: 1e-12)
        XCTAssertEqual(actual.pushG, expected.pushG, accuracy: 1e-12)
        XCTAssertEqual(actual.shakeG, expected.shakeG, accuracy: 1e-12)
    }

    func testEmptyAndZeroGravityWindowsReturnFiniteZeros() {
        let empty = summarizeMotionSecond(ts: 500.0, samples: [], relAltitudeM: -8.2, stepCadence: 1.8)
        XCTAssertEqual(empty.stepEnergy, 0)
        XCTAssertEqual(empty.pushG, 0)
        XCTAssertEqual(empty.shakeG, 0)
        XCTAssertEqual(empty.gyroRMS, 0)
        XCTAssertEqual(empty.pushCoherence, 0)
        XCTAssertEqual(empty.trainBandRatio, 0)
        XCTAssertEqual(empty.relAltitudeM, -8.2)
        XCTAssertEqual(empty.stepCadence, 1.8)

        let zeroG = (0..<25).map { _ in RawMotionSample(vx: 0.1, vy: 0.1, vz: 0.1, gx: 0, gy: 0, gz: 0, rx: 1, ry: 1, rz: 1) }
        let out = summarizeMotionSecond(ts: 501.0, samples: zeroG)
        XCTAssertEqual(out.pushG, 0)
        XCTAssertEqual(out.gyroRMS, 0)
        XCTAssertEqual(out.pushCoherence, 0)
        XCTAssertEqual(out.trainBandRatio, 0)
    }

    // MARK: - (b) Steady unidirectional train pull-away

    func testSteadyUnidirectionalTrainPullAwayHasHighCoherenceAndLowGyro() {
        var samples: [RawMotionSample] = []
        for i in 0..<25 {
            let t = Double(i) / fs
            // 0.08 g sustained longitudinal pull-away + minor 8 Hz rail ripple, quiet gyro
            let pushX = 0.08 + 0.008 * sin(2 * .pi * 8.0 * t)
            let shakeY = 0.006 * cos(2 * .pi * 7.0 * t)
            let vertZ = 0.004 * sin(2 * .pi * 9.0 * t)
            samples.append(RawMotionSample(
                vx: pushX, vy: shakeY, vz: vertZ,
                gx: 0.0, gy: 0.0, gz: -1.0,
                rx: 0.02, ry: -0.015, rz: 0.01
            ))
        }

        let m = summarizeMotionSecond(ts: 2000.0, samples: samples, sampleRateHz: fs)
        XCTAssertEqual(m.pushG, 0.08, accuracy: 0.005)
        XCTAssertGreaterThan(m.pushCoherence ?? 0, 0.90)
        XCTAssertLessThan(m.gyroRMS ?? .infinity, 0.1)
        XCTAssertGreaterThan(m.trainBandRatio ?? 0, 0.70)
    }

    func testTiltedPhoneTrainPullAwayPreservesHighCoherence() {
        // Gravity tilted 45 degrees in Y-Z plane; horizontal pull-away purely along X.
        let gComp = 1.0 / 2.0.squareRoot()
        let samples = (0..<25).map { i -> RawMotionSample in
            let t = Double(i) / fs
            return RawMotionSample(
                vx: 0.085 + 0.005 * sin(2 * .pi * 7.0 * t),
                vy: 0.0,
                vz: 0.0,
                gx: 0.0, gy: -gComp, gz: -gComp,
                rx: 0.01, ry: 0.01, rz: -0.02
            )
        }
        let m = summarizeMotionSecond(ts: 2001.0, samples: samples, sampleRateHz: fs)
        XCTAssertEqual(m.pushG, 0.085, accuracy: 0.005)
        XCTAssertGreaterThan(m.pushCoherence ?? 0, 0.95)
        XCTAssertLessThan(m.gyroRMS ?? .infinity, 0.05)
    }

    // MARK: - (c) Pocket jostle / phone turn

    func testPocketJostleOrPhoneTurnHasHighGyroAndLowCoherence() {
        var samples: [RawMotionSample] = []
        for i in 0..<25 {
            let t = Double(i) / fs
            // Rotating / opposing horizontal impulses cancel out directional coherence while gyro spikes
            let angle = 2 * .pi * 2.0 * t
            let vx = 0.10 * cos(angle)
            let vy = 0.10 * sin(angle)
            let vz = 0.05 * sin(2 * .pi * 3.0 * t)
            let rx = 1.8 * cos(2 * .pi * 1.5 * t)
            let ry = 1.4 * sin(2 * .pi * 2.0 * t)
            let rz = 0.9 * cos(2 * .pi * 1.0 * t)
            samples.append(RawMotionSample(vx: vx, vy: vy, vz: vz, gx: 0, gy: 0, gz: -1, rx: rx, ry: ry, rz: rz))
        }

        let m = summarizeMotionSecond(ts: 2010.0, samples: samples, sampleRateHz: fs)
        XCTAssertGreaterThan(m.gyroRMS ?? 0, 1.0)
        XCTAssertLessThan(m.pushCoherence ?? 1.0, 0.40)
    }

    // MARK: - (d) 2 Hz sinusoidal walking

    func testTwoHzWalkingProducesLowTrainBandRatio() {
        // Pure 2.0 Hz vertical step oscillation (stepEnergy ≈ 0.5 * 0.25^2 = 0.03125 > 0.012)
        let samples = (0..<25).map { i -> RawMotionSample in
            let t = Double(i) / fs
            return RawMotionSample(
                vx: 0.04 * sin(2 * .pi * 2.0 * t),
                vy: 0.02 * cos(2 * .pi * 1.8 * t),
                vz: 0.25 * sin(2 * .pi * 2.0 * t),
                gx: 0, gy: 0, gz: -1,
                rx: 0.3, ry: 0.2, rz: 0.1
            )
        }

        let m = summarizeMotionSecond(ts: 2020.0, samples: samples, sampleRateHz: fs)
        XCTAssertGreaterThan(m.stepEnergy, 0.02)
        XCTAssertLessThan(m.trainBandRatio ?? 1.0, 0.35)
    }

    func testOffBinWalkingFrequencyDoesNotAliasIntoTrainBand() {
        // 1.8 Hz horizontal + vertical walk: verifies Hann windowing & orthogonal components prevent leakage/aliasing
        let samples = (0..<25).map { i -> RawMotionSample in
            let t = Double(i) / fs
            return RawMotionSample(
                vx: 0.12 * sin(2 * .pi * 1.8 * t),
                vy: 0.0,
                vz: 0.20 * cos(2 * .pi * 1.8 * t),
                gx: 0, gy: 0, gz: -1
            )
        }
        let m = summarizeMotionSecond(ts: 2021.0, samples: samples, sampleRateHz: fs)
        XCTAssertLessThan(m.trainBandRatio ?? 1.0, 0.35)
    }

    // MARK: - (e) 7 Hz rail vibration & constant input

    func testSevenHzRailVibrationProducesHighTrainBandRatio() {
        // Horizontal 7 Hz rolling-stock vibration
        let horizRail = (0..<25).map { i -> RawMotionSample in
            let t = Double(i) / fs
            return RawMotionSample(
                vx: 0.045 * sin(2 * .pi * 7.0 * t),
                vy: 0.025 * cos(2 * .pi * 7.0 * t),
                vz: 0.015 * sin(2 * .pi * 8.5 * t),
                gx: 0, gy: 0, gz: -1,
                rx: 0.02, ry: 0.02, rz: 0.01
            )
        }

        let m = summarizeMotionSecond(ts: 2030.0, samples: horizRail, sampleRateHz: fs)
        XCTAssertGreaterThan(m.trainBandRatio ?? 0, 0.70)
        XCTAssertLessThanOrEqual(m.trainBandRatio ?? 2.0, 1.0)
        XCTAssertGreaterThan(m.shakeG, 0.02)

        // 6 Hz and 10 Hz across the 6–10 Hz rail band
        for freq in [6.0, 8.5, 10.0] {
            let rail = (0..<25).map { i -> RawMotionSample in
                let t = Double(i) / fs
                return RawMotionSample(vx: 0.04 * sin(2 * .pi * freq * t), vy: 0, vz: 0, gx: 0, gy: 0, gz: -1)
            }
            let r = summarizeMotionSecond(ts: 2031.0, samples: rail, sampleRateHz: fs)
            XCTAssertGreaterThan(r.trainBandRatio ?? 0, 0.65, "expected high trainBandRatio at \(freq) Hz")
        }
    }

    func testConstantFlatInputProducesZeroTrainBandRatioAndZeroStillCoherence() {
        // Completely still phone
        let still = (0..<25).map { _ in RawMotionSample(vx: 0, vy: 0, vz: 0, gx: 0, gy: 0, gz: -1) }
        let mStill = summarizeMotionSecond(ts: 2040.0, samples: still, sampleRateHz: fs)
        XCTAssertEqual(mStill.trainBandRatio, 0.0)
        XCTAssertEqual(mStill.pushCoherence, 0.0)
        XCTAssertEqual(mStill.gyroRMS, 0.0)

        // Pure constant DC acceleration (no oscillation at all) -> demeaned dynamic power is 0
        let constPush = (0..<25).map { _ in RawMotionSample(vx: 0.08, vy: 0, vz: 0.01, gx: 0, gy: 0, gz: -1) }
        let mPush = summarizeMotionSecond(ts: 2041.0, samples: constPush, sampleRateHz: fs)
        XCTAssertEqual(mPush.trainBandRatio, 0.0)
        XCTAssertEqual(mPush.pushCoherence ?? 0, 1.0, accuracy: 1e-6)
    }

    // MARK: - (f) Underground blackout & re-acquisition transitions

    func testUndergroundTransitionLifecycle() {
        let fix1 = LocationFixTelemetry(ts: 1000, lat: 40.7128, lon: -74.0060, accuracyM: 12, speedMps: 1.4, courseDeg: 180, floorLevel: nil, secondsSincePrevValidFix: nil)
        let fix2 = LocationFixTelemetry(ts: 1010, lat: 40.7127, lon: -74.0060, accuracyM: 15, speedMps: 1.3, courseDeg: 180, floorLevel: nil, secondsSincePrevValidFix: 10)

        // Steady outdoor walking
        XCTAssertEqual(classifyUndergroundTransition(prev: nil, current: fix1, now: 1002), .outdoor)
        XCTAssertEqual(classifyUndergroundTransition(prev: fix1, current: fix2, now: 1012), .outdoor)

        // GPS degrading sharply on descent into station mezzanine
        let coarseEntry = LocationFixTelemetry(ts: 1025, lat: 40.7126, lon: -74.0060, accuracyM: 180, speedMps: nil, courseDeg: nil, floorLevel: nil, secondsSincePrevValidFix: 15)
        XCTAssertEqual(classifyUndergroundTransition(prev: fix2, current: coarseEntry, now: 1027), .enteringTunnel)

        // Or fix going stale (45 s since last good fix) before full blackout
        XCTAssertEqual(classifyUndergroundTransition(prev: fix1, current: fix2, now: 1055), .enteringTunnel)

        // Sustained coarse accuracy or deep blackout (> 75 s stale) -> underground
        let coarseStill = LocationFixTelemetry(ts: 1050, lat: 40.7126, lon: -74.0060, accuracyM: 220, speedMps: nil, courseDeg: nil, floorLevel: nil, secondsSincePrevValidFix: 25)
        XCTAssertEqual(classifyUndergroundTransition(prev: coarseEntry, current: coarseStill, now: 1052), .underground)
        XCTAssertEqual(classifyUndergroundTransition(prev: fix1, current: fix2, now: 1120), .underground)
        XCTAssertEqual(classifyUndergroundTransition(prev: nil, current: nil, now: 1120), .underground)

        // Negative indoor floor transition
        let subFloor1 = LocationFixTelemetry(ts: 1020, lat: 40.7126, lon: -74.0060, accuracyM: 25, floorLevel: -1, secondsSincePrevValidFix: 10)
        let subFloor2 = LocationFixTelemetry(ts: 1030, lat: 40.7126, lon: -74.0060, accuracyM: 25, floorLevel: -1, secondsSincePrevValidFix: 10)
        XCTAssertEqual(classifyUndergroundTransition(prev: fix2, current: subFloor1, now: 1022), .enteringTunnel)
        XCTAssertEqual(classifyUndergroundTransition(prev: subFloor1, current: subFloor2, now: 1032), .underground)

        // Surfacing onto bridge / street after 5-minute GPS blackout -> exitingTunnel
        let resurfaced = LocationFixTelemetry(ts: 1400, lat: 40.7000, lon: -73.9900, accuracyM: 18, speedMps: 11.5, courseDeg: 145, floorLevel: nil, secondsSincePrevValidFix: 390)
        XCTAssertEqual(classifyUndergroundTransition(prev: fix2, current: resurfaced, now: 1402), .exitingTunnel)
        XCTAssertEqual(classifyUndergroundTransition(prev: nil, current: resurfaced, now: 1402), .exitingTunnel)

        // Snapping back from coarse underground cell fix to crisp outdoor fix -> exitingTunnel
        let snappedBack = LocationFixTelemetry(ts: 1080, lat: 40.7120, lon: -74.0055, accuracyM: 14, speedMps: 1.5, courseDeg: 90, floorLevel: nil, secondsSincePrevValidFix: 30)
        XCTAssertEqual(classifyUndergroundTransition(prev: coarseStill, current: snappedBack, now: 1082), .exitingTunnel)

        // Next regular outdoor fix returns to .outdoor
        let backOutdoor = LocationFixTelemetry(ts: 1410, lat: 40.6990, lon: -73.9895, accuracyM: 12, speedMps: 12.0, courseDeg: 145, floorLevel: nil, secondsSincePrevValidFix: 10)
        XCTAssertEqual(classifyUndergroundTransition(prev: resurfaced, current: backOutdoor, now: 1412), .outdoor)
    }

    // MARK: - (g) MotionSecond Codable & Trace Row Round-Trip

    func testMotionSecondCodableLegacyFourFieldAndFullNineField() throws {
        // Legacy 4-field JSON payload decodes cleanly with nil optionals
        let legacyJSON = #"{"ts":1700000123.5,"stepEnergy":0.042,"pushG":0.081,"shakeG":0.031}"#
        let decodedLegacy = try JSONDecoder().decode(MotionSecond.self, from: Data(legacyJSON.utf8))
        let expectedLegacy = MotionSecond(ts: 1700000123.5, stepEnergy: 0.042, pushG: 0.081, shakeG: 0.031)
        XCTAssertEqual(decodedLegacy, expectedLegacy)
        XCTAssertNil(decodedLegacy.gyroRMS)
        XCTAssertNil(decodedLegacy.pushCoherence)
        XCTAssertNil(decodedLegacy.trainBandRatio)
        XCTAssertNil(decodedLegacy.relAltitudeM)
        XCTAssertNil(decodedLegacy.stepCadence)

        // Full 9-field payload round-trips cleanly
        let full = MotionSecond(
            ts: 1700000456.2,
            stepEnergy: 0.0021,
            pushG: 0.0842,
            shakeG: 0.0315,
            gyroRMS: 0.045,
            pushCoherence: 0.9412,
            trainBandRatio: 0.8731,
            relAltitudeM: -11.45,
            stepCadence: 1.85
        )
        let encoded = try JSONEncoder().encode(full)
        let decodedFull = try JSONDecoder().decode(MotionSecond.self, from: encoded)
        XCTAssertEqual(decodedFull, full)
    }

    func testMotionTraceRowCodecUsesFiniteSentinelsAndPreservesLegacyFormat() throws {
        let partial = MotionSecond(
            ts: 1700000100.4,
            stepEnergy: 0.0023,
            pushG: 0.0751,
            shakeG: 0.0298,
            gyroRMS: 0.0321,
            pushCoherence: 0.9123,
            trainBandRatio: 0.8145,
            relAltitudeM: nil,
            stepCadence: nil
        )
        let row = encodeMotionTraceRow(partial)
        XCTAssertEqual(row.count, motionTraceColumns.count)
        XCTAssertTrue(row.allSatisfy { $0.isFinite })
        XCTAssertEqual(row[7], motionTraceMissingSentinel)
        XCTAssertEqual(row[8], motionTraceMissingSentinel)

        // Valid strict JSON serialization (JSONSerialization throws on NaN/Inf)
        let payload: [String: Any] = ["startTs": 1700000100.0, "columns": motionTraceColumns, "seconds": [row]]
        XCTAssertTrue(JSONSerialization.isValidJSONObject(payload))
        let data = try JSONSerialization.data(withJSONObject: payload)
        XCTAssertFalse(data.isEmpty)

        // Round-trip decode restores optionals and nil sentinels accurately
        let decoded = decodeMotionTraceRow(row, columns: motionTraceColumns)
        XCTAssertEqual(decoded, partial)

        // Negative real barometer altitude (-16.25 m subway descent) is preserved, not treated as sentinel
        let underground = MotionSecond(
            ts: 1700000200.0, stepEnergy: 0.002, pushG: 0.01, shakeG: 0.03,
            gyroRMS: 0.05, pushCoherence: 0.3, trainBandRatio: 0.85,
            relAltitudeM: -16.25, stepCadence: 0.0
        )
        XCTAssertEqual(decodeMotionTraceRow(encodeMotionTraceRow(underground)), underground)

        // Legacy 4-column trace row decodes cleanly with nil new metrics
        let legacyDecoded = decodeMotionTraceRow([1700000300.0, 0.05, 0.01, 0.01], columns: ["ts", "stepEnergy", "pushG", "shakeG"])
        XCTAssertEqual(legacyDecoded, MotionSecond(ts: 1700000300.0, stepEnergy: 0.05, pushG: 0.01, shakeG: 0.01))
    }

    func testAltitudeAndCadenceSanitization() {
        let samples = (0..<25).map { _ in RawMotionSample(vx: 0, vy: 0, vz: 0, gx: 0, gy: 0, gz: -1) }
        let valid = summarizeMotionSecond(ts: 3000, samples: samples, relAltitudeM: -14.7, stepCadence: 1.95)
        XCTAssertEqual(valid.relAltitudeM, -14.7)
        XCTAssertEqual(valid.stepCadence, 1.95)

        let invalid = summarizeMotionSecond(ts: 3001, samples: samples, relAltitudeM: .nan, stepCadence: -0.5)
        XCTAssertNil(invalid.relAltitudeM)
        XCTAssertNil(invalid.stepCadence)
    }
}
