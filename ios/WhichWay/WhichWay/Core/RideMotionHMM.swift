import Foundation

// Causal 5-state motion HMM, hardware telemetry gate, barometer shift detector, and ride-adaptive
// push-bracketed station-stop detector. Pure Swift (Foundation only) so it runs identically in
// WhichWayCore tests and on-device at 1 Hz with bounded O(1) per-second memory and CPU.

/// The five hidden motion regimes of a subway trip.
enum RideMotionState: Int, CaseIterable, Codable, Equatable {
    case stillPlatform = 0
    case walking = 1
    case trainPush = 2
    case trainCruise = 3
    case trainStopped = 4

    var isOnTrain: Bool {
        self == .trainPush || self == .trainCruise || self == .trainStopped
    }
}

/// One second of summarized phone motion plus optional live hardware telemetry.
struct MotionInput: Codable, Equatable {
    var ts: Double
    var stepEnergy: Double
    var pushG: Double
    var shakeG: Double
    var gyroRMS: Double? = nil
    var pushCoherence: Double? = nil
    var trainBandRatio: Double? = nil
    var relAltitudeM: Double? = nil
    var stepCadence: Double? = nil

    init(
        ts: Double,
        stepEnergy: Double,
        pushG: Double,
        shakeG: Double,
        gyroRMS: Double? = nil,
        pushCoherence: Double? = nil,
        trainBandRatio: Double? = nil,
        relAltitudeM: Double? = nil,
        stepCadence: Double? = nil
    ) {
        self.ts = ts
        self.stepEnergy = stepEnergy
        self.pushG = pushG
        self.shakeG = shakeG
        self.gyroRMS = gyroRMS
        self.pushCoherence = pushCoherence
        self.trainBandRatio = trainBandRatio
        self.relAltitudeM = relAltitudeM
        self.stepCadence = stepCadence
    }

    /// Forwards all 4 core motion channels plus optional 5 hardware telemetry channels.
    init(_ m: MotionSecond) {
        self.ts = m.ts
        self.stepEnergy = m.stepEnergy
        self.pushG = m.pushG
        self.shakeG = m.shakeG
        self.gyroRMS = m.gyroRMS
        self.pushCoherence = m.pushCoherence
        self.trainBandRatio = m.trainBandRatio
        self.relAltitudeM = m.relAltitudeM
        self.stepCadence = m.stepCadence
    }
}

/// A station stop detected causally between sustained non-walking train pushes.
struct DetectedStationStop: Codable, Equatable {
    var startTs: Double
    var endTs: Double
    var durationSec: Double
    var confidence: Double
    var commotion: Double
}

/// A significant vertical pressure/altitude transition observed from `CMAltimeter`.
struct BarometerShift: Codable, Equatable {
    enum Kind: String, Codable, Equatable {
        case descendToSubway
        case ascendToStreet
        case levelChange
    }

    var startTs: Double
    var endTs: Double
    var deltaMeters: Double
    var kind: Kind

    /// True for any multi-level transition (`|Δz| >= 2.5 m`), distinguishing stairs/escalators
    /// from flat cross-platform transfers (`|Δz| < 1.5 m`).
    var isLevelChange: Bool { abs(deltaMeters) >= 2.5 }
}

/// Compact Codable weight set for the 5-state softmax-emission HMM (12 standardized features).
struct MotionHMMWeights: Codable, Equatable {
    var featMean: [Double]      // count 12
    var featStd: [Double]       // count 12
    var weights: [[Double]]     // 5 x 12
    var bias: [Double]          // count 5
    var logTrans: [[Double]]    // 5 x 5

    static let featureCount = 12
    static let stateCount = RideMotionState.allCases.count

    /// CV-calibrated standardization stats and physics-aligned 5-state HMM defaults.
    static let `default` = MotionHMMWeights(
        featMean: [
            0.41413, 0.76392, 1.02924, 0.03892, 0.06032, 0.07912,
            0.04297, 0.12121, 2.85866, 2.62812, 0.51221, 0.37385
        ],
        featStd: [
            0.86811, 0.56428, 0.76444, 0.05226, 0.06769, 0.15820,
            0.16494, 0.28011, 2.88140, 3.04833, 0.28111, 0.38342
        ],
        // Columns:
        // [0] log_step, [1] log_push, [2] log_shake, [3] push_med3, [4] push_max5, [5] shake_med5,
        // [6] step_max5, [7] step_frac7, [8] push_ratio, [9] shake_ratio, [10] push_drop, [11] secs_since_push_norm
        weights: [
            // 0: stillPlatform — low step, low push, low shake, low recent braking drop, long time since train push
            [-1.35, -1.15, -1.25, -0.55, -0.50, -0.45, -0.55, -1.20, -0.45, -0.50, -0.65,  1.45],
            // 1: walking — high step energy, high step_max5, high step_frac7
            [ 2.15, -0.15,  0.10, -0.10, -0.10,  0.05,  1.05,  1.85, -0.10,  0.05, -0.10,  0.15],
            // 2: trainPush — non-walking, strong sustained horizontal push, low drop, zero time since push
            [-1.10,  1.85,  0.15,  1.35,  0.95,  0.05, -0.45, -0.95,  0.95,  0.05, -1.10, -1.25],
            // 3: trainCruise — non-walking, elevated shake relative to car floor, moderate push, recent push
            [-1.05,  0.25,  1.15,  0.10,  0.20,  0.55, -0.40, -0.90,  0.25,  0.95,  0.15, -0.55],
            // 4: trainStopped — non-walking, quiet push, near-floor shake ratio, braking push_drop, recent push
            [-1.10, -0.95, -0.25, -0.75, -0.45, -0.15, -0.45, -0.95, -0.75, -0.65,  1.15, -0.35],
        ],
        bias: [0.15, -0.35, -0.10, 0.25, 0.05],
        // Sticky row-stochastic log transition matrix log P(s_t = j | s_{t-1} = i)
        logTrans: [
            // from stillPlatform
            [log(0.945), log(0.038), log(0.014), log(0.002), log(0.001)],
            // from walking
            [log(0.075), log(0.900), log(0.012), log(0.003), log(0.010)],
            // from trainPush
            [log(0.002), log(0.008), log(0.820), log(0.130), log(0.040)],
            // from trainCruise
            [log(0.002), log(0.008), log(0.045), log(0.900), log(0.045)],
            // from trainStopped
            [log(0.005), log(0.025), log(0.055), log(0.015), log(0.900)],
        ]
    )

    var isValid: Bool {
        featMean.count == Self.featureCount &&
        featStd.count == Self.featureCount &&
        weights.count == Self.stateCount &&
        weights.allSatisfy { $0.count == Self.featureCount } &&
        bias.count == Self.stateCount &&
        logTrans.count == Self.stateCount &&
        logTrans.allSatisfy { $0.count == Self.stateCount }
    }
}

/// Output emitted by `RideMotionHMM.feed(_:)` on every 1-Hz motion tick.
struct RideMotionUpdate: Equatable {
    var stateProbs: [Double]
    var dominantState: RideMotionState
    var onTrainProbability: Double
    var newStop: DetectedStationStop?
    var replacedPreviousStop: Bool
    var clearPushTs: Double?
    var barometerShift: BarometerShift?
}

/// Online causal 5-state motion HMM + hardware telemetry gate + adaptive station-stop detector.
struct RideMotionHMM: Equatable {
    // MARK: - Tunable thresholds
    var stepThreshold = 0.012
    var walkCadenceThreshold = 1.1
    var pocketJostleGyroRMS = 1.2
    var pocketJostleCoherence = 0.45
    var trainBandHigh = 0.60
    var trainBandLowCadence = 0.40
    var refractorySec = 45.0
    var offlineHoldThresholdSec = 45.0
    var onTrainEwmaAlpha = 0.30
    var model: MotionHMMWeights

    // MARK: - Observable state
    private(set) var stateProbs: [Double] = [0.70, 0.15, 0.05, 0.05, 0.05]
    private(set) var onTrainProbability: Double = 0.0
    private(set) var detectedStops: [DetectedStationStop] = []
    private(set) var altitudeShifts: [BarometerShift] = []
    private(set) var clearPushTimes: [Double] = []
    private(set) var lastTs: Double? = nil
    private(set) var tickCount: Int = 0
    private(set) var hasSeenTrainPush: Bool = false

    // MARK: - Causal O(1) sliding window buffers
    private struct BufferedSecond: Equatable {
        var ts: Double
        var stepEnergy: Double
        var pushG: Double
        var shakeG: Double
        var pushMed3: Double
        var isWalking: Bool
    }

    private var recentSeconds: [BufferedSecond] = []         // capped at 240s
    private var nwPushWindow: [Double] = []                  // capped at 180 non-walking samples
    private var nwShakeWindow: [Double] = []                 // capped at 180 non-walking samples
    private var sortedNwPush: [Double] = []                  // insertion-sorted mirror of nwPushWindow
    private var sortedNwShake: [Double] = []                 // insertion-sorted mirror of nwShakeWindow
    private var stepFlagWindow: [Double] = []                // capped at 7
    private var pushWindow3: [Double] = []                   // capped at 3
    private var pushWindow5: [Double] = []                   // capped at 5
    private var pushWindow15: [Double] = []                  // capped at 15
    private var shakeWindow5: [Double] = []                  // capped at 5
    private var stepWindow5: [Double] = []                   // capped at 5

    // Feature-level last clear push tracker (>= 2s push >= 0.045g)
    private var featPushRun: Int = 0
    private var lastFeatPushTs: Double? = nil

    // Stop-detector sustained push episode tracker (>= 3s, up to 2s internal gaps)
    private var curPushStartTs: Double? = nil
    private var curPushLastTs: Double? = nil
    private var curPushCount: Int = 0
    private var curPushConfirmed: Bool = false
    private var lastConfirmedPushEndTs: Double? = nil

    // Currently-standing / offline-hold tracker
    private var standingSinceTs: Double? = nil
    private var standingShakeCeiling: Double? = nil
    private var standingBreakRun: Int = 0
    private var hasInitializedOnTrain = false

    // Rolling 30s barometer window and active vertical excursion
    private struct AltSample: Equatable { var ts: Double; var alt: Double }
    private var altWindow: [AltSample] = []                  // last 30s
    private struct ActiveAltShift: Equatable {
        var startTs: Double
        var startAlt: Double
        var peakTs: Double
        var peakDelta: Double
        var flatRun: Int
        var shiftIndex: Int?
    }
    private var activeAltShift: ActiveAltShift? = nil
    private var lastAltVal: Double? = nil

    init(weights: MotionHMMWeights? = nil) {
        if let w = weights, w.isValid {
            self.model = w
        } else {
            self.model = .default
        }
    }

    /// Dominant state under the current forward-filtered posterior.
    var dominantState: RideMotionState {
        var bestIdx = 0
        var bestVal = -Double.infinity
        for i in 0..<stateProbs.count where stateProbs[i] > bestVal {
            bestVal = stateProbs[i]
            bestIdx = i
        }
        return RideMotionState(rawValue: bestIdx) ?? .stillPlatform
    }

    /// Net altitude change (meters) across the rolling 30-second barometer window.
    var recentAltitudeDeltaM: Double? {
        guard let first = altWindow.first, let last = altWindow.last,
              altWindow.count >= 2, last.ts - first.ts >= 2.0 else { return nil }
        return last.alt - first.alt
    }

    /// Current adaptive 25th-percentile non-walking push floor (g).
    var onlinePushP25: Double {
        guard sortedNwPush.count >= 12 else { return 0.015 }
        return max(0.008, Self.percentileSorted(sortedNwPush, q: 0.25))
    }

    /// Current adaptive 25th-percentile non-walking shake floor (g).
    var onlineShakeP25: Double {
        guard sortedNwShake.count >= 12 else { return 0.018 }
        return max(0.008, Self.percentileSorted(sortedNwShake, q: 0.25))
    }

    /// Current adaptive 50th-percentile non-walking shake level (g).
    var onlineShakeP50: Double {
        guard sortedNwShake.count >= 12 else { return 0.030 }
        return max(0.012, Self.percentileSorted(sortedNwShake, q: 0.50))
    }

    /// Current adaptive 60th-percentile non-walking shake level (g), used to reject cruising stretches.
    var onlineShakeP60: Double {
        guard sortedNwShake.count >= 12 else { return 0.035 }
        return max(0.014, Self.percentileSorted(sortedNwShake, q: 0.60))
    }

    /// Relative shake ceiling for a true station stop: strictly below cruising vibration regardless of duration.
    var stopShakeCeiling: Double {
        max(0.020, onlineShakeP60 * 0.90)
    }

    /// Adaptive quiet push ceiling used to bracket station stops.
    var quietPushThreshold: Double {
        min(0.032, max(0.018, 1.75 * onlinePushP25))
    }

    /// Adaptive sustained push onset threshold.
    var pushOnsetThreshold: Double {
        max(0.048, quietPushThreshold + 0.014)
    }

    /// True if `input` represents a non-walking, non-pocket-jostle horizontal push.
    func isClearTrainPush(_ input: MotionInput, threshold: Double? = nil) -> Bool {
        if isWalkingInput(input) { return false }
        if isPocketJostle(input) { return false }
        return input.pushG >= (threshold ?? pushOnsetThreshold)
    }

    /// True when high rotation rate plus low directional coherence indicates phone handling / pocket jostle.
    func isPocketJostle(_ input: MotionInput) -> Bool {
        guard let g = input.gyroRMS, let c = input.pushCoherence else { return false }
        return g > pocketJostleGyroRMS && c < pocketJostleCoherence
    }

    private func isWalkingInput(_ input: MotionInput) -> Bool {
        if let cad = input.stepCadence, cad >= walkCadenceThreshold { return true }
        return input.stepEnergy > stepThreshold
    }

    /// Whether the rider is currently standing quietly inside a train at a station/tunnel hold.
    func isCurrentlyStandingAtStation(now: Double) -> (sinceTs: Double, elapsedSec: Double)? {
        guard let since = standingSinceTs else { return nil }
        let elapsed = max(0.0, now - since)
        guard elapsed >= 8.0, (hasSeenTrainPush || onTrainProbability >= 0.45) else { return nil }
        return (since, elapsed)
    }

    /// Elapsed seconds of an active unplanned tunnel/station hold (> 45s while riding with zero steps and low push), else 0.
    func offlineHoldElapsedSec(now: Double) -> Double {
        guard let stand = isCurrentlyStandingAtStation(now: now),
              stand.elapsedSec >= offlineHoldThresholdSec else { return 0.0 }
        return stand.elapsedSec
    }

    /// Clear active push-episode and standing-hold trackers between rides while preserving the online noise floor,
    /// detected stop history, and barometer shifts.
    mutating func resetPushEpisodeAndStanding() {
        curPushStartTs = nil
        curPushLastTs = nil
        curPushCount = 0
        curPushConfirmed = false
        lastConfirmedPushEndTs = nil
        standingSinceTs = nil
        standingShakeCeiling = nil
        standingBreakRun = 0
    }

    /// Mark that a ride is active (manual boarding, location boarding, or resumed ride), preserving the online
    /// noise floor and trip history while resetting any stale standing-hold timer.
    mutating func markRidingStarted() {
        resetPushEpisodeAndStanding()
        hasSeenTrainPush = true
    }

    /// Reset ride state after a withdrawn/false departure (`notOnTrain`), removing stops emitted since `sinceTs`
    /// while preserving the rolling noise floor and barometer shifts.
    mutating func resetAfterFalseRide(since sinceTs: Double?) {
        resetPushEpisodeAndStanding()
        if let s = sinceTs {
            detectedStops.removeAll { $0.startTs >= s - 1.0 }
            clearPushTimes.removeAll { $0 >= s - 1.0 }
        }
        hasSeenTrainPush = false
        stateProbs = [0.70, 0.15, 0.05, 0.05, 0.05]
        onTrainProbability = 0.0
        hasInitializedOnTrain = false
    }

    /// Remove stops and pushes belonging to a withdrawn ride `[fromTs, toTs]` (or `>= fromTs` when `toTs == nil`).
    mutating func dropStops(from fromTs: Double, to toTs: Double? = nil) {
        detectedStops.removeAll { s in
            s.startTs >= fromTs - 1.0 && (toTs == nil || s.startTs <= toTs! + 1.0)
        }
        clearPushTimes.removeAll { t in
            t >= fromTs - 1.0 && (toTs == nil || t <= toTs! + 1.0)
        }
    }

    /// Feed a legacy `MotionSecond` (convenience wrapper).
    @discardableResult
    mutating func feed(_ m: MotionSecond) -> RideMotionUpdate {
        feed(MotionInput(m))
    }

    /// Advance the causal HMM, hardware telemetry gate, barometer tracker, and adaptive stop detector by 1 second.
    @discardableResult
    mutating func feed(_ input: MotionInput) -> RideMotionUpdate {
        tickCount += 1
        let ts = input.ts
        let step = max(0.0, input.stepEnergy)
        let push = max(0.0, input.pushG)
        let shake = max(0.0, input.shakeG)
        let walking = isWalkingInput(input)
        let jostle = isPocketJostle(input)
        // Effective push suppresses confirmed pocket jostles so they never pollute push windows/features.
        let effPush = jostle ? min(push, 0.015) : push

        // 1. Update O(1) sliding window buffers
        Self.appendCapped(&pushWindow3, effPush, cap: 3)
        Self.appendCapped(&pushWindow5, effPush, cap: 5)
        Self.appendCapped(&pushWindow15, effPush, cap: 15)
        Self.appendCapped(&shakeWindow5, shake, cap: 5)
        Self.appendCapped(&stepWindow5, step, cap: 5)
        Self.appendCapped(&stepFlagWindow, walking ? 1.0 : 0.0, cap: 7)

        if !walking {
            Self.appendCappedSorted(&nwPushWindow, &sortedNwPush, effPush, cap: 180)
            Self.appendCappedSorted(&nwShakeWindow, &sortedNwShake, shake, cap: 180)
        }

        // 2. Compute the 12 causal features (1:1 parity with pipeline/train_ride_model.py)
        let logStep = log1p(step * 100.0)
        let logPush = log1p(effPush * 40.0)
        let logShake = log1p(shake * 40.0)
        let pushMed3 = Self.median(pushWindow3)
        let pushMax5 = pushWindow5.max() ?? effPush
        let shakeMed5 = Self.median(shakeWindow5)
        let stepMax5 = stepWindow5.max() ?? step
        let stepFrac7 = stepFlagWindow.reduce(0.0, +) / Double(max(1, stepFlagWindow.count))

        let pFloor = sortedNwPush.count >= 12 ? max(0.008, Self.percentileSorted(sortedNwPush, q: 0.25)) : 0.018
        let sFloor = sortedNwShake.count >= 12 ? max(0.008, Self.percentileSorted(sortedNwShake, q: 0.25)) : 0.018
        let pushRatio = min(12.0, max(0.0, pushMed3 / pFloor))
        let shakeRatio = min(12.0, max(0.0, shakeMed5 / sFloor))

        let pushPeak15 = pushWindow15.max() ?? effPush
        let pushDrop = min(1.0, max(0.0, (pushPeak15 - pushMed3) / max(pushPeak15, 0.02)))

        if !walking && !jostle && push >= 0.045 {
            featPushRun += 1
            if featPushRun >= 2 { lastFeatPushTs = ts }
        } else {
            featPushRun = 0
        }
        let secsSincePush = lastFeatPushTs.map { max(0.0, ts - $0) } ?? 120.0
        let secsSincePushNorm = min(1.0, max(0.0, secsSincePush / 90.0))

        let features: [Double] = [
            logStep, logPush, logShake,
            pushMed3, pushMax5, shakeMed5, stepMax5, stepFrac7,
            pushRatio, shakeRatio, pushDrop, secsSincePushNorm
        ]

        // 3. Softmax emissions + hardware telemetry gate
        let emissionLogProbs = computeLogEmissions(features: features, input: input, jostle: jostle)

        // 4. Online Forward-Filter HMM step
        if tickCount == 1 {
            let initPrior = [log(0.50), log(0.20), log(0.10), log(0.10), log(0.10)]
            let logPost = zip(initPrior, emissionLogProbs).map(+)
            stateProbs = Self.softmax(logPost)
        } else {
            let K = MotionHMMWeights.stateCount
            var logPred = [Double](repeating: -Double.infinity, count: K)
            for j in 0..<K {
                var terms = [Double](repeating: -Double.infinity, count: K)
                for i in 0..<K {
                    let prev = max(stateProbs[i], 1e-12)
                    terms[i] = log(prev) + model.logTrans[i][j]
                }
                logPred[j] = Self.logSumExp(terms) + emissionLogProbs[j]
            }
            stateProbs = Self.softmax(logPred)
        }

        let rawOnTrain = stateProbs[RideMotionState.trainPush.rawValue]
            + stateProbs[RideMotionState.trainCruise.rawValue]
            + stateProbs[RideMotionState.trainStopped.rawValue]
        if !hasInitializedOnTrain {
            onTrainProbability = rawOnTrain
            hasInitializedOnTrain = true
        } else {
            onTrainProbability = onTrainEwmaAlpha * rawOnTrain + (1.0 - onTrainEwmaAlpha) * onTrainProbability
        }

        // Append buffered second for backward stop-arrival pinpointing
        Self.appendCapped(
            &recentSeconds,
            BufferedSecond(ts: ts, stepEnergy: step, pushG: effPush, shakeG: shake, pushMed3: pushMed3, isWalking: walking),
            cap: 240
        )

        // 5. Online Adaptive Push-Bracketed + Relative-Shake + 45s Refractory Stop Detector
        let (newStop, replacedPrev, clearPushTs) = updateStopDetector(input: input, ts: ts)

        // 6. Standing / Offline-Hold tracker
        updateStandingTracker(input: input, ts: ts, pushMed3: pushMed3, walking: walking, jostle: jostle)

        // 7. Barometer rolling window & shift classification
        let baroShift = updateBarometer(ts: ts, relAltitudeM: input.relAltitudeM)

        lastTs = ts
        return RideMotionUpdate(
            stateProbs: stateProbs,
            dominantState: dominantState,
            onTrainProbability: onTrainProbability,
            newStop: newStop,
            replacedPreviousStop: replacedPrev,
            clearPushTs: clearPushTs,
            barometerShift: baroShift
        )
    }

    // MARK: - Emission + Hardware Telemetry Gate

    private func computeLogEmissions(features: [Double], input: MotionInput, jostle: Bool) -> [Double] {
        let K = MotionHMMWeights.stateCount
        let D = MotionHMMWeights.featureCount
        var z = [Double](repeating: 0.0, count: D)
        for d in 0..<D {
            let sd = max(model.featStd[d], 1e-4)
            z[d] = min(8.0, max(-8.0, (features[d] - model.featMean[d]) / sd))
        }

        var logits = [Double](repeating: 0.0, count: K)
        for k in 0..<K {
            var s = model.bias[k]
            let row = model.weights[k]
            for d in 0..<D {
                s += row[d] * z[d]
            }
            logits[k] = s
        }

        // Hardware telemetry gate (applied only when live iPhone telemetry is populated)
        if jostle {
            logits[RideMotionState.trainPush.rawValue] -= 3.5
            logits[RideMotionState.stillPlatform.rawValue] += 0.6
        } else if let g = input.gyroRMS, let c = input.pushCoherence {
            if g < 0.35 && c >= 0.70 && input.pushG >= 0.045 && !isWalkingInput(input) {
                logits[RideMotionState.trainPush.rawValue] += 1.4
                logits[RideMotionState.stillPlatform.rawValue] -= 0.8
            }
        }

        if let cad = input.stepCadence {
            if cad >= walkCadenceThreshold {
                logits[RideMotionState.walking.rawValue] += 2.6
                logits[RideMotionState.stillPlatform.rawValue] -= 1.2
                logits[RideMotionState.trainPush.rawValue] -= 1.5
                logits[RideMotionState.trainStopped.rawValue] -= 1.2
            } else if cad < trainBandLowCadence {
                logits[RideMotionState.walking.rawValue] -= 0.6
            }
        }

        if let band = input.trainBandRatio {
            let lowCad = (input.stepCadence ?? 0.0) < trainBandLowCadence && input.stepEnergy <= stepThreshold
            if band >= trainBandHigh && lowCad {
                logits[RideMotionState.trainCruise.rawValue] += 1.6
                logits[RideMotionState.stillPlatform.rawValue] -= 1.1
                logits[RideMotionState.walking.rawValue] -= 0.9
            } else if band <= 0.30 && (input.stepCadence ?? 0.0) >= 0.8 {
                logits[RideMotionState.walking.rawValue] += 0.9
            }
        }

        let probs = Self.softmax(logits)
        return probs.map { log(max($0, 1e-6)) }
    }

    // MARK: - Adaptive Push-Bracketed Station-Stop Detector

    private mutating func updateStopDetector(input: MotionInput, ts: Double) -> (DetectedStationStop?, Bool, Double?) {
        let quietThr = quietPushThreshold
        let pushOn = max(0.048, quietThr + 0.014)
        let isPush = isClearTrainPush(input, threshold: pushOn)

        var confirmedPushTs: Double? = nil
        var emittedStop: DetectedStationStop? = nil
        var replacedPrev = false

        if isPush {
            if curPushCount == 0 {
                curPushStartTs = ts
                curPushLastTs = ts
                curPushCount = 1
                curPushConfirmed = false
            } else if let last = curPushLastTs, ts - last <= 2.0 {
                curPushLastTs = ts
                curPushCount += 1
            } else {
                // Gap > 2s: close prior episode if confirmed, then begin new episode
                if curPushConfirmed, let prevEnd = curPushLastTs {
                    lastConfirmedPushEndTs = prevEnd
                }
                curPushStartTs = ts
                curPushLastTs = ts
                curPushCount = 1
                curPushConfirmed = false
            }

            // Confirm episode on its 3rd clear push second
            if curPushCount >= 3 && !curPushConfirmed, let epStart = curPushStartTs {
                curPushConfirmed = true
                hasSeenTrainPush = true
                confirmedPushTs = epStart
                clearPushTimes.append(epStart)
                if clearPushTimes.count > 200 { clearPushTimes.removeFirst(clearPushTimes.count - 200) }

                if let prevEnd = lastConfirmedPushEndTs {
                    let gap = epStart - prevEnd
                    if gap >= 10.0 && gap <= 180.0 {
                        if let cand = extractStop(prevPushEnd: prevEnd, nextPushStart: epStart, quietThr: quietThr) {
                            let (accepted, replaced) = insertWithRefractory(cand)
                            if accepted {
                                emittedStop = cand
                                replacedPrev = replaced
                            }
                        }
                    }
                }
            }
        } else if curPushCount > 0, let last = curPushLastTs, ts - last > 2.0 {
            if curPushConfirmed {
                lastConfirmedPushEndTs = last
            }
            curPushStartTs = nil
            curPushLastTs = nil
            curPushCount = 0
            curPushConfirmed = false
        }

        return (emittedStop, replacedPrev, confirmedPushTs)
    }

    private func extractStop(prevPushEnd: Double, nextPushStart: Double, quietThr: Double) -> DetectedStationStop? {
        let span = recentSeconds.filter { $0.ts > prevPushEnd && $0.ts < nextPushStart }
        guard span.count >= 6 else { return nil }

        // Walk backwards from pull-away while 3s-median push remains below quietThr
        var k = span.count - 1
        while k > 0 && span[k - 1].pushMed3 < quietThr {
            k -= 1
        }
        let arriveTs = span[k].ts
        let dur = nextPushStart - arriveTs
        guard dur >= 8.0 else { return nil }

        let dwellSlice = span[k...]
        guard !dwellSlice.isEmpty else { return nil }

        let walkCount = dwellSlice.reduce(0) { $0 + ($1.isWalking ? 1 : 0) }
        let walkFrac = Double(walkCount) / Double(dwellSlice.count)
        guard walkFrac <= 0.30 else { return nil }

        let standShakes = dwellSlice.map(\.shakeG)
        let standShake = Self.median(standShakes)
        let shakeCeiling = stopShakeCeiling
        // Strictly reject high-shake cruising stretches regardless of duration.
        guard standShake <= shakeCeiling else { return nil }

        // Score confidence and commotion
        let shakeP60 = onlineShakeP60
        let quietRatio = max(0.0, min(1.0, 1.0 - standShake / max(shakeP60 * 1.25, 0.02)))
        let durFactor = max(0.0, min(1.0, (dur - 6.0) / 24.0))
        let walkPenalty = 1.0 - min(1.0, walkFrac / 0.35)
        let confidence = min(0.99, max(0.15, 0.25 + 0.35 * durFactor + 0.25 * quietRatio + 0.15 * walkPenalty))
        let commotion = min(1.0, max(0.0, 0.65 * walkFrac + 0.35 * min(1.0, standShake / max(shakeP60 * 1.25, 0.02))))

        return DetectedStationStop(
            startTs: arriveTs,
            endTs: nextPushStart,
            durationSec: dur,
            confidence: confidence,
            commotion: commotion
        )
    }

    private func stopQualityScore(_ s: DetectedStationStop) -> Double {
        s.confidence * min(s.durationSec, 45.0) * (1.0 - 0.5 * s.commotion)
    }

    private mutating func insertWithRefractory(_ candidate: DetectedStationStop) -> (accepted: Bool, replaced: Bool) {
        if let last = detectedStops.last, candidate.startTs - last.startTs < refractorySec {
            if stopQualityScore(candidate) > stopQualityScore(last) {
                detectedStops[detectedStops.count - 1] = candidate
                return (true, true)
            }
            return (false, false)
        }
        detectedStops.append(candidate)
        if detectedStops.count > 200 { detectedStops.removeFirst(detectedStops.count - 200) }
        return (true, false)
    }

    // MARK: - Standing / Offline-Hold Tracker

    private mutating func updateStandingTracker(
        input: MotionInput,
        ts: Double,
        pushMed3: Double,
        walking: Bool,
        jostle: Bool
    ) {
        let onTrainContext = hasSeenTrainPush || onTrainProbability >= 0.45
        let quietPush = pushMed3 < quietPushThreshold && (jostle || input.pushG < pushOnsetThreshold)
        let entryCeiling = max(0.022, onlineShakeP60 * 0.92)
        // Once standing begins, keep the onset ceiling so a long tunnel hold does not pull p60 down onto itself.
        let activeCeiling = standingShakeCeiling.map { max($0, entryCeiling) } ?? entryCeiling
        let quietShake = input.shakeG <= activeCeiling

        if onTrainContext && !walking && quietPush && quietShake {
            standingBreakRun = 0
            if standingSinceTs == nil {
                standingSinceTs = ts
                standingShakeCeiling = entryCeiling
            }
        } else if walking {
            // Steps immediately end a quiet station/tunnel hold
            standingSinceTs = nil
            standingShakeCeiling = nil
            standingBreakRun = 0
        } else {
            standingBreakRun += 1
            // Require 2 consecutive non-quiet seconds (or a confirmed push) to break a hold,
            // so a 1-second jostle doesn't reset an active tunnel hold clock.
            if standingBreakRun >= 2 || isClearTrainPush(input) {
                standingSinceTs = nil
                standingShakeCeiling = nil
                standingBreakRun = 0
            }
        }
    }

    // MARK: - Barometer Shift Detector

    private mutating func updateBarometer(ts: Double, relAltitudeM: Double?) -> BarometerShift? {
        guard let alt = relAltitudeM, alt.isFinite else { return nil }

        altWindow.append(AltSample(ts: ts, alt: alt))
        while let first = altWindow.first, ts - first.ts > 30.0 {
            altWindow.removeFirst()
        }

        let prevAlt = lastAltVal
        lastAltVal = alt

        // If we are inside an active vertical excursion, either extend it or close it
        if var active = activeAltShift {
            let curDelta = alt - active.startAlt
            let sameSign = (active.peakDelta >= 0 && curDelta >= 0) || (active.peakDelta <= 0 && curDelta <= 0)
            let extended = sameSign && abs(curDelta) >= abs(active.peakDelta)

            if extended {
                active.peakDelta = curDelta
                active.peakTs = ts
                active.flatRun = 0
            } else if let p = prevAlt, abs(alt - p) < 0.12 {
                active.flatRun += 1
            } else if abs(curDelta - active.peakDelta) >= 0.8 {
                // Reversed direction: finalize old excursion and evaluate fresh start below
                activeAltShift = nil
                return evaluateNewBarometerShift(ts: ts, alt: alt)
            }

            var updatedShift: BarometerShift? = nil
            if abs(active.peakDelta) >= 2.5 {
                let kind = Self.classifyAltitudeDelta(active.peakDelta)
                let shift = BarometerShift(
                    startTs: active.startTs,
                    endTs: active.peakTs,
                    deltaMeters: active.peakDelta,
                    kind: kind
                )
                if let idx = active.shiftIndex, idx < altitudeShifts.count {
                    if altitudeShifts[idx] != shift {
                        altitudeShifts[idx] = shift
                        updatedShift = shift
                    }
                } else {
                    active.shiftIndex = altitudeShifts.count
                    altitudeShifts.append(shift)
                    updatedShift = shift
                }
            }

            if active.flatRun >= 3 || ts - active.startTs >= 30.0 {
                activeAltShift = nil
            } else {
                activeAltShift = active
            }
            return updatedShift
        }

        return evaluateNewBarometerShift(ts: ts, alt: alt)
    }

    private mutating func evaluateNewBarometerShift(ts: Double, alt: Double) -> BarometerShift? {
        // Find the most recent sample inside the 30s window achieving the largest excursion into `alt`
        // (preferring the latest tied sample pinpoints the actual onset of stairs rather than flat platform time before it).
        guard altWindow.count >= 2 else { return nil }
        var bestAnchor: AltSample? = nil
        var bestAbs = 0.0
        for s in altWindow where ts - s.ts >= 2.0 {
            // Avoid re-counting altitude already captured by the previous shift
            if let lastEnd = altitudeShifts.last?.endTs, s.ts < lastEnd { continue }
            let d = abs(alt - s.alt)
            if d > bestAbs + 0.15 {
                bestAbs = d
                bestAnchor = s
            } else if d >= bestAbs - 0.15 && d >= 2.5 {
                bestAnchor = s
                bestAbs = max(bestAbs, d)
            }
        }
        guard let anchor = bestAnchor, bestAbs >= 2.5 else { return nil }
        let delta = alt - anchor.alt
        let shift = BarometerShift(
            startTs: anchor.ts,
            endTs: ts,
            deltaMeters: delta,
            kind: Self.classifyAltitudeDelta(delta)
        )
        let idx = altitudeShifts.count
        altitudeShifts.append(shift)
        activeAltShift = ActiveAltShift(
            startTs: anchor.ts,
            startAlt: anchor.alt,
            peakTs: ts,
            peakDelta: delta,
            flatRun: 0,
            shiftIndex: idx
        )
        return shift
    }

    static func classifyAltitudeDelta(_ deltaMeters: Double) -> BarometerShift.Kind {
        if deltaMeters <= -3.5 { return .descendToSubway }
        if deltaMeters >= 3.5 { return .ascendToStreet }
        return .levelChange
    }

    // MARK: - Numerical Helpers

    private static func appendCapped<T>(_ buf: inout [T], _ value: T, cap: Int) {
        buf.append(value)
        if buf.count > cap { buf.removeFirst(buf.count - cap) }
    }

    private static func lowerBound(_ sorted: [Double], _ target: Double) -> Int {
        var lo = 0
        var hi = sorted.count
        while lo < hi {
            let mid = (lo + hi) >> 1
            if sorted[mid] < target { lo = mid + 1 } else { hi = mid }
        }
        return lo
    }

    private static func appendCappedSorted(_ fifo: inout [Double], _ sorted: inout [Double], _ value: Double, cap: Int) {
        if fifo.count >= cap {
            let old = fifo.removeFirst()
            let idx = lowerBound(sorted, old)
            if idx < sorted.count && sorted[idx] == old {
                sorted.remove(at: idx)
            }
        }
        fifo.append(value)
        let ins = lowerBound(sorted, value)
        sorted.insert(value, at: ins)
    }

    private static func percentileSorted(_ s: [Double], q: Double) -> Double {
        guard !s.isEmpty else { return 0.0 }
        if s.count == 1 { return s[0] }
        let pos = min(1.0, max(0.0, q)) * Double(s.count - 1)
        let lo = Int(floor(pos))
        let hi = min(s.count - 1, lo + 1)
        let frac = pos - Double(lo)
        return s[lo] + frac * (s[hi] - s[lo])
    }

    private static func median(_ values: [Double]) -> Double {
        guard !values.isEmpty else { return 0.0 }
        let s = values.sorted()
        let mid = s.count / 2
        return s.count % 2 == 1 ? s[mid] : 0.5 * (s[mid - 1] + s[mid])
    }

    private static func percentile(_ values: [Double], q: Double) -> Double {
        guard !values.isEmpty else { return 0.0 }
        let s = values.sorted()
        if s.count == 1 { return s[0] }
        let pos = min(1.0, max(0.0, q)) * Double(s.count - 1)
        let lo = Int(floor(pos))
        let hi = min(s.count - 1, lo + 1)
        let frac = pos - Double(lo)
        return s[lo] + frac * (s[hi] - s[lo])
    }

    private static func logSumExp(_ values: [Double]) -> Double {
        guard let m = values.max(), m.isFinite else { return -Double.infinity }
        var sum = 0.0
        for v in values where v.isFinite {
            sum += exp(v - m)
        }
        return m + log(max(sum, 1e-300))
    }

    private static func softmax(_ logits: [Double]) -> [Double] {
        let lse = logSumExp(logits)
        guard lse.isFinite else {
            let u = 1.0 / Double(max(1, logits.count))
            return [Double](repeating: u, count: logits.count)
        }
        let exps = logits.map { exp($0 - lse) }
        let total = exps.reduce(0.0, +)
        guard total > 0 else {
            let u = 1.0 / Double(max(1, logits.count))
            return [Double](repeating: u, count: logits.count)
        }
        return exps.map { $0 / total }
    }
}
