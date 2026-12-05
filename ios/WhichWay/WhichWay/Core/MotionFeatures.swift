import Foundation

/// One raw device-motion sample in the phone's body frame, reduced inside `summarizeMotionSecond` and never stored.
struct RawMotionSample: Codable, Equatable, Sendable {
    /// User acceleration (g), with gravity removed by CoreMotion sensor fusion.
    var vx: Double
    var vy: Double
    var vz: Double
    /// Gravity vector (g) in the device frame.
    var gx: Double
    var gy: Double
    var gz: Double
    /// Rotation rate (rad/s) in the device frame.
    var rx: Double
    var ry: Double
    var rz: Double

    init(
        vx: Double, vy: Double, vz: Double,
        gx: Double, gy: Double, gz: Double,
        rx: Double = 0, ry: Double = 0, rz: Double = 0
    ) {
        self.vx = vx; self.vy = vy; self.vz = vz
        self.gx = gx; self.gy = gy; self.gz = gz
        self.rx = rx; self.ry = ry; self.rz = rz
    }
}

/// Sentinel written into column-indexed `MotionTrace` rows (`seconds: [[Double]]`) when an optional
/// `MotionSecond` telemetry field is unavailable (`nil`) or non-finite. Using a finite numeric sentinel
/// avoids JSON `null`/`NaN` so legacy `[[Double]]` parsers (`TripReplayTests`, `mta_delay_insights/trips.py`,
/// `mta_delay_insights/corpus.py`) stay 100% backward-compatible. All physical values of `relAltitudeM` lie well
/// above `-500` m and the remaining optional features are non-negative, so values `<= -900` unambiguously mark
/// missing telemetry.
let motionTraceMissingSentinel: Double = -999.0
let motionTraceSentinelCutoff: Double = -900.0

/// Column order emitted by `MotionTrace` for each row in `seconds`. Indices 0..3 are identical to the
/// original 4-column trace format (`ts`, `stepEnergy`, `pushG`, `shakeG`).
let motionTraceColumns: [String] = [
    "ts",
    "stepEnergy",
    "pushG",
    "shakeG",
    "gyroRMS",
    "pushCoherence",
    "trainBandRatio",
    "relAltitudeM",
    "stepCadence",
]

/// Summarise a ~1 second window of raw device-motion samples into one `MotionSecond`.
///
/// - Preserves exact numeric parity on `stepEnergy`, `pushG`, and `shakeG` with the original `MotionSampler`.
/// - Adds `gyroRMS` (rotation intensity), `pushCoherence` (directional alignment of horizontal acceleration),
///   and `trainBandRatio` (4–12 Hz rail vibration share of total 1.2–3.0 Hz + 4–12 Hz dynamic energy).
/// - Passes through optional barometric `relAltitudeM` and pedometer `stepCadence`.
func summarizeMotionSecond(
    ts: Double,
    samples: [RawMotionSample],
    sampleRateHz: Double = 25.0,
    relAltitudeM: Double? = nil,
    stepCadence: Double? = nil
) -> MotionSecond {
    let safeAlt = relAltitudeM.flatMap { $0.isFinite ? $0 : nil }
    let safeCadence = stepCadence.flatMap { ($0.isFinite && $0 >= 0) ? $0 : nil }

    var vert: [Double] = []
    var hx: [Double] = []
    var hy: [Double] = []
    var hz: [Double] = []
    vert.reserveCapacity(samples.count)
    hx.reserveCapacity(samples.count)
    hy.reserveCapacity(samples.count)
    hz.reserveCapacity(samples.count)

    var sumGyroSq = 0.0
    var sumHorizMag = 0.0

    for s in samples {
        guard s.vx.isFinite, s.vy.isFinite, s.vz.isFinite,
              s.gx.isFinite, s.gy.isFinite, s.gz.isFinite else { continue }
        let gn = (s.gx * s.gx + s.gy * s.gy + s.gz * s.gz).squareRoot()
        guard gn.isFinite, gn > 0 else { continue }

        let gx = s.gx / gn, gy = s.gy / gn, gz = s.gz / gn
        let v = s.vx * gx + s.vy * gy + s.vz * gz
        let hxi = s.vx - v * gx
        let hyi = s.vy - v * gy
        let hzi = s.vz - v * gz

        vert.append(v)
        hx.append(hxi)
        hy.append(hyi)
        hz.append(hzi)

        sumHorizMag += (hxi * hxi + hyi * hyi + hzi * hzi).squareRoot()
        let rx = s.rx.isFinite ? s.rx : 0.0
        let ry = s.ry.isFinite ? s.ry : 0.0
        let rz = s.rz.isFinite ? s.rz : 0.0
        sumGyroSq += rx * rx + ry * ry + rz * rz
    }

    let count = vert.count
    guard count > 0 else {
        return MotionSecond(
            ts: ts,
            stepEnergy: 0,
            pushG: 0,
            shakeG: 0,
            gyroRMS: 0,
            pushCoherence: 0,
            trainBandRatio: 0,
            relAltitudeM: safeAlt,
            stepCadence: safeCadence
        )
    }

    let n = Double(count)
    let mv = vert.reduce(0, +) / n
    let stepEnergy = vert.reduce(0) { $0 + ($1 - mv) * ($1 - mv) } / n
    let mx = hx.reduce(0, +) / n
    let my = hy.reduce(0, +) / n
    let mz = hz.reduce(0, +) / n
    let pushG = (mx * mx + my * my + mz * mz).squareRoot()

    var dev = 0.0
    for i in 0..<count {
        let dx = hx[i] - mx, dy = hy[i] - my, dz = hz[i] - mz
        dev += dx * dx + dy * dy + dz * dz
    }
    let shakeG = (dev / n).squareRoot()

    let gyroRMS = (sumGyroSq / n).squareRoot()
    let meanHorizMag = sumHorizMag / n
    let pushCoherence: Double = meanHorizMag < 1e-4
        ? 0.0
        : min(1.0, max(0.0, pushG / max(meanHorizMag, 1e-6)))

    let trainBandRatio = computeTrainBandRatio(
        vert: vert, meanVert: mv,
        hx: hx, meanHx: mx,
        hy: hy, meanHy: my,
        hz: hz, meanHz: mz,
        sampleRateHz: sampleRateHz
    )

    return MotionSecond(
        ts: ts,
        stepEnergy: stepEnergy,
        pushG: pushG,
        shakeG: shakeG,
        gyroRMS: gyroRMS,
        pushCoherence: pushCoherence,
        trainBandRatio: trainBandRatio,
        relAltitudeM: safeAlt,
        stepCadence: safeCadence
    )
}

/// Real Goertzel squared-magnitude response `|X(f)|²` of a real sequence sampled at `sampleRateHz`.
private func goertzelPower(_ x: [Double], freqHz: Double, sampleRateHz: Double) -> Double {
    let omega = 2.0 * Double.pi * freqHz / sampleRateHz
    let cosW = cos(omega)
    let sinW = sin(omega)
    let coeff = 2.0 * cosW
    var sPrev = 0.0
    var sPrev2 = 0.0
    for sample in x {
        let s = sample + coeff * sPrev - sPrev2
        sPrev2 = sPrev
        sPrev = s
    }
    let real = sPrev - cosW * sPrev2
    let imag = sinW * sPrev2
    return real * real + imag * imag
}

/// Compute the 4–12 Hz rail vibration share of combined dynamic energy across walking (1.2–3.0 Hz) and
/// rail/car vibration (4.0–12.0 Hz). Evaluates Hann-windowed Goertzel power summed across the orthogonal
/// demeaned vertical and 3D horizontal components so that:
/// - Steady DC pushes (e.g. 0.08 g train pull-away) produce zero spectral leakage.
/// - Both vertical and horizontal oscillations are captured without nonlinear rectification aliasing.
/// - Constant/flat windows return 0.0 cleanly.
private func computeTrainBandRatio(
    vert: [Double], meanVert: Double,
    hx: [Double], meanHx: Double,
    hy: [Double], meanHy: Double,
    hz: [Double], meanHz: Double,
    sampleRateHz: Double
) -> Double {
    let count = vert.count
    guard count >= 4, sampleRateHz.isFinite, sampleRateHz > 2.4 else { return 0.0 }

    let denomN = Double(count - 1)
    var wv = [Double](repeating: 0, count: count)
    var whx = [Double](repeating: 0, count: count)
    var why = [Double](repeating: 0, count: count)
    var whz = [Double](repeating: 0, count: count)

    var sumWinSq = 0.0
    for i in 0..<count {
        let w = 0.5 * (1.0 - cos(2.0 * Double.pi * Double(i) / denomN))
        sumWinSq += w * w
        wv[i] = (vert[i] - meanVert) * w
        whx[i] = (hx[i] - meanHx) * w
        why[i] = (hy[i] - meanHy) * w
        whz[i] = (hz[i] - meanHz) * w
    }
    guard sumWinSq > 0 else { return 0.0 }

    let nyquist = sampleRateHz * 0.5
    let psdScale = 2.0 / (sampleRateHz * sumWinSq)

    // Midpoint Riemann quadrature over [1.2, 3.0] Hz (9 bins × 0.2 Hz = 1.8 Hz).
    let walkDf = 0.2
    var walkRaw = 0.0
    for k in 0..<9 {
        let f = 1.2 + (Double(k) + 0.5) * walkDf
        guard f < nyquist else { break }
        walkRaw += goertzelPower(wv, freqHz: f, sampleRateHz: sampleRateHz)
            + goertzelPower(whx, freqHz: f, sampleRateHz: sampleRateHz)
            + goertzelPower(why, freqHz: f, sampleRateHz: sampleRateHz)
            + goertzelPower(whz, freqHz: f, sampleRateHz: sampleRateHz)
    }

    // Midpoint Riemann quadrature over [4.0, 12.0] Hz (16 bins × 0.5 Hz = 8.0 Hz).
    let trainDf = 0.5
    var trainRaw = 0.0
    for k in 0..<16 {
        let f = 4.0 + (Double(k) + 0.5) * trainDf
        guard f < nyquist else { break }
        trainRaw += goertzelPower(wv, freqHz: f, sampleRateHz: sampleRateHz)
            + goertzelPower(whx, freqHz: f, sampleRateHz: sampleRateHz)
            + goertzelPower(why, freqHz: f, sampleRateHz: sampleRateHz)
            + goertzelPower(whz, freqHz: f, sampleRateHz: sampleRateHz)
    }

    let walkEnergy = walkRaw * walkDf * psdScale
    let trainEnergy = trainRaw * trainDf * psdScale
    let totalEnergy = walkEnergy + trainEnergy
    guard totalEnergy.isFinite, totalEnergy >= 1e-10 else { return 0.0 }
    return min(1.0, max(0.0, trainEnergy / totalEnergy))
}

/// Encode one `MotionSecond` into a finite `Double` row matching `motionTraceColumns`.
/// Missing optional fields are written as `motionTraceMissingSentinel` (-999.0) so trace JSON never emits NaN/null.
func encodeMotionTraceRow(_ m: MotionSecond) -> [Double] {
    func roundFinite(_ x: Double, _ p: Double) -> Double {
        guard x.isFinite else { return 0.0 }
        return (x * p).rounded() / p
    }
    func roundOptional(_ x: Double?, _ p: Double) -> Double {
        guard let v = x, v.isFinite else { return motionTraceMissingSentinel }
        return (v * p).rounded() / p
    }
    return [
        roundFinite(m.ts, 10),
        roundFinite(m.stepEnergy, 10000),
        roundFinite(m.pushG, 10000),
        roundFinite(m.shakeG, 10000),
        roundOptional(m.gyroRMS, 10000),
        roundOptional(m.pushCoherence, 10000),
        roundOptional(m.trainBandRatio, 10000),
        roundOptional(m.relAltitudeM, 100),
        roundOptional(m.stepCadence, 100),
    ]
}

/// Decode one column-indexed trace row (supporting both legacy 4-column and full 9-column traces).
/// Optional fields at or below `motionTraceSentinelCutoff` (-900.0) decode back to `nil`.
func decodeMotionTraceRow(_ row: [Double], columns: [String] = motionTraceColumns) -> MotionSecond? {
    var ix: [String: Int] = [:]
    ix.reserveCapacity(columns.count)
    for (i, name) in columns.enumerated() { ix[name] = i }

    func required(_ name: String, fallbackIndex: Int) -> Double? {
        let i = ix[name] ?? fallbackIndex
        guard row.indices.contains(i), row[i].isFinite else { return nil }
        return row[i]
    }
    func optional(_ name: String) -> Double? {
        guard let i = ix[name], row.indices.contains(i) else { return nil }
        let v = row[i]
        guard v.isFinite, v > motionTraceSentinelCutoff else { return nil }
        return v
    }

    guard let ts = required("ts", fallbackIndex: 0) else { return nil }
    return MotionSecond(
        ts: ts,
        stepEnergy: required("stepEnergy", fallbackIndex: 1) ?? 0,
        pushG: required("pushG", fallbackIndex: 2) ?? 0,
        shakeG: required("shakeG", fallbackIndex: 3) ?? 0,
        gyroRMS: optional("gyroRMS"),
        pushCoherence: optional("pushCoherence"),
        trainBandRatio: optional("trainBandRatio"),
        relAltitudeM: optional("relAltitudeM"),
        stepCadence: optional("stepCadence")
    )
}

/// Pure telemetry snapshot of one validated Core Location fix, for Core/ underground and kinematics logic.
struct LocationFixTelemetry: Codable, Equatable, Sendable {
    var ts: Double
    var lat: Double
    var lon: Double
    var accuracyM: Double
    var speedMps: Double? = nil
    var courseDeg: Double? = nil
    var floorLevel: Int? = nil
    var secondsSincePrevValidFix: Double? = nil
}

/// Coarse GPS visibility regime inferred from recent location fixes and blackout timing.
enum UndergroundState: String, Codable, Equatable, Sendable {
    case outdoor
    case enteringTunnel
    case underground
    case exitingTunnel
}

/// Classify whether the phone is outdoors, descending into a station/tunnel, underground (GPS blackout or
/// sustained coarse indoor fix), or freshly re-acquiring GPS on exit from a tunnel or station.
func classifyUndergroundTransition(
    prev: LocationFixTelemetry?,
    current: LocationFixTelemetry?,
    now: Double
) -> UndergroundState {
    let goodAccuracyM = 100.0
    let extremeAccuracyM = 300.0
    let freshFixSec = 30.0
    let blackoutSec = 75.0
    let exitGapSec = 60.0

    guard let cur = current else {
        guard let p = prev else { return .underground }
        let pAge = max(0.0, now - p.ts)
        let pSubsurface = (p.floorLevel ?? 0) < 0
        if pAge > blackoutSec || p.accuracyM > goodAccuracyM || pSubsurface { return .underground }
        if pAge > freshFixSec { return .enteringTunnel }
        return .outdoor
    }

    let age = max(0.0, now - cur.ts)
    let curSubsurface = (cur.floorLevel ?? 0) < 0
    let prevSubsurface = (prev?.floorLevel ?? 0) < 0
    let prevPoor = prev.map { $0.accuracyM > goodAccuracyM || ($0.floorLevel ?? 0) < 0 } ?? false

    if age > blackoutSec {
        return .underground
    }

    if age > freshFixSec {
        if cur.accuracyM > goodAccuracyM || curSubsurface {
            return .underground
        }
        return .enteringTunnel
    }

    // Fresh fix (age <= 30 s)
    if curSubsurface {
        return prevSubsurface ? .underground : .enteringTunnel
    }

    if cur.accuracyM > goodAccuracyM {
        if cur.accuracyM > extremeAccuracyM {
            if let p = prev, p.accuracyM <= goodAccuracyM, !prevSubsurface {
                return .enteringTunnel
            }
            return .underground
        }
        return prevPoor ? .underground : .enteringTunnel
    }

    // Fresh, accurate surface fix (accuracyM <= 100 m, non-negative floor)
    let gapSec = cur.secondsSincePrevValidFix ?? prev.map { max(0.0, cur.ts - $0.ts) }
    if (gapSec ?? 0.0) >= exitGapSec || prevPoor {
        return .exitingTunnel
    }
    return .outdoor
}
