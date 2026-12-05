import Foundation

// Per-leg online calibration during an active ride: clipped-Kalman per-trip feed-lag estimation,
// monotonic physical stop-progress tracking, and conservative ETA/interval adjustment for
// realized onboard delay and unreported underground/tunnel holds.

extension ClientModel {
    /// Expected/median/p90 remaining hold duration for an active hold of `elapsed` seconds.
    func remainingHold(elapsed: Double) -> RemainingHold {
        Predictor.remainingHold(holdSurvival, elapsed: elapsed)
    }
}

/// Adjusted arrival window produced by `OnlineTripCalibrator`.
struct CalibratedArrival: Equatable {
    var arriveTs: Double
    var loTs: Double
    var hiTs: Double
    var lagOffsetSec: Double
    var feltHoldSec: Double
    var matchedStopIdx: Int?
    var source: String
    var note: String?
}

/// Live per-leg calibrator combining clipped-Kalman feed-lag tracking with physical stop progress and hold detection.
struct OnlineTripCalibrator: Equatable {
    static let defaultKalmanGain = 0.25
    static let residualClipSec = 35.0
    static let lagBoundSec = 40.0
    static let holdTriggerSec = 45.0

    /// Kalman gain for per-trip feed-lag residual updates.
    var kalmanGain: Double = OnlineTripCalibrator.defaultKalmanGain
    /// Estimated residual (seconds) relative to `PlatformTiming.recordedLag(route:)`, bounded `[-40, +40]`.
    private(set) var lagOffsetSec: Double
    /// Number of lag observations folded into `lagOffsetSec`.
    private(set) var lagObservationCount: Int = 0

    /// Highest stop index monotonically matched to a felt station stop on this leg.
    private(set) var lastMatchedStopIdx: Int? = nil
    /// Timestamp of the last felt stop matched to `lastMatchedStopIdx`.
    private(set) var lastMatchedStopTs: Double? = nil
    /// Number of felt stops matched monotonically on this leg.
    private(set) var matchedStopCount: Int = 0
    /// Smoothed realized onboard schedule deviation (seconds; positive = running behind modeled stop times).
    private(set) var realizedDelaySec: Double = 0.0
    /// Active unreported tunnel/station hold duration detected by `RideMotionHMM` (seconds).
    private(set) var feltHoldSec: Double = 0.0

    init(personalRouteLagOffset: Double = 0.0, kalmanGain: Double = OnlineTripCalibrator.defaultKalmanGain) {
        self.lagOffsetSec = Self.clamp(personalRouteLagOffset, lo: -Self.lagBoundSec, hi: Self.lagBoundSec)
        self.kalmanGain = min(1.0, max(0.01, kalmanGain))
    }

    // MARK: - Adjusted Platform & Pull-Away Timing

    /// Calibrated platform arrival time from a feed stop timestamp.
    func adjustedPlatformTs(feedTs: Double, route: String) -> Double {
        PlatformTiming.atPlatform(feedTs, route: route) - lagOffsetSec
    }

    /// Calibrated doors-open time from a feed stop timestamp.
    func adjustedDoorsOpenTs(feedTs: Double, route: String) -> Double {
        adjustedPlatformTs(feedTs: feedTs, route: route) + PlatformTiming.doorsOpenSec
    }

    /// Calibrated pull-away time from a feed stop timestamp.
    func adjustedPullAwayTs(feedTs: Double, route: String) -> Double {
        adjustedPlatformTs(feedTs: feedTs, route: route) + PlatformTiming.dwellSec
    }

    // MARK: - Clipped-Kalman Lag Updates

    /// Update `lagOffsetSec` from a direct observed lag `feedTs - actualPlatformArrivalTs`.
    @discardableResult
    mutating func observeLag(observedLagSec: Double, route: String) -> Double {
        guard observedLagSec.isFinite else { return lagOffsetSec }
        let baseLag = PlatformTiming.recordedLag(route: route)
        let obsResidual = Self.clamp(observedLagSec - baseLag, lo: -Self.residualClipSec, hi: Self.residualClipSec)
        let innovation = Self.clamp(obsResidual - lagOffsetSec, lo: -Self.residualClipSec, hi: Self.residualClipSec)
        lagOffsetSec = Self.clamp(lagOffsetSec + kalmanGain * innovation, lo: -Self.lagBoundSec, hi: Self.lagBoundSec)
        lagObservationCount += 1
        return lagOffsetSec
    }

    /// Update `lagOffsetSec` from a corroborated felt departure against the feed's boarding stop time.
    @discardableResult
    mutating func observeDeparture(feltDepartTs: Double, feedBoardTs: Double, route: String) -> Double {
        let observedLag = feedBoardTs + PlatformTiming.dwellSec - feltDepartTs
        return observeLag(observedLagSec: observedLag, route: route)
    }

    /// Record a matched felt station stop whose feed time is confirmed (train passed the stop).
    /// Updates both the clipped-Kalman lag estimate and the physical progress / delay state.
    mutating func observeMatchedStop(
        stopIdx: Int,
        feltArriveTs: Double,
        feedStopTs: Double,
        route: String,
        modeledStopP50Ts: Double? = nil,
        updateLag: Bool = true
    ) {
        if let prevIdx = lastMatchedStopIdx, stopIdx < prevIdx { return }
        // Measure realized schedule deviation BEFORE mutating lagOffsetSec for this stop
        let refFeed = modeledStopP50Ts ?? feedStopTs
        let expectedPlatform = adjustedPlatformTs(feedTs: refFeed, route: route)
        let dev = Self.clamp(feltArriveTs - expectedPlatform, lo: -240.0, hi: 480.0)
        if matchedStopCount == 0 {
            realizedDelaySec = dev
        } else {
            realizedDelaySec = 0.65 * realizedDelaySec + 0.35 * dev
        }
        lastMatchedStopIdx = stopIdx
        lastMatchedStopTs = feltArriveTs
        matchedStopCount += 1

        if updateLag {
            let observedLag = feedStopTs - feltArriveTs
            _ = observeLag(observedLagSec: observedLag, route: route)
        }
    }

    // MARK: - Physical Progress & Offline Hold Tracking

    /// Match newly felt station stops monotonically against the candidate train's stop schedule and update hold state.
    mutating func updateProgress(
        feltStops: [DetectedStationStop],
        stopTs: [Int: Double],
        route: String,
        boardIdx: Int,
        predPoints: [Int: (p50: Double, lo: Double, hi: Double)] = [:],
        progressIdx: Int? = nil,
        feltHoldSec: Double = 0.0
    ) {
        self.feltHoldSec = max(0.0, feltHoldSec)

        let newStops = feltStops
            .sorted { $0.startTs < $1.startTs }
            .filter { stop in
                guard let lastTs = lastMatchedStopTs else { return true }
                return stop.startTs > lastTs + 15.0
            }
        let orderedCandidateIndices = stopTs.keys.filter { $0 > boardIdx }.sorted()
        guard !orderedCandidateIndices.isEmpty, !newStops.isEmpty else { return }

        var nextCandPos = 0
        if let lastIdx = lastMatchedStopIdx {
            nextCandPos = orderedCandidateIndices.firstIndex(where: { $0 > lastIdx }) ?? orderedCandidateIndices.count
        }

        for (stopOffset, stop) in newStops.enumerated() {
            guard nextCandPos < orderedCandidateIndices.count else { break }
            let remainingStops = newStops.count - stopOffset
            let availableCands = orderedCandidateIndices.count - nextCandPos
            // Leave room for subsequent felt stops whenever enough candidate stops remain.
            let maxCandPos = availableCands >= remainingStops
                ? orderedCandidateIndices.count - remainingStops
                : orderedCandidateIndices.count - 1

            var bestPos: Int? = nil
            var bestScore = Double.infinity
            var bestRawErr = Double.infinity
            let priorShift = matchedStopCount > 0 ? realizedDelaySec : 0.0

            for pos in nextCandPos...maxCandPos {
                let idx = orderedCandidateIndices[pos]
                guard let feedT = stopTs[idx] else { continue }
                let refFeed = predPoints[idx]?.p50 ?? feedT
                let expectedPlatform = adjustedPlatformTs(feedTs: refFeed, route: route)
                let rawErr = abs(stop.startTs - expectedPlatform)
                let shiftedErr = abs(stop.startTs - (expectedPlatform + priorShift))
                let skipped = Double(pos - nextCandPos)
                let score = shiftedErr + skipped * 35.0
                if score < bestScore {
                    bestScore = score
                    bestRawErr = rawErr
                    bestPos = pos
                }
            }

            if let pos = bestPos, bestRawErr <= 180.0 {
                let idx = orderedCandidateIndices[pos]
                if let feedT = stopTs[idx] {
                    // Only update feed lag when the feed has already passed this stop (or no progressIdx given)
                    let passed = progressIdx.map { $0 > idx } ?? true
                    observeMatchedStop(
                        stopIdx: idx,
                        feltArriveTs: stop.startTs,
                        feedStopTs: feedT,
                        route: route,
                        modeledStopP50Ts: predPoints[idx]?.p50,
                        updateLag: passed
                    )
                    nextCandPos = pos + 1
                }
            }
        }
    }

    /// Update the active unreported hold timer directly (e.g. from `RideMotionHMM.offlineHoldElapsedSec(now:)`).
    mutating func setFeltHold(seconds: Double) {
        feltHoldSec = max(0.0, seconds)
    }

    // MARK: - Arrival Window Calibration

    /// Adjust the modeled arrival time and 80% interval for realized onboard stop progress and active offline holds.
    func adjustArrival(
        baseArriveTs: Double,
        baseLoTs: Double?,
        baseHiTs: Double?,
        feedArriveTs: Double?,
        now: Double,
        clientModel: ClientModel?,
        route: String
    ) -> CalibratedArrival {
        let horizon = max(0.0, baseArriveTs - now)
        let cal = Predictor.calibrationAt(clientModel, route: route, horizon: horizon)
        var lo = baseLoTs ?? (baseArriveTs + (cal.p10 - cal.bias))
        var hi = baseHiTs ?? (baseArriveTs + (cal.p90 - cal.bias))
        var eta = baseArriveTs
        var source = "base"
        var note: String? = nil

        // 1. Apply conservatively shrunk realized onboard delay/advance from matched felt stops
        if matchedStopCount > 0 {
            let trust = Double(matchedStopCount) / (Double(matchedStopCount) + 2.0)
            let appliedShift = Self.clamp(realizedDelaySec * trust * 0.70, lo: -180.0, hi: 360.0)
            if abs(appliedShift) >= 5.0 {
                eta += appliedShift
                lo += appliedShift
                hi += appliedShift
                if abs(appliedShift) >= 15.0 {
                    source = "onboard-stops"
                    let sec = Int(abs(appliedShift).rounded())
                    note = appliedShift > 0 ? "running ~\(sec)s behind" : "running ~\(sec)s ahead"
                }
            }
        }

        // 2. Apply survival-modeled remaining hold when an unreported onboard hold >= 45s is active
        if feltHoldSec >= Self.holdTriggerSec {
            let rem = clientModel?.remainingHold(elapsed: feltHoldSec)
                ?? Predictor.remainingHold(nil, elapsed: feltHoldSec)
            // Avoid double-counting if the feed/Predictor has already baked in a hold cushion
            let existingHoldCushion = feedArriveTs.map { max(0.0, baseArriveTs - $0) } ?? 0.0
            let unreflectedExpected = max(0.0, rem.expected - existingHoldCushion)
            let unreflectedLo = max(0.0, min(rem.expected, rem.p50) - existingHoldCushion)
            let unreflectedHi = max(0.0, max(rem.expected, rem.p90) - existingHoldCushion)

            if unreflectedExpected > 1.0 {
                eta += unreflectedExpected
                lo += unreflectedLo
                hi += unreflectedHi
                source = "onboard-hold"
                let heldSec = Int(feltHoldSec.rounded())
                let addMin = max(1, Int((unreflectedExpected / 60.0).rounded()))
                note = "holding \(heldSec)s onboard · +\(addMin)m est"
            }
        }

        // Preserve monotonic, future-anchored interval invariants: now <= lo <= eta <= hi
        eta = max(now, eta)
        lo = max(now, min(eta, lo))
        hi = max(eta, hi)

        return CalibratedArrival(
            arriveTs: eta,
            loTs: lo,
            hiTs: hi,
            lagOffsetSec: lagOffsetSec,
            feltHoldSec: feltHoldSec,
            matchedStopIdx: lastMatchedStopIdx,
            source: source,
            note: note
        )
    }

    private static func clamp(_ v: Double, lo: Double, hi: Double) -> Double {
        min(hi, max(lo, v))
    }
}
