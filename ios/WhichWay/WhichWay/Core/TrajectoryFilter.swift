import Foundation

// Joint Multi-Leg Bayesian Trajectory Particle Filter in numerically stable log-probability space.
// Unifies monotonic DP stop-sequence alignment, causal transfer & barometer/walk consistency,
// accuracy-weighted coarse spatial GPS likelihood (up to 350 m), and bounded personal corridor priors.

/// Candidate joint state across a 1- or 2-leg subway trip.
enum TrajectoryHypothesis: Equatable {
    case waitingAtOrigin
    case leg0(train: BoardingCandidate)
    case waitingAtTransfer(leg0: BoardingCandidate, station: String, stopIdx: Int, offTs: Double, isPlanned: Bool)
    case transferred(leg0: BoardingCandidate, station: String, stopIdx: Int, offTs: Double, leg1: BoardingCandidate, isPlanned: Bool)
    case stayedOn(leg0: BoardingCandidate, pastStation: String, pastIdx: Int)

    /// Deterministic sort key for tie-breaking.
    var stableKey: String {
        switch self {
        case .waitingAtOrigin:
            return "0|wait"
        case .leg0(let t):
            return "1|leg0|\(t.trainId)"
        case .waitingAtTransfer(let l0, let st, let idx, _, _):
            return "2|xferWait|\(l0.trainId)|\(st)|\(idx)"
        case .transferred(let l0, let st, let idx, _, let l1, _):
            return "3|xfer|\(l0.trainId)|\(st)|\(idx)|\(l1.trainId)"
        case .stayedOn(let l0, let st, let idx):
            return "4|stay|\(l0.trainId)|\(st)|\(idx)"
        }
    }

    var isOnTrain: Bool {
        switch self {
        case .leg0, .transferred, .stayedOn: return true
        case .waitingAtOrigin, .waitingAtTransfer: return false
        }
    }

    var leg0Train: BoardingCandidate? {
        switch self {
        case .waitingAtOrigin: return nil
        case .leg0(let t): return t
        case .waitingAtTransfer(let l0, _, _, _, _): return l0
        case .transferred(let l0, _, _, _, _, _): return l0
        case .stayedOn(let l0, _, _): return l0
        }
    }

    var leg1Train: BoardingCandidate? {
        if case .transferred(_, _, _, _, let l1, _) = self { return l1 }
        return nil
    }
}

/// Transfer station metadata and connecting Leg 1 train candidates (planned or earlier/alternate).
struct TrajectoryTransferOption: Equatable {
    var station: String
    /// Stop index on each Leg 0 line key (use `"*"` for a wildcard index across all Leg 0 lines).
    var leg0StopIdxByKey: [String: Int]
    var acrossPlatform: Bool
    var plannedWalkSec: Double
    var isPlanned: Bool
    var personalWalkSec: Double? = nil
    var personalAbsAltitudeM: Double? = nil
    var leg1Candidates: [BoardingCandidate] = []
    var plannedLeg1Keys: Set<String> = []
    var leg1LineFit: [String: Double] = [:]

    init(
        station: String,
        leg0StopIdxByKey: [String: Int],
        acrossPlatform: Bool,
        plannedWalkSec: Double = 0,
        isPlanned: Bool,
        personalWalkSec: Double? = nil,
        personalAbsAltitudeM: Double? = nil,
        leg1Candidates: [BoardingCandidate] = [],
        plannedLeg1Keys: Set<String> = [],
        leg1LineFit: [String: Double] = [:]
    ) {
        self.station = station
        self.leg0StopIdxByKey = leg0StopIdxByKey
        self.acrossPlatform = acrossPlatform
        self.plannedWalkSec = plannedWalkSec
        self.isPlanned = isPlanned
        self.personalWalkSec = personalWalkSec
        self.personalAbsAltitudeM = personalAbsAltitudeM
        self.leg1Candidates = leg1Candidates
        self.plannedLeg1Keys = plannedLeg1Keys
        self.leg1LineFit = leg1LineFit
    }

    /// Convenience initializer when a single stop index applies across the Leg 0 line(s).
    init(
        station: String,
        stopIdx: Int,
        acrossPlatform: Bool,
        plannedWalkSec: Double = 0,
        isPlanned: Bool,
        personalWalkSec: Double? = nil,
        personalAbsAltitudeM: Double? = nil,
        leg1Candidates: [BoardingCandidate] = [],
        plannedLeg1Keys: Set<String> = [],
        leg1LineFit: [String: Double] = [:]
    ) {
        self.init(
            station: station,
            leg0StopIdxByKey: ["*": stopIdx],
            acrossPlatform: acrossPlatform,
            plannedWalkSec: plannedWalkSec,
            isPlanned: isPlanned,
            personalWalkSec: personalWalkSec,
            personalAbsAltitudeM: personalAbsAltitudeM,
            leg1Candidates: leg1Candidates,
            plannedLeg1Keys: plannedLeg1Keys,
            leg1LineFit: leg1LineFit
        )
    }

    func stopIdx(for leg0: BoardingCandidate) -> Int? {
        if let idx = leg0StopIdxByKey[leg0.key] { return idx }
        if let wild = leg0StopIdxByKey["*"] { return wild }
        return isPlanned ? leg0.alightIdx : nil
    }
}

/// Unified multimodal evidence snapshot consumed by `TrajectoryFilter`.
struct TrajectoryEvidence {
    var now: Double
    var leg0DepartedTs: Double? = nil
    /// Known pull-away timestamp of Leg 1 when the rider has already boarded Leg 1 (used to score Leg 1 departure & position).
    var leg1DepartedTs: Double? = nil
    var feltStops: [DetectedStationStop] = []
    var clearPushTimes: [Double] = []
    var walkBursts: [(startTs: Double, durationSec: Double)] = []
    var altitudeShifts: [BarometerShift] = []
    var gpsFixes: [(ts: Double, lat: Double, lon: Double, accuracyM: Double, speedMps: Double?)] = []
    var personalPrior: CorridorPrior? = nil
    var lagOffsetSec: Double = 0.0
    /// Optional per-train modeled p50/lo/hi stop arrival windows (in platform stop-arrival epoch seconds).
    var modeledStopWindows: [String: [Int: (p50: Double, lo: Double, hi: Double)]] = [:]
    /// Optional spatial coordinate lookup `(lineKey, stopIdx) -> (lat, lon)`.
    var stopCoordinate: ((String, Int) -> (lat: Double, lon: Double)?)? = nil
    /// Platform line fit (`platformLineFit`) for Leg 0 candidates (e.g., 0.05 for lines leading away from the trip).
    var leg0LineFit: [String: Double] = [:]
}

/// Scored hypothesis entry inside `TrajectoryPosterior`.
struct ScoredTrajectoryHypothesis: Equatable {
    var hypothesis: TrajectoryHypothesis
    var probability: Double
    var logWeight: Double
}

/// Normalized joint posterior returned by `TrajectoryFilter.evaluate(...)`.
struct TrajectoryPosterior {
    var hypotheses: [ScoredTrajectoryHypothesis]
    var bestHypothesis: TrajectoryHypothesis
    var confidence: Double
    var marginOverRunnerUp: Double
    var onTrainProbability: Double
    var leg0TrainProbs: [String: Double]
    var leg1TrainProbs: [String: Double]
    var bestTransfer: (station: String, offTs: Double, leg1: BoardingCandidate?, isPlanned: Bool, prob: Double)?

    /// Total posterior mass for having transferred (or waiting to transfer) at `station`.
    func transferProbability(at station: String) -> Double {
        var sum = 0.0
        for item in hypotheses {
            switch item.hypothesis {
            case .waitingAtTransfer(_, let st, _, _, _) where st == station:
                sum += item.probability
            case .transferred(_, let st, _, _, _, _) where st == station:
                sum += item.probability
            default:
                break
            }
        }
        return sum
    }

    func probability(of hypothesis: TrajectoryHypothesis) -> Double {
        hypotheses.first(where: { $0.hypothesis == hypothesis })?.probability ?? 0.0
    }
}

/// Joint Multi-Leg Bayesian Trajectory Particle Filter.
struct TrajectoryFilter {
    // Timing & alignment parameters
    var recordedLag: (String) -> Double = { PlatformTiming.recordedLag(route: $0) }
    var dwellSec: Double = PlatformTiming.dwellSec
    /// Offset from station entry (`feedTs - lag`) to coming to rest at the platform (`~18 s`).
    var stopArrivalOffsetSec: Double = 18.0
    var defaultStopSigmaSec: Double = 45.0
    var minStopSigmaSec: Double = 30.0
    var stopMatchFloor: Double = 0.015
    /// Moderate penalty for skipping an expected past stop (`exp(-0.55) ≈ 0.58`, calibrated to HMM stop recall so
    /// on-corridor express vs local separates cleanly while `lineFit` prevents off-corridor expresses from hijacking locals).
    var missedStopLogPenalty: Double = -0.55
    /// Strong penalty for an extra felt stop a candidate train does not make (separates express vs local).
    var extraFeltStopLogPenalty: Double = -3.80
    var departureSigmaSec: Double = 40.0
    var terminalDepartureSigmaSec: Double = 120.0
    var departureFloor: Double = 0.02

    // Spatial GPS parameters
    var maxGpsAccuracyM: Double = 350.0
    var baseGpsSigmaM: Double = 120.0
    var gpsFloor: Double = 0.002

    // Personal prior cap (guarantees contradictory GPS / stop sequences always override habit)
    var maxPersonalPriorLogMag: Double = 1.80

    // MARK: - Timing Helpers

    func effectiveLag(for route: String, evidence: TrajectoryEvidence) -> Double {
        recordedLag(route) + evidence.lagOffsetSec
    }

    func expectedPullAwayTs(for train: BoardingCandidate, evidence: TrajectoryEvidence) -> Double {
        train.boardTs - effectiveLag(for: train.route, evidence: evidence) + dwellSec
    }

    func expectedStopWindow(
        for train: BoardingCandidate,
        stopIdx: Int,
        evidence: TrajectoryEvidence
    ) -> (ts: Double, sigma: Double)? {
        if let win = evidence.modeledStopWindows[train.trainId]?[stopIdx] {
            let sigma = max(minStopSigmaSec, (win.hi - win.lo) / 2.56)
            return (win.p50, sigma)
        }
        let feedTs: Double? = train.stopTs[stopIdx] ?? (train.alightIdx == stopIdx ? train.alightTs : nil)
        guard let f = feedTs else { return nil }
        let ts = f - effectiveLag(for: train.route, evidence: evidence) + stopArrivalOffsetSec
        return (ts, defaultStopSigmaSec)
    }

    func minTransferSec(for option: TrajectoryTransferOption) -> Double {
        if let personal = option.personalWalkSec, personal > 0 {
            return option.acrossPlatform ? max(5.0, min(personal * 0.5, 15.0)) : max(10.0, 0.5 * personal)
        }
        if option.acrossPlatform { return 5.0 }
        return max(15.0, 0.5 * option.plannedWalkSec)
    }

    // MARK: - 1. Monotonic Stop-Sequence Alignment (DP)

    /// Dynamic programming monotonic alignment of felt station stops against a train's expected stop sequence.
    func stopSequenceLogLikelihood(
        feltStops: [DetectedStationStop],
        candidate: BoardingCandidate,
        afterIdx: Int? = nil,
        upToIdx: Int? = nil,
        startTs: Double? = nil,
        endTs: Double,
        evidence: TrajectoryEvidence
    ) -> Double {
        let minIdx = afterIdx ?? candidate.boardIdx
        let filteredFelt = feltStops
            .filter { s in
                if let lo = startTs, s.startTs < lo { return false }
                return s.startTs <= endTs + 30.0
            }
            .sorted { $0.startTs < $1.startTs }

        // Gather ordered expected stops past `minIdx` (up to `upToIdx` if bounded)
        var idxSet = Set(candidate.stopTs.keys)
        if let ai = candidate.alightIdx, candidate.alightTs != nil { idxSet.insert(ai) }
        if let wins = evidence.modeledStopWindows[candidate.trainId] {
            for k in wins.keys { idxSet.insert(k) }
        }

        let orderedIndices = idxSet
            .filter { $0 > minIdx && (upToIdx == nil || $0 <= upToIdx!) }
            .sorted()

        var expected: [(idx: Int, ts: Double, sigma: Double)] = []
        for idx in orderedIndices {
            guard let win = expectedStopWindow(for: candidate, stopIdx: idx, evidence: evidence) else { continue }
            if let lo = startTs, win.ts < lo - 90.0 { continue }
            if win.ts <= endTs + 90.0 {
                expected.append((idx, win.ts, win.sigma))
            }
        }

        let F = filteredFelt.count
        let E = expected.count

        if F == 0 && E == 0 { return 0.0 }
        if E == 0 {
            // Train has no expected stops in window, yet rider felt stops.
            // If train has no stop schedule at all, stay neutral unless other stops exist.
            if idxSet.filter({ $0 > minIdx }).isEmpty { return 0.0 }
            return filteredFelt.reduce(0.0) { acc, s in
                acc + extraFeltStopLogPenalty * (0.5 + 0.5 * min(1.0, max(0.0, s.confidence)))
            }
        }

        // dp[i][j] = best log-likelihood aligning felt[0..<i] to expected[0..<j]
        let negInf = -1e12
        var dp = [[Double]](repeating: [Double](repeating: negInf, count: E + 1), count: F + 1)
        dp[0][0] = 0.0

        for j in 1...E {
            let miss = expected[j - 1].ts <= endTs - 35.0 ? missedStopLogPenalty : 0.0
            dp[0][j] = dp[0][j - 1] + miss
        }
        if F > 0 {
            for i in 1...F {
                let confScale = 0.5 + 0.5 * min(1.0, max(0.0, filteredFelt[i - 1].confidence))
                dp[i][0] = dp[i - 1][0] + extraFeltStopLogPenalty * confScale
            }

            for i in 1...F {
                let fStop = filteredFelt[i - 1]
                let confScale = 0.5 + 0.5 * min(1.0, max(0.0, fStop.confidence))
                let extraPen = extraFeltStopLogPenalty * confScale

                for j in 1...E {
                    let eStop = expected[j - 1]
                    let dt = abs(fStop.startTs - eStop.ts)
                    let z = dt / max(minStopSigmaSec, eStop.sigma)
                    let like = stopMatchFloor + (1.0 - stopMatchFloor) * exp(-0.5 * z * z)
                    let matchScore = dp[i - 1][j - 1] + log(like)

                    let missPen = eStop.ts <= endTs - 35.0 ? missedStopLogPenalty : 0.0
                    let skipExpected = dp[i][j - 1] + missPen
                    let skipFelt = dp[i - 1][j] + extraPen

                    dp[i][j] = max(matchScore, max(skipExpected, skipFelt))
                }
            }
        }

        return dp[F][E]
    }

    // MARK: - 2. Transfer Feasibility & Sensor Consistency

    /// Score causal transfer window, walk bursts, barometer altitude shifts, and post-transfer motion/stops.
    func transferLogLikelihood(
        leg0: BoardingCandidate,
        option: TrajectoryTransferOption,
        stopIdx: Int,
        offTs: Double,
        leg1: BoardingCandidate?,
        evidence: TrajectoryEvidence
    ) -> Double {
        var logL = 0.0
        let minXfer = minTransferSec(for: option)

        // Causal feasibility check for boarded connecting train
        var leg1PullAway: Double? = nil
        if let l1 = leg1 {
            if l1.trainId == leg0.trainId { return -Double.infinity }
            let pull = expectedPullAwayTs(for: l1, evidence: evidence)
            if let dep1 = evidence.leg1DepartedTs {
                // When Leg 1 pull-away is already observed, keep lag-tolerant causal bounds so departure likelihood discriminates cleanly.
                guard pull >= offTs - 45.0, pull <= max(evidence.now, dep1) + 90.0 else {
                    return -Double.infinity
                }
            } else {
                guard pull >= offTs + minXfer, pull <= evidence.now + 35.0 else {
                    return -Double.infinity
                }
            }
            leg1PullAway = pull
        }

        // Transfer sensor window
        let windowStart = offTs - 25.0
        let defaultSpan = option.acrossPlatform ? 60.0 : max(90.0, option.plannedWalkSec * 2.2)
        let windowEnd = leg1PullAway.map { max($0 + 15.0, offTs + 40.0) } ?? min(evidence.now + 10.0, offTs + defaultSpan)

        // Walk burst consistency
        let walkSec = evidence.walkBursts.reduce(0.0) { acc, b in
            let bEnd = b.startTs + max(0.0, b.durationSec)
            let overlap = max(0.0, min(bEnd, windowEnd) - max(b.startTs, windowStart))
            return acc + overlap
        }
        let expectedWalk = option.personalWalkSec ?? option.plannedWalkSec

        if option.acrossPlatform {
            // NEVER penalize zero steps for cross-platform step-across transfers!
            if walkSec >= 3.0 && walkSec <= 28.0 {
                logL += 0.35
            } else if walkSec >= 60.0 {
                logL -= 0.85
            }
        } else {
            let walkHitThreshold = max(8.0, min(35.0, 0.25 * expectedWalk))
            if walkSec >= walkHitThreshold {
                logL += 1.45
            } else if walkSec == 0.0 && expectedWalk >= 45.0 {
                logL -= 1.25
            }
        }

        // Barometer altitude shift consistency
        let nearbyShifts = evidence.altitudeShifts.filter { sh in
            sh.endTs >= windowStart && sh.startTs <= windowEnd + 15.0
        }
        let maxAbsAlt = nearbyShifts.map { abs($0.deltaMeters) }.max() ?? 0.0

        if option.acrossPlatform {
            // A large vertical stairs/escalator shift contradicts a flat same-platform step-across.
            if maxAbsAlt >= 2.5 {
                logL -= 2.40
            } else if !evidence.altitudeShifts.isEmpty && maxAbsAlt < 1.5 {
                logL += 0.15
            }
        } else {
            let expectsStairs = (option.personalAbsAltitudeM ?? 3.0) >= 2.0
            if maxAbsAlt >= 2.5 {
                logL += 1.90
            } else if expectsStairs && maxAbsAlt < 1.0 && walkSec == 0.0 {
                logL -= 0.35
            }
        }

        // Pre-transfer stop alignment on Leg 0 up to `stopIdx`
        logL += stopSequenceLogLikelihood(
            feltStops: evidence.feltStops,
            candidate: leg0,
            afterIdx: leg0.boardIdx,
            upToIdx: stopIdx,
            startTs: evidence.leg0DepartedTs,
            endTs: offTs + 25.0,
            evidence: evidence
        )

        if let l1 = leg1, let pull = leg1PullAway {
            // Felt station stops occurring strictly between alighting leg0 and boarding leg1 contradict waiting on a platform
            let waitGapLo = offTs + 25.0
            let waitGapHi = pull - 15.0
            if waitGapHi > waitGapLo {
                let midStops = evidence.feltStops.filter { $0.startTs > waitGapLo && $0.startTs < waitGapHi }
                for s in midStops {
                    logL += extraFeltStopLogPenalty * (0.5 + 0.5 * min(1.0, max(0.0, s.confidence)))
                }
                let midPushes = evidence.clearPushTimes.filter { $0 > offTs + 35.0 && $0 < pull - 25.0 }
                logL += max(-6.0, Double(midPushes.count) * -1.8)
            }

            // Post-transfer stop alignment on Leg 1
            let postStart = evidence.leg1DepartedTs.map { max(offTs + 15.0, $0 - 15.0) } ?? max(offTs + 25.0, pull - 15.0)
            logL += stopSequenceLogLikelihood(
                feltStops: evidence.feltStops,
                candidate: l1,
                afterIdx: l1.boardIdx,
                upToIdx: nil,
                startTs: postStart,
                endTs: evidence.now,
                evidence: evidence
            )

            // Post-transfer departure corroboration: exact Leg 1 departure & position likelihood when known,
            // else nearest post-transfer clear push when inferring an unobserved transfer.
            if let dep1 = evidence.leg1DepartedTs {
                logL += departureLogLikelihood(for: l1, allCandidates: option.leg1Candidates, depTs: dep1, evidence: evidence)
            } else {
                let postPushes = evidence.clearPushTimes.filter { $0 >= offTs - 5.0 }
                if !postPushes.isEmpty {
                    let nearestPushErr = postPushes.map { abs($0 - pull) }.min() ?? Double.infinity
                    let pLike = 0.12 + 0.88 * exp(-0.5 * pow(nearestPushErr / 35.0, 2))
                    logL += log(pLike)
                }
            }
        } else {
            // Waiting at transfer platform: post-transfer station stops or train pushes contradict still waiting
            let postStops = evidence.feltStops.filter { $0.startTs > offTs + 35.0 }
            for s in postStops {
                logL += -3.50 * (0.5 + 0.5 * min(1.0, max(0.0, s.confidence)))
            }
            let postPushes = evidence.clearPushTimes.filter { $0 > offTs + 35.0 }
            logL += max(-8.0, Double(postPushes.count) * -2.0)
        }

        return logL
    }

    // MARK: - 3. Accuracy-Weighted Spatial GPS Likelihood

    /// Accepts fixes up to 350 m accuracy, scoring each candidate's interpolated/nearest stop with σ = √(120² + acc²).
    func gpsLogLikelihood(for hypothesis: TrajectoryHypothesis, evidence: TrajectoryEvidence) -> Double {
        guard let coordLookup = evidence.stopCoordinate, !evidence.gpsFixes.isEmpty else { return 0.0 }
        let usableFixes = evidence.gpsFixes.filter {
            $0.accuracyM > 0 && $0.accuracyM <= maxGpsAccuracyM && $0.lat.isFinite && $0.lon.isFinite
        }
        guard !usableFixes.isEmpty else { return 0.0 }

        var logL = 0.0
        for fix in usableFixes {
            guard let expectedCoord = predictedCoordinate(
                for: hypothesis,
                at: fix.ts,
                coordLookup: coordLookup,
                evidence: evidence
            ) else { continue }

            let distM = haversineM((fix.lat, fix.lon), expectedCoord)
            let sigma = (baseGpsSigmaM * baseGpsSigmaM + fix.accuracyM * fix.accuracyM).squareRoot()
            let z = distM / max(1.0, sigma)
            let like = gpsFloor + (1.0 - gpsFloor) * exp(-0.5 * z * z)
            logL += log(like)
        }
        return logL
    }

    private func predictedCoordinate(
        for hypothesis: TrajectoryHypothesis,
        at ts: Double,
        coordLookup: (String, Int) -> (lat: Double, lon: Double)?,
        evidence: TrajectoryEvidence
    ) -> (lat: Double, lon: Double)? {
        switch hypothesis {
        case .waitingAtOrigin:
            return nil
        case .leg0(let train), .stayedOn(let train, _, _):
            return trainCoordinate(train, at: ts, coordLookup: coordLookup, evidence: evidence)
        case .waitingAtTransfer(let leg0, _, let stopIdx, let offTs, _):
            if ts <= offTs {
                return trainCoordinate(leg0, at: ts, coordLookup: coordLookup, evidence: evidence)
            }
            return coordLookup(leg0.key, stopIdx)
        case .transferred(let leg0, _, let stopIdx, let offTs, let leg1, _):
            if ts <= offTs {
                return trainCoordinate(leg0, at: ts, coordLookup: coordLookup, evidence: evidence)
            }
            let leg1Pull = expectedPullAwayTs(for: leg1, evidence: evidence)
            if ts <= leg1Pull {
                return coordLookup(leg1.key, leg1.boardIdx) ?? coordLookup(leg0.key, stopIdx)
            }
            return trainCoordinate(leg1, at: ts, coordLookup: coordLookup, evidence: evidence)
        }
    }

    private func trainCoordinate(
        _ train: BoardingCandidate,
        at ts: Double,
        coordLookup: (String, Int) -> (lat: Double, lon: Double)?,
        evidence: TrajectoryEvidence
    ) -> (lat: Double, lon: Double)? {
        var pts: [(ts: Double, coord: (lat: Double, lon: Double))] = []
        if let boardCoord = coordLookup(train.key, train.boardIdx) {
            pts.append((expectedPullAwayTs(for: train, evidence: evidence), boardCoord))
        }
        var idxSet = Set(train.stopTs.keys)
        if let ai = train.alightIdx, train.alightTs != nil { idxSet.insert(ai) }
        if let wins = evidence.modeledStopWindows[train.trainId] {
            for k in wins.keys { idxSet.insert(k) }
        }
        for idx in idxSet.sorted() where idx > train.boardIdx {
            guard let win = expectedStopWindow(for: train, stopIdx: idx, evidence: evidence),
                  let coord = coordLookup(train.key, idx) else { continue }
            pts.append((win.ts, coord))
        }
        guard !pts.isEmpty else { return nil }
        pts.sort { $0.ts < $1.ts }

        if ts <= pts[0].ts { return pts[0].coord }
        if ts >= pts[pts.count - 1].ts { return pts[pts.count - 1].coord }

        for i in 0..<(pts.count - 1) {
            let a = pts[i], b = pts[i + 1]
            if ts >= a.ts && ts <= b.ts {
                let dt = b.ts - a.ts
                if dt <= 1e-6 { return a.coord }
                let f = (ts - a.ts) / dt
                return (
                    lat: a.coord.lat + f * (b.coord.lat - a.coord.lat),
                    lon: a.coord.lon + f * (b.coord.lon - a.coord.lon)
                )
            }
        }
        return pts.last?.coord
    }

    // MARK: - 4. Personalized Corridor & Transfer Prior

    /// Combines route plan prior with bounded `CorridorPrior` (leg 0 affinity + transfer station + corridor line-set).
    func priorLogProbability(
        for hypothesis: TrajectoryHypothesis,
        transferOption: TrajectoryTransferOption?,
        evidence: TrajectoryEvidence
    ) -> Double {
        let personal = evidence.personalPrior
        let trust = personal.map { $0.totalWeight / ($0.totalWeight + 2.0) } ?? 0.0

        func leg0PlanLogPrior(_ c: BoardingCandidate) -> Double {
            var p = c.onLeg ? 0.0 : (c.samePlatform ? -0.35 : -1.60)
            if c.chosen { p += 0.35 }
            if !c.onLeg, let fit = evidence.leg0LineFit[c.key] {
                p += log(max(0.05, min(1.0, fit)))
            }
            return p
        }

        func leg0PersonalBoost(_ c: BoardingCandidate) -> Double {
            guard let pr = personal, trust > 0, !pr.leg0Shares.isEmpty else { return 0.0 }
            let s = pr.leg0Share(c.key)
            return min(0.95, max(-0.95, trust * (1.8 * s - 0.6)))
        }

        func transferPersonalBoost(station: String, leg1: BoardingCandidate?) -> Double {
            guard let pr = personal, trust > 0 else { return 0.0 }
            var delta = 0.0
            if !pr.transferStationShares.isEmpty {
                let stShare = pr.transferStationShare(station)
                delta += min(1.0, max(-0.8, trust * (2.0 * stShare - 0.7)))
            }
            if let l1 = leg1 {
                if pr.isInTransferCorridor(at: station, key: l1.key) {
                    // Full corridor credit for any line in the rider's active transfer set (e.g. {A_N, C_N})
                    delta += trust * (0.65 + 0.25 * pr.transferLineShare(at: station, key: l1.key))
                } else if pr.transferCorridorLines[station] != nil {
                    delta -= trust * 0.65
                }
            }
            return delta
        }

        switch hypothesis {
        case .waitingAtOrigin:
            return evidence.leg0DepartedTs == nil ? 0.40 : -2.50

        case .leg0(let train):
            let personalPart = Self.clamp(leg0PersonalBoost(train), lo: -maxPersonalPriorLogMag, hi: maxPersonalPriorLogMag)
            return leg0PlanLogPrior(train) + personalPart

        case .stayedOn(let leg0, _, _):
            let personalPart = Self.clamp(leg0PersonalBoost(leg0), lo: -maxPersonalPriorLogMag, hi: maxPersonalPriorLogMag)
            return leg0PlanLogPrior(leg0) - 0.35 + personalPart

        case .waitingAtTransfer(let leg0, let station, _, _, let isPlanned):
            let base = leg0PlanLogPrior(leg0) + (isPlanned ? -0.30 : -0.90)
            let personalPart = Self.clamp(
                leg0PersonalBoost(leg0) + transferPersonalBoost(station: station, leg1: nil),
                lo: -maxPersonalPriorLogMag,
                hi: maxPersonalPriorLogMag
            )
            return base + personalPart

        case .transferred(let leg0, let station, _, _, let leg1, let isPlanned):
            var base = leg0PlanLogPrior(leg0) + (isPlanned ? 0.0 : -0.60)
            if let opt = transferOption, !opt.plannedLeg1Keys.isEmpty {
                if opt.plannedLeg1Keys.contains(leg1.key) {
                    base += 0.20
                } else {
                    base += leg1.samePlatform ? -0.50 : -1.60
                    if let fit = opt.leg1LineFit[leg1.key] {
                        base += log(max(0.05, min(1.0, fit)))
                    }
                }
            } else if leg1.chosen {
                base += 0.20
            }
            let personalPart = Self.clamp(
                leg0PersonalBoost(leg0) + transferPersonalBoost(station: station, leg1: leg1),
                lo: -maxPersonalPriorLogMag,
                hi: maxPersonalPriorLogMag
            )
            return base + personalPart
        }
    }

    // MARK: - Departure Evidence Helper

    private func departureLogLikelihood(
        for cand: BoardingCandidate,
        allCandidates: [BoardingCandidate],
        depTs: Double?,
        evidence: TrajectoryEvidence
    ) -> Double {
        guard let depTs = depTs else { return 0.0 }
        let expPull = expectedPullAwayTs(for: cand, evidence: evidence)
        let sigma = cand.atOrigin ? terminalDepartureSigmaSec : departureSigmaSec
        let dt = depTs - expPull
        let like = departureFloor + (1.0 - departureFloor) * exp(-0.5 * (dt / sigma) * (dt / sigma))
        var logL = log(like) + log(departureSigmaSec / sigma)

        let hasPositions = allCandidates.contains { $0.stoppedAtBoardTs != nil }
        if hasPositions {
            if let stoppedAt = cand.stoppedAtBoardTs {
                let pLike = 0.30 + 0.70 * exp(-0.5 * pow(max(0.0, depTs - stoppedAt - 15.0) / 60.0, 2))
                logL += log(pLike)
            } else {
                logL += log(0.30)
            }
        }
        return logL
    }

    // MARK: - Joint Evaluation

    /// Evaluate the joint Bayesian posterior over waiting, Leg 0, waiting at transfer, transferred, and stayed-on hypotheses.
    func evaluate(
        leg0Candidates: [BoardingCandidate],
        transferOptions: [TrajectoryTransferOption] = [],
        evidence: TrajectoryEvidence
    ) -> TrajectoryPosterior {
        var raw: [(hypothesis: TrajectoryHypothesis, logWeight: Double)] = []

        // 1. Waiting at origin
        var waitLogW = priorLogProbability(for: .waitingAtOrigin, transferOption: nil, evidence: evidence)
        if evidence.leg0DepartedTs != nil { waitLogW -= 3.50 }
        waitLogW += max(-10.0, Double(evidence.clearPushTimes.count) * -2.50)
        waitLogW += max(-12.0, Double(evidence.feltStops.count) * -3.00)
        raw.append((.waitingAtOrigin, waitLogW))

        let plannedOption = transferOptions.first(where: { $0.isPlanned })

        // 2. Leg 0, Stayed-On, Waiting-At-Transfer, and Transferred hypotheses
        for leg0 in leg0Candidates {
            let depLogL = departureLogLikelihood(for: leg0, allCandidates: leg0Candidates, depTs: evidence.leg0DepartedTs, evidence: evidence)

            // Determine whether leg0 has passed the planned transfer station
            var passedPlanned: (station: String, idx: Int, offTs: Double)? = nil
            if let pOpt = plannedOption,
               let pIdx = pOpt.stopIdx(for: leg0),
               pIdx > leg0.boardIdx,
               let pWin = expectedStopWindow(for: leg0, stopIdx: pIdx, evidence: evidence) {
                let pastByClock = evidence.now >= pWin.ts + 30.0
                let pastByFeed = (leg0.progressIdx ?? 0) > pIdx
                if pastByClock || pastByFeed {
                    passedPlanned = (pOpt.station, pIdx, pWin.ts)
                }
            }

            if let past = passedPlanned {
                let hyp = TrajectoryHypothesis.stayedOn(leg0: leg0, pastStation: past.station, pastIdx: past.idx)
                var logW = priorLogProbability(for: hyp, transferOption: plannedOption, evidence: evidence)
                logW += depLogL
                logW += stopSequenceLogLikelihood(
                    feltStops: evidence.feltStops,
                    candidate: leg0,
                    afterIdx: leg0.boardIdx,
                    upToIdx: nil,
                    startTs: evidence.leg0DepartedTs,
                    endTs: evidence.now,
                    evidence: evidence
                )
                // If clear pushes occur after planned transfer, reward matching leg0's own departure from past stop
                let postPushes = evidence.clearPushTimes.filter { $0 >= past.offTs - 5.0 }
                if !postPushes.isEmpty {
                    let leg0DepartPlanned = past.offTs + max(10.0, dwellSec - stopArrivalOffsetSec)
                    let nearest = postPushes.map { abs($0 - leg0DepartPlanned) }.min() ?? Double.infinity
                    let pLike = 0.12 + 0.88 * exp(-0.5 * pow(nearest / 35.0, 2))
                    logW += log(pLike)
                }
                logW += gpsLogLikelihood(for: hyp, evidence: evidence)
                raw.append((hyp, logW))
            } else {
                let hyp = TrajectoryHypothesis.leg0(train: leg0)
                var logW = priorLogProbability(for: hyp, transferOption: nil, evidence: evidence)
                logW += depLogL
                logW += stopSequenceLogLikelihood(
                    feltStops: evidence.feltStops,
                    candidate: leg0,
                    afterIdx: leg0.boardIdx,
                    upToIdx: nil,
                    startTs: evidence.leg0DepartedTs,
                    endTs: evidence.now,
                    evidence: evidence
                )
                logW += gpsLogLikelihood(for: hyp, evidence: evidence)
                raw.append((hyp, logW))
            }

            // Transfer branches at each applicable transfer station (planned or earlier)
            let leg0Start = evidence.leg0DepartedTs ?? expectedPullAwayTs(for: leg0, evidence: evidence)
            for opt in transferOptions {
                guard let sIdx = opt.stopIdx(for: leg0),
                      sIdx > leg0.boardIdx,
                      let stopWin = expectedStopWindow(for: leg0, stopIdx: sIdx, evidence: evidence),
                      stopWin.ts > leg0Start - 30.0,
                      evidence.now >= stopWin.ts - 20.0 else { continue }

                let offTs = stopWin.ts

                // Waiting at transfer
                let waitXfer = TrajectoryHypothesis.waitingAtTransfer(
                    leg0: leg0,
                    station: opt.station,
                    stopIdx: sIdx,
                    offTs: offTs,
                    isPlanned: opt.isPlanned
                )
                let waitXferLike = transferLogLikelihood(
                    leg0: leg0,
                    option: opt,
                    stopIdx: sIdx,
                    offTs: offTs,
                    leg1: nil,
                    evidence: evidence
                )
                if waitXferLike.isFinite {
                    let logW = priorLogProbability(for: waitXfer, transferOption: opt, evidence: evidence)
                        + depLogL
                        + waitXferLike
                        + gpsLogLikelihood(for: waitXfer, evidence: evidence)
                    raw.append((waitXfer, logW))
                }

                // Transferred onto each causally feasible Leg 1 candidate (hierarchical prior split across feasible trains)
                var feasibleXfer: [(hypothesis: TrajectoryHypothesis, logWeight: Double)] = []
                for leg1 in opt.leg1Candidates where leg1.trainId != leg0.trainId {
                    let xferLike = transferLogLikelihood(
                        leg0: leg0,
                        option: opt,
                        stopIdx: sIdx,
                        offTs: offTs,
                        leg1: leg1,
                        evidence: evidence
                    )
                    guard xferLike.isFinite else { continue }
                    let hyp = TrajectoryHypothesis.transferred(
                        leg0: leg0,
                        station: opt.station,
                        stopIdx: sIdx,
                        offTs: offTs,
                        leg1: leg1,
                        isPlanned: opt.isPlanned
                    )
                    let logW = priorLogProbability(for: hyp, transferOption: opt, evidence: evidence)
                        + depLogL
                        + xferLike
                        + gpsLogLikelihood(for: hyp, evidence: evidence)
                    feasibleXfer.append((hyp, logW))
                }
                if !feasibleXfer.isEmpty {
                    let splitNorm = log(Double(feasibleXfer.count))
                    for item in feasibleXfer {
                        raw.append((item.hypothesis, item.logWeight - splitNorm))
                    }
                }
            }
        }

        // 3. Numerically stable log-sum-exp normalization + deterministic tie-breaking
        let finiteRaw = raw.filter { $0.logWeight.isFinite }
        guard let maxLogW = finiteRaw.map(\.logWeight).max() else {
            let fallback = ScoredTrajectoryHypothesis(hypothesis: .waitingAtOrigin, probability: 1.0, logWeight: 0.0)
            return TrajectoryPosterior(
                hypotheses: [fallback],
                bestHypothesis: .waitingAtOrigin,
                confidence: 1.0,
                marginOverRunnerUp: 1.0,
                onTrainProbability: 0.0,
                leg0TrainProbs: [:],
                leg1TrainProbs: [:],
                bestTransfer: nil
            )
        }

        var sumExp = 0.0
        for item in finiteRaw {
            sumExp += exp(item.logWeight - maxLogW)
        }
        let logZ = maxLogW + log(max(sumExp, 1e-300))

        let scored: [ScoredTrajectoryHypothesis] = finiteRaw
            .map { item in
                ScoredTrajectoryHypothesis(
                    hypothesis: item.hypothesis,
                    probability: exp(item.logWeight - logZ),
                    logWeight: item.logWeight
                )
            }
            .sorted { a, b in
                if abs(a.probability - b.probability) > 1e-12 {
                    return a.probability > b.probability
                }
                return a.hypothesis.stableKey < b.hypothesis.stableKey
            }

        let best = scored.first?.hypothesis ?? .waitingAtOrigin
        let conf = scored.first?.probability ?? 0.0
        let runnerUp = scored.count > 1 ? scored[1].probability : 0.0

        var onTrain = 0.0
        var leg0Probs: [String: Double] = [:]
        var leg1Probs: [String: Double] = [:]
        var transferStationProb: [String: Double] = [:]
        var bestEntryByStation: [String: (offTs: Double, leg1: BoardingCandidate?, isPlanned: Bool, prob: Double)] = [:]

        for item in scored {
            if item.hypothesis.isOnTrain { onTrain += item.probability }
            if let l0 = item.hypothesis.leg0Train {
                leg0Probs[l0.trainId, default: 0.0] += item.probability
            }
            if let l1 = item.hypothesis.leg1Train {
                leg1Probs[l1.trainId, default: 0.0] += item.probability
            }
            switch item.hypothesis {
            case .waitingAtTransfer(_, let st, _, let offTs, let isPlanned):
                transferStationProb[st, default: 0.0] += item.probability
                if bestEntryByStation[st] == nil {
                    bestEntryByStation[st] = (offTs, nil, isPlanned, item.probability)
                }
            case .transferred(_, let st, _, let offTs, let leg1, let isPlanned):
                transferStationProb[st, default: 0.0] += item.probability
                if bestEntryByStation[st] == nil {
                    bestEntryByStation[st] = (offTs, leg1, isPlanned, item.probability)
                }
            default:
                break
            }
        }

        let bestTransfer: (station: String, offTs: Double, leg1: BoardingCandidate?, isPlanned: Bool, prob: Double)? = {
            guard let topStation = transferStationProb.max(by: { a, b in
                if abs(a.value - b.value) > 1e-12 { return a.value < b.value }
                return a.key > b.key
            }), let entry = bestEntryByStation[topStation.key] else { return nil }
            return (topStation.key, entry.offTs, entry.leg1, entry.isPlanned, topStation.value)
        }()

        return TrajectoryPosterior(
            hypotheses: scored,
            bestHypothesis: best,
            confidence: conf,
            marginOverRunnerUp: max(0.0, conf - runnerUp),
            onTrainProbability: min(1.0, max(0.0, onTrain)),
            leg0TrainProbs: leg0Probs,
            leg1TrainProbs: leg1Probs,
            bestTransfer: bestTransfer
        )
    }

    private static func clamp(_ v: Double, lo: Double, hi: Double) -> Double {
        min(hi, max(lo, v))
    }
}
