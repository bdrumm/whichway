import Foundation

// Strictly on-device personalized riding intelligence: context-aware corridor & transfer history,
// per-station/pair transfer signatures (walk time + barometer level shift), per-route feed-lag
// residual shrinkage, and softly bounded personal sensor baselines.

/// One completed trip's corridor, transfer, and physical signature.
struct CorridorRecord: Codable, Equatable {
    var origin: String
    var dest: String
    var leg0Key: String
    var transferStation: String? = nil
    var leg1Key: String? = nil
    var hour: Double
    var weekday: Int          // 1 = Sunday … 7 = Saturday
    var ts: Double
    var confirmedByRider: Bool = false
    var transferWalkSec: Double? = nil
    var transferAbsAltitudeM: Double? = nil
}

/// Time-, daytype-, and recency-weighted corridor posteriors for an origin-destination pair.
struct CorridorPrior: Equatable {
    /// Dirichlet-smoothed shares of Leg 0 line keys on this OD pair.
    var leg0Shares: [String: Double]
    /// Dirichlet-smoothed shares of transfer stations actually used on this OD pair.
    var transferStationShares: [String: Double]
    /// Keyed by transfer station -> Dirichlet-smoothed shares of Leg 1 line keys taken there.
    var transferLineShares: [String: [String: Double]]
    /// Active transfer line-set per transfer station (e.g. `{"A_N", "C_N"}`), so whichever
    /// corridor line arrives first receives corridor credit while unrelated lines stay down-weighted.
    var transferCorridorLines: [String: Set<String>]
    /// Total kernel weight of matching historical rides backing these posteriors.
    var totalWeight: Double

    static let empty = CorridorPrior(
        leg0Shares: [:],
        transferStationShares: [:],
        transferLineShares: [:],
        transferCorridorLines: [:],
        totalWeight: 0.0
    )

    func leg0Share(_ key: String) -> Double { leg0Shares[key] ?? 0.0 }
    func transferStationShare(_ station: String) -> Double { transferStationShares[station] ?? 0.0 }
    func transferLineShare(at station: String, key: String) -> Double { transferLineShares[station]?[key] ?? 0.0 }
    func isInTransferCorridor(at station: String, key: String) -> Bool {
        transferCorridorLines[station]?.contains(key) ?? false
    }
}

/// On-device personal ride profile with backward-compatible Codable persistence.
struct PersonalRideProfile: Codable, Equatable {
    static let recordCap = 400
    static let halfLifeDays = 60.0
    static let confirmedBoost = 1.5
    static let dirichletAlpha = 0.25
    static let corridorLineMinShare = 0.12
    static let lagPriorStrength = 3.0
    static let maxLagOffsetSec = 35.0

    // Physical bounds for personal sensor baselines
    static let defaultQuietShakeFloor = 0.018
    static let defaultWalkStepEnergy = 0.045
    static let defaultPushAmplitude = 0.075

    var records: [CorridorRecord] = []
    /// Keyed by station or `"<station>|<stops>"` -> walk duration stat (seconds).
    var transferWalkStats: [String: PaceStat] = [:]
    /// Keyed by station or `"<station>|<stops>"` -> `abs(Δaltitude)` stat (meters).
    var transferAltitudeStats: [String: PaceStat] = [:]
    /// Keyed by route (e.g. `"F"`) -> residual `(observedLag - PlatformTiming.recordedLag(route))`.
    var routeLagOffsets: [String: PaceStat] = [:]

    // Softly adapted personal sensor baselines
    var quietShakeFloor: Double = PersonalRideProfile.defaultQuietShakeFloor
    var walkStepEnergy: Double = PersonalRideProfile.defaultWalkStepEnergy
    var pushAmplitude: Double = PersonalRideProfile.defaultPushAmplitude
    var sensorBaselineSamples: Int = 0

    init() {}

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        records = try c.decodeIfPresent([CorridorRecord].self, forKey: .records) ?? []
        transferWalkStats = try c.decodeIfPresent([String: PaceStat].self, forKey: .transferWalkStats) ?? [:]
        transferAltitudeStats = try c.decodeIfPresent([String: PaceStat].self, forKey: .transferAltitudeStats) ?? [:]
        routeLagOffsets = try c.decodeIfPresent([String: PaceStat].self, forKey: .routeLagOffsets) ?? [:]
        quietShakeFloor = Self.clamp(
            try c.decodeIfPresent(Double.self, forKey: .quietShakeFloor) ?? Self.defaultQuietShakeFloor,
            lo: 0.008, hi: 0.055
        )
        walkStepEnergy = Self.clamp(
            try c.decodeIfPresent(Double.self, forKey: .walkStepEnergy) ?? Self.defaultWalkStepEnergy,
            lo: 0.015, hi: 0.250
        )
        pushAmplitude = Self.clamp(
            try c.decodeIfPresent(Double.self, forKey: .pushAmplitude) ?? Self.defaultPushAmplitude,
            lo: 0.045, hi: 0.160
        )
        sensorBaselineSamples = try c.decodeIfPresent(Int.self, forKey: .sensorBaselineSamples) ?? 0
    }

    // MARK: - Context-Aware Corridor Prior

    /// Time-of-day (`±4h`), day-type (`1.0` same weekday / `0.8` same wkday-wknd / `0.4` opposite),
    /// recency (`halfLife = 60d`), and rider-confirmation (`1.5x`) kernel weight.
    func recordWeight(_ r: CorridorRecord, hour: Double, weekday: Int, now: Double) -> Double {
        var dh = abs(r.hour - hour)
        dh = min(dh, 24.0 - dh)
        let tw = max(0.25, 1.0 - dh / 4.0)

        let weekend = weekday == 1 || weekday == 7
        let rWeekend = r.weekday == 1 || r.weekday == 7
        let dw: Double
        if r.weekday == weekday {
            dw = 1.0
        } else if rWeekend == weekend {
            dw = 0.8
        } else {
            dw = 0.4
        }

        let days = max(0.0, now - r.ts) / 86400.0
        let rw = pow(0.5, days / Self.halfLifeDays)
        let cw = r.confirmedByRider ? Self.confirmedBoost : 1.0
        return tw * dw * rw * cw
    }

    /// Joint Dirichlet-smoothed corridor prior for `(origin, dest)` at the given local hour/weekday.
    func corridorPrior(
        origin: String,
        dest: String,
        hour: Double,
        weekday: Int,
        now: Double
    ) -> CorridorPrior {
        var leg0W: [String: Double] = [:]
        var xferStationW: [String: Double] = [:]
        var xferLineW: [String: [String: Double]] = [:]
        var totalW = 0.0

        for r in records where r.origin == origin && r.dest == dest {
            let w = recordWeight(r, hour: hour, weekday: weekday, now: now)
            guard w > 0 else { continue }
            totalW += w
            if !r.leg0Key.isEmpty {
                leg0W[r.leg0Key, default: 0.0] += w
            }
            if let st = r.transferStation, !st.isEmpty {
                xferStationW[st, default: 0.0] += w
                if let l1 = r.leg1Key, !l1.isEmpty {
                    xferLineW[st, default: [:]][l1, default: 0.0] += w
                }
            }
        }

        guard totalW > 0 else { return .empty }

        let leg0Shares = Self.dirichletSmooth(leg0W, alpha: Self.dirichletAlpha)
        let xferStationShares = Self.dirichletSmooth(xferStationW, alpha: Self.dirichletAlpha)

        var xferLineShares: [String: [String: Double]] = [:]
        var xferCorridorLines: [String: Set<String>] = [:]
        for (st, lineMap) in xferLineW {
            let shares = Self.dirichletSmooth(lineMap, alpha: Self.dirichletAlpha)
            xferLineShares[st] = shares
            let rawTotal = lineMap.values.reduce(0.0, +)
            var active: Set<String> = []
            for (k, w) in lineMap {
                let rawShare = rawTotal > 0 ? w / rawTotal : 0.0
                if rawShare >= Self.corridorLineMinShare || (shares[k] ?? 0.0) >= Self.corridorLineMinShare {
                    active.insert(k)
                }
            }
            if !active.isEmpty {
                xferCorridorLines[st] = active
            }
        }

        return CorridorPrior(
            leg0Shares: leg0Shares,
            transferStationShares: xferStationShares,
            transferLineShares: xferLineShares,
            transferCorridorLines: xferCorridorLines,
            totalWeight: totalW
        )
    }

    // MARK: - Personal Transfer Signatures

    /// Learned walk duration and vertical altitude signature at `station` (optionally specific `stops` pair).
    func transferSignature(station: String, stops: String? = nil) -> (walkSec: Double, absAltitudeM: Double?)? {
        if let stops = stops, !stops.isEmpty {
            let pk = PersonalModel.pairKey(station: station, stops: stops)
            if let walkStat = transferWalkStats[pk], walkStat.n > 0 {
                let alt = transferAltitudeStats[pk]?.n ?? 0 > 0
                    ? transferAltitudeStats[pk]?.mean
                    : (transferAltitudeStats[station]?.n ?? 0 > 0 ? transferAltitudeStats[station]?.mean : nil)
                return (walkStat.mean, alt)
            }
        }
        guard let walkStat = transferWalkStats[station], walkStat.n > 0 else { return nil }
        let alt = (transferAltitudeStats[station]?.n ?? 0) > 0 ? transferAltitudeStats[station]?.mean : nil
        return (walkStat.mean, alt)
    }

    mutating func recordTransferSignature(
        station: String,
        stops: String? = nil,
        walkSec: Double,
        absAltitudeM: Double? = nil
    ) {
        guard !station.isEmpty, walkSec >= 5.0, walkSec <= 900.0 else { return }
        transferWalkStats[station, default: PaceStat()].add(walkSec)
        if let alt = absAltitudeM, alt.isFinite, alt >= 0.0, alt <= 40.0 {
            transferAltitudeStats[station, default: PaceStat()].add(alt)
        }
        if let stops = stops, !stops.isEmpty {
            let pk = PersonalModel.pairKey(station: station, stops: stops)
            transferWalkStats[pk, default: PaceStat()].add(walkSec)
            if let alt = absAltitudeM, alt.isFinite, alt >= 0.0, alt <= 40.0 {
                transferAltitudeStats[pk, default: PaceStat()].add(alt)
            }
        }
    }

    // MARK: - Personal Per-Route Feed-Lag Residual

    /// Online shrinkage residual (seconds) relative to `PlatformTiming.recordedLag(route:)`, bounded `[-35, +35]`.
    func routeLagOffsetSec(route: String) -> Double {
        guard let stat = routeLagOffsets[route], stat.n > 0 else { return 0.0 }
        let shrink = Double(stat.n) / (Double(stat.n) + Self.lagPriorStrength)
        return Self.clamp(stat.mean * shrink, lo: -Self.maxLagOffsetSec, hi: Self.maxLagOffsetSec)
    }

    /// Effective personal lag for `route`: `PlatformTiming.recordedLag(route:) + routeLagOffsetSec(route:)`.
    func effectiveRouteLagSec(route: String) -> Double {
        PlatformTiming.recordedLag(route: route) + routeLagOffsetSec(route: route)
    }

    /// Record an observed feed-to-platform lag (seconds) for `route`; shrinks smoothly toward `PlatformTiming`.
    mutating func recordRouteLag(route: String, observedLagSec: Double) {
        guard !route.isEmpty, observedLagSec.isFinite else { return }
        let base = PlatformTiming.recordedLag(route: route)
        let residual = Self.clamp(observedLagSec - base, lo: -Self.maxLagOffsetSec, hi: Self.maxLagOffsetSec)
        routeLagOffsets[route, default: PaceStat()].add(residual)
    }

    // MARK: - Personal Sensor Baselines

    /// Softly blend settled-ride motion baselines while strictly clamping to physical bounds.
    mutating func updateSensorBaselines(
        quietShake: Double? = nil,
        walkStep: Double? = nil,
        pushAmp: Double? = nil
    ) {
        let alpha = min(0.20, 1.0 / Double(sensorBaselineSamples + 3))
        var any = false
        if let q = quietShake, q.isFinite {
            let target = Self.clamp(q, lo: 0.008, hi: 0.055)
            quietShakeFloor = Self.clamp((1.0 - alpha) * quietShakeFloor + alpha * target, lo: 0.008, hi: 0.055)
            any = true
        }
        if let w = walkStep, w.isFinite {
            let target = Self.clamp(w, lo: 0.015, hi: 0.250)
            walkStepEnergy = Self.clamp((1.0 - alpha) * walkStepEnergy + alpha * target, lo: 0.015, hi: 0.250)
            any = true
        }
        if let p = pushAmp, p.isFinite {
            let target = Self.clamp(p, lo: 0.045, hi: 0.160)
            pushAmplitude = Self.clamp((1.0 - alpha) * pushAmplitude + alpha * target, lo: 0.045, hi: 0.160)
            any = true
        }
        if any {
            sensorBaselineSamples += 1
        }
    }

    // MARK: - Learning & Migration

    /// Learn corridor history, transfer signatures, and route lag residuals from a finished trip timeline.
    @discardableResult
    mutating func learn(
        from timeline: TripTimeline,
        timeZone: TimeZone,
        transferAbsAltitudeM: Double? = nil,
        routeLagObs: [(route: String, lagSec: Double)] = []
    ) -> Bool {
        var learned = false

        let settled = timeline.boarded.filter { $0.verdict != .unsure }.sorted { $0.leg < $1.leg }
        if let leg0 = settled.first(where: { $0.leg == 0 }),
           !timeline.originStation.isEmpty,
           !timeline.destStation.isEmpty,
           timeline.originStation != timeline.destStation {
            let leg1 = settled.first(where: { $0.leg == 1 })
            let xferStation = (timeline.legs > 1 || leg1 != nil) ? timeline.transferStation : nil
            let confirmed = settled.contains { $0.evidence.contains("hand") }
                || !(timeline.changedEarlyTaps ?? []).isEmpty

            var cal = Calendar(identifier: .gregorian)
            cal.timeZone = timeZone
            let comps = cal.dateComponents([.hour, .minute, .weekday], from: Date(timeIntervalSince1970: timeline.startTs))
            let hour = Double(comps.hour ?? 0) + Double(comps.minute ?? 0) / 60.0
            let weekday = comps.weekday ?? 1

            let walkSec: Double? = {
                if let w = timeline.transferWalkSec, w >= 5.0, w <= 900.0 { return w }
                return nil
            }()
            let absAlt = transferAbsAltitudeM.map { abs($0) }

            let rec = CorridorRecord(
                origin: timeline.originStation,
                dest: timeline.destStation,
                leg0Key: leg0.key,
                transferStation: xferStation,
                leg1Key: leg1?.key,
                hour: hour,
                weekday: weekday,
                ts: timeline.startTs,
                confirmedByRider: confirmed,
                transferWalkSec: walkSec,
                transferAbsAltitudeM: absAlt
            )
            records.append(rec)
            if records.count > Self.recordCap {
                records.removeFirst(records.count - Self.recordCap)
            }
            learned = true

            if let st = xferStation, let w = walkSec {
                recordTransferSignature(station: st, stops: timeline.transferStops, walkSec: w, absAltitudeM: absAlt)
            }
        }

        for obs in routeLagObs {
            recordRouteLag(route: obs.route, observedLagSec: obs.lagSec)
            learned = true
        }

        return learned
    }

    /// Migrate legacy `RouteHabits` records seamlessly into a `PersonalRideProfile`.
    static func fromRouteHabits(_ habits: RouteHabits) -> PersonalRideProfile {
        var profile = PersonalRideProfile()
        for ride in habits.rides {
            guard !ride.origin.isEmpty, !ride.dest.isEmpty, ride.origin != ride.dest else { continue }
            guard let l0 = ride.legs.first(where: { $0.leg == 0 }) else { continue }
            let l1 = ride.legs.first(where: { $0.leg == 1 })
            let rec = CorridorRecord(
                origin: ride.origin,
                dest: ride.dest,
                leg0Key: l0.key,
                transferStation: ride.transfer,
                leg1Key: l1?.key,
                hour: ride.hour,
                weekday: ride.weekday,
                ts: ride.ts,
                confirmedByRider: false,
                transferWalkSec: nil,
                transferAbsAltitudeM: nil
            )
            profile.records.append(rec)
        }
        if profile.records.count > Self.recordCap {
            profile.records.removeFirst(profile.records.count - Self.recordCap)
        }
        return profile
    }

    // MARK: - Helpers

    private static func dirichletSmooth(_ weights: [String: Double], alpha: Double) -> [String: Double] {
        guard !weights.isEmpty else { return [:] }
        let total = weights.values.reduce(0.0, +)
        let denom = total + alpha * Double(weights.count)
        guard denom > 0 else { return [:] }
        return weights.mapValues { ($0 + alpha) / denom }
    }

    private static func clamp(_ v: Double, lo: Double, hi: Double) -> Double {
        min(hi, max(lo, v))
    }
}
