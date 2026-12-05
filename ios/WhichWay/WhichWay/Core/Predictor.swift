import Foundation

// The client prediction engine: a port of mta_delay_insights/realtime/client_model.py (predict_train /
// predict_line), tested against the Python reference with a fixture (ios/WhichWayCore). The tables come from
// data/client_model.json: the feed's ETA error by route and horizon, the remaining hold given the time already
// held, and how lateness carries k stops ahead.

struct CalBucket: Decodable, Equatable {
    var n: Int
    var bias: Double
    var p10: Double
    var p90: Double
}

/// The feed's ETA error by route and horizon; `timetable`: the same for
/// trips the feed only plays the timetable for (`Predictor.isTimetableTrip`), absent from models fitted before Nov 2026.
struct EtaCalibration: Decodable {
    var horizons: [Double] = Predictor.horizonEdges
    var n: Int = 0
    var all: [CalBucket] = []
    var byRoute: [String: [CalBucket]] = [:]
    var timetable: TimetableCalibration? = nil
    enum CodingKeys: String, CodingKey { case horizons, n, all, byRoute = "by_route", timetable }
    init() {}
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        horizons = try c.decodeIfPresent([Double].self, forKey: .horizons) ?? Predictor.horizonEdges
        n = try c.decodeIfPresent(Int.self, forKey: .n) ?? 0
        all = try c.decodeIfPresent([CalBucket].self, forKey: .all) ?? []
        byRoute = try c.decodeIfPresent([String: [CalBucket]].self, forKey: .byRoute) ?? [:]
        timetable = try c.decodeIfPresent(TimetableCalibration.self, forKey: .timetable)
    }
}

struct TimetableCalibration: Decodable {
    var n: Int = 0
    var all: [CalBucket] = []
    var byRoute: [String: [CalBucket]] = [:]
    enum CodingKeys: String, CodingKey { case n, all, byRoute = "by_route" }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        n = try c.decodeIfPresent(Int.self, forKey: .n) ?? 0
        all = try c.decodeIfPresent([CalBucket].self, forKey: .all) ?? []
        byRoute = try c.decodeIfPresent([String: [CalBucket]].self, forKey: .byRoute) ?? [:]
    }
}

struct HoldSurvival: Decodable {
    var elapsed: [Double] = []
    var n: [Int] = []
    var expected: [Double] = []
    var p50: [Double] = []
    var p90: [Double] = []
    var clears2min: [Double] = []
    var nHolds: Int = 0
    enum CodingKeys: String, CodingKey { case elapsed, n, expected, p50, p90, clears2min = "clears_2min", nHolds = "n_holds" }
    init() {}
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        elapsed = try c.decodeIfPresent([Double].self, forKey: .elapsed) ?? []
        n = try c.decodeIfPresent([Int].self, forKey: .n) ?? []
        expected = try c.decodeIfPresent([Double].self, forKey: .expected) ?? []
        p50 = try c.decodeIfPresent([Double].self, forKey: .p50) ?? []
        p90 = try c.decodeIfPresent([Double].self, forKey: .p90) ?? []
        clears2min = try c.decodeIfPresent([Double].self, forKey: .clears2min) ?? []
        nHolds = try c.decodeIfPresent(Int.self, forKey: .nHolds) ?? 0
    }
}

struct CarryTable: Decodable {
    var slope: [Double]
    var intercept: [Double]
    var residStd: [Double]
    var p10Off: [Double]?
    var p90Off: [Double]?
    var n: [Int]
    enum CodingKeys: String, CodingKey { case slope, intercept, residStd = "resid_std", p10Off = "p10_off", p90Off = "p90_off", n }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        slope = try c.decodeIfPresent([Double].self, forKey: .slope) ?? []
        intercept = try c.decodeIfPresent([Double].self, forKey: .intercept) ?? []
        residStd = try c.decodeIfPresent([Double].self, forKey: .residStd) ?? []
        p10Off = try c.decodeIfPresent([Double].self, forKey: .p10Off)
        p90Off = try c.decodeIfPresent([Double].self, forKey: .p90Off)
        n = try c.decodeIfPresent([Int].self, forKey: .n) ?? []
    }
}

struct LatenessCarry: Decodable {
    var maxK: Int = 20
    var all: CarryTable? = nil
    var byRoute: [String: CarryTable] = [:]
    var byBand: [String: CarryTable] = [:]
    var byRouteBand: [String: [String: CarryTable]] = [:]
    var n: Int = 0
    enum CodingKeys: String, CodingKey { case maxK = "max_k", all, byRoute = "by_route", byBand = "by_band", byRouteBand = "by_route_band", n }
    init() {}
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        maxK = try c.decodeIfPresent(Int.self, forKey: .maxK) ?? 20
        all = try c.decodeIfPresent(CarryTable.self, forKey: .all)
        byRoute = try c.decodeIfPresent([String: CarryTable].self, forKey: .byRoute) ?? [:]
        byBand = try c.decodeIfPresent([String: CarryTable].self, forKey: .byBand) ?? [:]
        byRouteBand = try c.decodeIfPresent([String: [String: CarryTable]].self, forKey: .byRouteBand) ?? [:]
        n = try c.decodeIfPresent(Int.self, forKey: .n) ?? 0
    }
}

/// Tier 1 elementary k=1 segment excess profiles: centered median excess per (route, band, "from>to").
struct SegmentExcess: Decodable {
    var byRoute: [String: [String: Double]] = [:]
    var byRouteBand: [String: [String: [String: Double]]] = [:]
    var n: Int = 0
    enum CodingKeys: String, CodingKey { case byRoute = "by_route", byRouteBand = "by_route_band", n }
    init() {}
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        byRoute = try c.decodeIfPresent([String: [String: Double]].self, forKey: .byRoute) ?? [:]
        byRouteBand = try c.decodeIfPresent([String: [String: [String: Double]]].self, forKey: .byRouteBand) ?? [:]
        n = try c.decodeIfPresent(Int.self, forKey: .n) ?? 0
    }
}

/// Empirical error correlation rho between feed and state estimates (either a single scalar or per-k array).
enum BlendRho: Decodable {
    case scalar(Double)
    case byK([Double])
    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if let arr = try? c.decode([Double].self) { self = .byK(arr) }
        else if let v = try? c.decode(Double.self) { self = .scalar(v) }
        else { self = .scalar(Predictor.defaultBlendRho) }
    }
    func at(_ k: Int) -> Double {
        switch self {
        case .scalar(let v): return v
        case .byK(let arr): return (k >= 1 && k <= arr.count) ? arr[k - 1] : Predictor.defaultBlendRho
        }
    }
}

struct ClientModel: Decodable {
    var version: Int = 0
    var generatedAt: String? = nil
    var etaCalibration: EtaCalibration? = nil
    var holdSurvival: HoldSurvival? = nil
    var latenessCarry: LatenessCarry? = nil
    var segmentExcess: SegmentExcess? = nil
    var blendRho: BlendRho? = nil
    enum CodingKeys: String, CodingKey {
        case version, generatedAt = "generated_at", etaCalibration = "eta_calibration", holdSurvival = "hold_survival"
        case latenessCarry = "lateness_carry", segmentExcess = "segment_excess", blendRho = "blend_rho"
    }
    init() {}
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decodeIfPresent(Int.self, forKey: .version) ?? 0
        generatedAt = try c.decodeIfPresent(String.self, forKey: .generatedAt)
        etaCalibration = try c.decodeIfPresent(EtaCalibration.self, forKey: .etaCalibration)
        holdSurvival = try c.decodeIfPresent(HoldSurvival.self, forKey: .holdSurvival)
        latenessCarry = try c.decodeIfPresent(LatenessCarry.self, forKey: .latenessCarry)
        segmentExcess = try c.decodeIfPresent(SegmentExcess.self, forKey: .segmentExcess)
        blendRho = try c.decodeIfPresent(BlendRho.self, forKey: .blendRho)
    }

    var summary: String {
        let cal = etaCalibration?.n ?? 0
        let routes = etaCalibration?.byRoute.count ?? 0
        let holds = holdSurvival?.nHolds ?? 0
        return "\(cal) ETA samples · \(routes) lines calibrated · \(holds) holds"
    }
}

struct RemainingHold {
    var expected: Double
    var p50: Double
    var p90: Double
    var clears2min: Double
}

// MARK: - predictor input (language-neutral, matches the fixture JSON)

struct PredictorPosition: Decodable {
    var status: String? = nil
    var sinceSec: Double = 0
    var holding: Bool = false
    var stalled: Bool = false
    var expectedRunSec: Double? = nil
    enum CodingKeys: String, CodingKey { case status, sinceSec = "since_sec", holding, stalled, expectedRunSec = "expected_run_sec" }
    init(status: String?, sinceSec: Double, holding: Bool, stalled: Bool, expectedRunSec: Double? = nil) {
        self.status = status; self.sinceSec = sinceSec; self.holding = holding; self.stalled = stalled; self.expectedRunSec = expectedRunSec
    }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        status = try c.decodeIfPresent(String.self, forKey: .status)
        sinceSec = try c.decodeIfPresent(Double.self, forKey: .sinceSec) ?? 0
        holding = try c.decodeIfPresent(Bool.self, forKey: .holding) ?? false
        stalled = try c.decodeIfPresent(Bool.self, forKey: .stalled) ?? false
        expectedRunSec = try c.decodeIfPresent(Double.self, forKey: .expectedRunSec)
    }
}

struct PredictorTrain: Decodable {
    var tripId: String
    var route: String
    var nextIdx: Int?
    var points: [[Double]]
    var latenessSec: Double?
    var effectiveLatenessSec: Double?
    var schedTs: Double?
    var position: PredictorPosition?
    /// The feed is only playing the timetable for this trip (`Predictor.isTimetableTrip`).
    var timetable: Bool = false
    enum CodingKeys: String, CodingKey { case tripId = "trip_id", route, nextIdx = "next_idx", points, latenessSec = "lateness_sec", effectiveLatenessSec = "effective_lateness_sec", schedTs = "sched_ts", position, timetable }
    init(tripId: String, route: String, nextIdx: Int?, points: [[Double]], latenessSec: Double?, effectiveLatenessSec: Double?, schedTs: Double?, position: PredictorPosition?,
         timetable: Bool = false) {
        self.tripId = tripId; self.route = route; self.nextIdx = nextIdx; self.points = points; self.latenessSec = latenessSec
        self.effectiveLatenessSec = effectiveLatenessSec; self.schedTs = schedTs; self.position = position; self.timetable = timetable
    }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        tripId = try c.decodeIfPresent(String.self, forKey: .tripId) ?? ""
        route = try c.decodeIfPresent(String.self, forKey: .route) ?? ""
        nextIdx = try c.decodeIfPresent(Int.self, forKey: .nextIdx)
        points = (try c.decodeIfPresent([[Double?]].self, forKey: .points) ?? []).compactMap { p in p.count >= 2 && p[0] != nil && p[1] != nil ? [p[0]!, p[1]!] : nil }
        latenessSec = try c.decodeIfPresent(Double.self, forKey: .latenessSec)
        effectiveLatenessSec = try c.decodeIfPresent(Double.self, forKey: .effectiveLatenessSec)
        schedTs = try c.decodeIfPresent(Double.self, forKey: .schedTs)
        position = try c.decodeIfPresent(PredictorPosition.self, forKey: .position)
        timetable = try c.decodeIfPresent(Bool.self, forKey: .timetable) ?? false
    }
}

struct PredictorLine: Decodable {
    var stops: [String]
    var runSec: [Double?]
    var runSecByBand: [String: [Double?]]? = nil
    enum CodingKeys: String, CodingKey { case stops, runSec = "run_sec", runSecByBand = "run_sec_by_band" }
    init(stops: [String], runSec: [Double?], runSecByBand: [String: [Double?]]? = nil) {
        self.stops = stops; self.runSec = runSec; self.runSecByBand = runSecByBand
    }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        stops = try c.decodeIfPresent([String].self, forKey: .stops) ?? []
        runSec = try c.decodeIfPresent([Double?].self, forKey: .runSec) ?? []
        runSecByBand = try c.decodeIfPresent([String: [Double?]].self, forKey: .runSecByBand)
    }
    init(_ line: LineTopology) { stops = line.stops; runSec = line.runSec.map { $0.map(Double.init) }; runSecByBand = nil }
}

// MARK: - output

struct PredictedPoint: Codable {
    var idx: Int
    var feedTs: Double
    var etaTs: Double
    var loTs: Double
    var hiTs: Double
    var source: String
}

struct PredictedTrain: Codable {
    var tripId: String
    var points: [PredictedPoint]
    var holdExtraSec: Double
    var knockOnSec: Double
    var scenario: String

    func point(at idx: Int) -> PredictedPoint? { points.first { $0.idx == idx } }
}

struct StopPrediction {
    var idx: Int
    var nArrivals: Int
    var nextTs: Double?
    var maxHeadwaySec: Double?
}

struct WorstGap {
    var gapSec: Double
    var idx: Int
    var atTs: Double
}

struct LinePrediction {
    var scenario: String
    var now: Double
    var trains: [PredictedTrain]
    var perStop: [StopPrediction]
    var worstGap: WorstGap?
    var nKnockOn: Int
    var knockOnTotalSec: Double

    func train(_ tripId: String) -> PredictedTrain? { trains.first { $0.tripId == tripId } }
}

enum Predictor {
    static let horizonEdges: [Double] = [0, 120, 300, 600, 1200, 2400, 3600]
    static let scenarios = ["baseline", "hold_persists", "clears_now"]
    static let minStopGapSec = 30.0
    static let minHeadwaySec = 90.0
    static let defaultBlendRho = 0.85
    static let priorHold = RemainingHold(expected: 300, p50: 180, p90: 720, clears2min: 0.35)

    static func priorSpread(_ h: Double) -> (Double, Double) { (-45.0 - 0.05 * h, 60.0 + 0.15 * h) }

    static func horizonIndex(_ h: Double) -> Int {
        var i = 0
        while i < horizonEdges.count - 1 {
            if horizonEdges[i] <= h && h < horizonEdges[i + 1] { return i }
            i += 1
        }
        return h < 0 ? 0 : horizonEdges.count - 2
    }

    /// The timetable's half-minute grid, and how many of a trip's next stop times on it mark the feed as only playing
    /// the timetable (client_model.is_timetable_trip).
    static let timetableGridSec = 30.0
    static let timetableMinStops = 3

    /// The feed is only playing the timetable for a trip: its next stop times all sit on the half-minute grid, three
    /// of them (every one, two at least, when fewer remain). A tracked train's times are to the second. Nov 4 2026: the
    /// G from Church Av "stopped" on the half minute at every station on its timetable and came into 4 Av-9 St minutes
    /// before the time the feed, the platform clock and the app all showed.
    static func isTimetableTrip(_ times: [Double]) -> Bool {
        let ts = Array(times.prefix(timetableMinStops))
        return ts.count >= 2 && ts.allSatisfy { $0.truncatingRemainder(dividingBy: timetableGridSec) == 0 }
    }

    static func calibrationAt(_ model: ClientModel?, route: String, horizon: Double, timetable: Bool = false) -> CalBucket {
        let i = horizonIndex(horizon)
        let cal = model?.etaCalibration
        var table = cal?.byRoute[route] ?? cal?.all
        if timetable, let tt = cal?.timetable, !tt.all.isEmpty { table = tt.byRoute[route] ?? tt.all }
        if let t = table, i < t.count { return t[i] }
        let (p10, p90) = priorSpread(max(0, horizon))
        return CalBucket(n: 0, bias: 0, p10: p10, p90: p90)
    }

    static let bandNames = ["night", "am_peak", "midday", "pm_peak", "evening", "weekend_day", "weekend_night"]

    /// Time band index for a New York local hour and weekday (Monday = 0); mirrors client_model.band_of_hour.
    static func bandOfHour(_ hour: Int, weekday: Int) -> Int {
        if weekday >= 5 { return (hour >= 7 && hour <= 21) ? 5 : 6 }
        if hour < 6 { return 0 }
        if hour <= 9 { return 1 }
        if hour <= 15 { return 2 }
        if hour <= 19 { return 3 }
        return 4
    }

    static func bandAt(_ ts: Double) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "America/New_York") ?? .current
        let date = Date(timeIntervalSince1970: ts)
        let hour = cal.component(.hour, from: date)
        let weekday = (cal.component(.weekday, from: date) + 5) % 7      // Calendar: 1 = Sunday … 7 = Saturday → Monday = 0
        return bandNames[bandOfHour(hour, weekday: weekday)]
    }

    /// Lateness-carry coefficients for k stops ahead: route × band, else route, else band, else all routes.
    static func carryAt(_ model: ClientModel?, route: String, k: Int, band: String? = nil) -> (slope: Double, intercept: Double, residStd: Double, p10Off: Double, p90Off: Double)? {
        let lc = model?.latenessCarry
        var table: CarryTable? = nil
        if let b = band { table = lc?.byRouteBand[route]?[b] }
        if table == nil { table = lc?.byRoute[route] }
        if table == nil, let b = band { table = lc?.byBand[b] }
        if table == nil { table = lc?.all }
        guard let t = table, k >= 1, k <= t.slope.count, k <= t.intercept.count, k <= t.residStd.count else { return nil }
        let rstd = t.residStd[k - 1]
        let p10 = (t.p10Off != nil && k <= t.p10Off!.count) ? t.p10Off![k - 1] : -1.28 * rstd
        let p90 = (t.p90Off != nil && k <= t.p90Off!.count) ? t.p90Off![k - 1] : 1.28 * rstd
        return (t.slope[k - 1], t.intercept[k - 1], rstd, p10, p90)
    }

    /// Centered k=1 segment excess offset (seconds) for ``fromStop -> toStop`` on ``route`` in ``band``, or 0.
    static func segmentExcessAt(_ model: ClientModel?, route: String, from: String, to: String, band: String? = nil) -> Double {
        guard let seg = model?.segmentExcess else { return 0 }
        let sk = "\(from)>\(to)"
        if let b = band, let v = seg.byRouteBand[route]?[b]?[sk] { return v }
        if let v = seg.byRoute[route]?[sk] { return v }
        return 0
    }

    /// Empirical error correlation rho between feed and state estimates at horizon k (default 0.85).
    static func blendRhoAt(_ model: ClientModel?, k: Int) -> Double {
        let raw = model?.blendRho?.at(k) ?? defaultBlendRho
        return min(max(raw, 0.0), 0.99)
    }

    static func remainingHold(_ sv: HoldSurvival?, elapsed: Double) -> RemainingHold {
        guard let sv = sv, !sv.elapsed.isEmpty, sv.expected.count == sv.elapsed.count, sv.p50.count == sv.elapsed.count, sv.p90.count == sv.elapsed.count, sv.clears2min.count == sv.elapsed.count else { return priorHold }
        let g = sv.elapsed
        func pick(_ i: Int) -> RemainingHold { RemainingHold(expected: sv.expected[i], p50: sv.p50[i], p90: sv.p90[i], clears2min: sv.clears2min[i]) }
        if elapsed <= g[0] { return pick(0) }
        if elapsed >= g[g.count - 1] { return pick(g.count - 1) }
        var i = 0
        while i < g.count - 1 {
            if g[i] <= elapsed && elapsed < g[i + 1] {
                let f = (elapsed - g[i]) / (g[i + 1] - g[i])
                return RemainingHold(expected: sv.expected[i] + f * (sv.expected[i + 1] - sv.expected[i]), p50: sv.p50[i] + f * (sv.p50[i + 1] - sv.p50[i]),
                                     p90: sv.p90[i] + f * (sv.p90[i + 1] - sv.p90[i]), clears2min: sv.clears2min[i] + f * (sv.clears2min[i + 1] - sv.clears2min[i]))
            }
            i += 1
        }
        return pick(g.count - 1)
    }

    /// Unconstrained projection of one train over its remaining stops.
    static func predictTrain(_ train: PredictorTrain, line: PredictorLine, model: ClientModel?, now: Double, scenario: String = "baseline") -> PredictedTrain {
        var out = PredictedTrain(tripId: train.tripId, points: [], holdExtraSec: 0, knockOnSec: 0, scenario: scenario)
        let pts = train.points.filter { $0.count >= 2 }.map { (Int($0[0]), $0[1]) }.sorted { a, b in a.0 != b.0 ? a.0 < b.0 : a.1 < b.1 }
        guard let first = pts.first else { return out }
        let nextIdx = train.nextIdx ?? first.0
        // a timetable trip: its own calibration, no lateness carry, and its position (the timetable's too) holds nothing
        let timetable = train.timetable
        let lat = train.latenessSec
        let eff = train.effectiveLatenessSec ?? lat
        var optimistic = 0.0
        if let e = eff, let l = lat, !timetable { optimistic = max(0, e - l) }
        let band = bandAt(now)
        let run = (line.runSecByBand?[band].flatMap { $0.isEmpty ? nil : $0 }) ?? line.runSec
        let stops = line.stops
        let held = (train.position?.holding == true || train.position?.stalled == true) && !timetable
        var extra = 0.0
        if held {
            var elapsed = max(0.0, train.position?.sinceSec ?? 0)
            if train.position?.stalled == true && train.position?.holding != true {
                let expRun: Double
                if let er = train.position?.expectedRunSec {
                    expRun = er
                } else if nextIdx > 0, nextIdx - 1 < run.count, let r = run[nextIdx - 1] {
                    expRun = r
                } else {
                    expRun = 0
                }
                elapsed = max(0.0, elapsed - expRun)
            }
            let rem = remainingHold(model?.holdSurvival, elapsed: elapsed)
            switch scenario {
            case "hold_persists": extra = rem.p90
            case "clears_now": extra = 0
            default: extra = rem.expected
            }
        }
        out.holdExtraSec = extra
        var prevT: Double? = nil
        var prevLo: Double? = nil
        var prevHi: Double? = nil
        for (idx, feed) in pts {
            let h = feed - now
            let cal = calibrationAt(model, route: train.route, horizon: h, timetable: timetable)
            let etaF = feed + cal.bias + optimistic
            let loOffF = cal.p10 - cal.bias
            let hiOffF = cal.p90 - cal.bias
            let widthF = max(hiOffF - loOffF, 1.0)
            let sdF = max(widthF / 2.56, 1.0)
            let varF = sdF * sdF
            var eta = etaF, lo = feed + cal.p10 + optimistic, hi = feed + cal.p90 + optimistic, source = "feed"
            let k = idx - nextIdx
            if let schedNext = train.schedTs, let e = eff, k >= 1, !timetable {
                var runSum = 0.0, ok = true
                var s = nextIdx
                while s < idx {
                    if s < run.count, let r = run[s] { runSum += r } else { ok = false; break }
                    s += 1
                }
                if ok, let carry = carryAt(model, route: train.route, k: k, band: band) {
                    var segSum = 0.0
                    var ss = nextIdx
                    while ss < idx {
                        if ss + 1 < stops.count { segSum += segmentExcessAt(model, route: train.route, from: stops[ss], to: stops[ss + 1], band: band) }
                        ss += 1
                    }
                    let schedD = schedNext + runSum
                    let etaS = schedD + carry.intercept + carry.slope * e + segSum
                    let sdS = max(carry.residStd, 1.0)
                    let varS = sdS * sdS
                    let w = varF / (varF + varS)
                    eta = w * etaS + (1 - w) * etaF
                    let rho = blendRhoAt(model, k: k)
                    let varB = w * w * varS + (1 - w) * (1 - w) * varF + 2.0 * w * (1 - w) * rho * sdS * sdF
                    let sdB = max(varB, 1.0).squareRoot()
                    let widthB = 2.56 * sdB
                    let loShareF = max(0.0, -loOffF) / max(hiOffF - loOffF, 1e-6)
                    let loShareS = max(0.0, -carry.p10Off) / max(carry.p90Off - carry.p10Off, 1e-6)
                    let loShare = min(max(w * loShareS + (1 - w) * loShareF, 0.05), 0.95)
                    lo = eta - loShare * widthB
                    hi = eta + (1 - loShare) * widthB
                    source = "blend"
                }
            }
            eta += extra; lo += extra; hi += extra
            var t = max(eta, now)
            if let p = prevT, t < p + minStopGapSec { t = p + minStopGapSec }
            let shift = t - eta
            var loT = max(now, min(t, lo + shift))
            var hiT = max(t, hi + shift)
            if let pl = prevLo { loT = max(loT, min(t, pl)) }
            if let ph = prevHi { hiT = max(hiT, ph) }
            out.points.append(PredictedPoint(idx: idx, feedTs: feed, etaTs: t, loTs: loT, hiTs: hiT, source: source))
            prevT = t; prevLo = loT; prevHi = hiT
        }
        return out
    }

    /// All trains of one line direction, furthest along first, with the headway cascade applied.
    static func predictLine(_ trains: [PredictorTrain], line: PredictorLine, model: ClientModel?, now: Double, scenario: String = "baseline",
                            minHeadwaySec: Double = Predictor.minHeadwaySec, horizonSec: Double = 3600) -> LinePrediction {
        func firstTs(_ t: PredictorTrain) -> Double {
            let ts = t.points.filter { $0.count >= 2 }.map { $0[1] }
            return ts.min() ?? now
        }
        let order = trains.enumerated().sorted { a, b in
            let na = -(a.element.nextIdx ?? 0), nb = -(b.element.nextIdx ?? 0)
            if na != nb { return na < nb }
            let fa = firstTs(a.element), fb = firstTs(b.element)
            if fa != fb { return fa < fb }
            return a.offset < b.offset
        }.map { $0.element }
        var projs: [PredictedTrain] = []
        var lastAt: [Int: Double] = [:]
        for t in order {
            var p = predictTrain(t, line: line, model: model, now: now, scenario: scenario)
            var shift = 0.0, knock = 0.0
            for i in p.points.indices {
                var want = p.points[i].etaTs + shift
                if let ahead = lastAt[p.points[i].idx], want < ahead + minHeadwaySec {
                    let delta = ahead + minHeadwaySec - want
                    shift += delta; knock += delta
                    want = ahead + minHeadwaySec
                }
                p.points[i].etaTs = want
                p.points[i].loTs += shift
                p.points[i].hiTs += shift
                lastAt[p.points[i].idx] = want
            }
            p.knockOnSec = knock
            p.points = p.points.filter { $0.etaTs <= now + horizonSec + 900 }
            projs.append(p)
        }
        var perStop: [StopPrediction] = []
        var worst: WorstGap? = nil
        for i in 0..<line.stops.count {
            let arr = projs.flatMap { p in p.points.filter { $0.idx == i && $0.etaTs <= now + horizonSec }.map { $0.etaTs } }.sorted()
            var hws: [Double] = []
            if arr.count >= 2 { for j in 1..<arr.count { hws.append(arr[j] - arr[j - 1]) } }
            let gap = hws.max()
            if let g = gap, g > 0, worst == nil || g > worst!.gapSec, let j = hws.firstIndex(of: g) {
                worst = WorstGap(gapSec: g, idx: i, atTs: arr[j + 1])
            }
            perStop.append(StopPrediction(idx: i, nArrivals: arr.count, nextTs: arr.first, maxHeadwaySec: gap))
        }
        return LinePrediction(scenario: scenario, now: now, trains: projs, perStop: perStop, worstGap: worst,
                              nKnockOn: projs.filter { $0.knockOnSec >= 60 }.count, knockOnTotalSec: projs.reduce(0) { $0 + $1.knockOnSec })
    }

    /// A board's trains in the predictor's input form.
    static func input(_ board: LineBoard) -> [PredictorTrain] {
        board.trains.map { t in
            PredictorTrain(tripId: t.tripId, route: t.route, nextIdx: t.nextIdx, points: t.points.map { [Double($0.idx), $0.ts] },
                           latenessSec: t.latenessSec, effectiveLatenessSec: t.effectiveLatenessSec, schedTs: t.schedTs,
                           position: t.position.map { PredictorPosition(status: $0.status, sinceSec: $0.sinceSec, holding: $0.holding, stalled: $0.stalled, expectedRunSec: $0.expectedRunSec) },
                           timetable: t.isTimetable)
        }
    }

    /// Predictions for a board: baseline always, the hold scenarios when a train is held.
    static func predictBoard(_ board: LineBoard, line: LineTopology, model: ClientModel?, now: Double) -> [String: LinePrediction] {
        let inp = input(board)
        let pl = PredictorLine(line)
        var out = ["baseline": predictLine(inp, line: pl, model: model, now: now, scenario: "baseline")]
        if inp.contains(where: { $0.position?.holding == true || $0.position?.stalled == true }) {
            out["hold_persists"] = predictLine(inp, line: pl, model: model, now: now, scenario: "hold_persists")
            out["clears_now"] = predictLine(inp, line: pl, model: model, now: now, scenario: "clears_now")
        }
        return out
    }
}

// MARK: - Tier 2 Compact GBDT Evaluator

/// One flat-array decision tree in `vector_leaf_gbdt_q16` format.
struct CompactGBDTTree: Decodable, Equatable {
    var f: [Int]
    var t: [Double]
    var l: [Int]
    var r: [Int]
    var d: [Int]
    var w: [Int]
}

/// Portable Tier 2 quantized flat-array multi-quantile GBDT (`client_gbdt.json`).
/// Mirrors `mta_delay_insights/models/arrival.py` (`eval_compact_gbdt`) and `site/rt-client.js` (`evalCompactGBDT`)
/// bit-for-bit, including IEEE-754 float32 threshold matching and horizon-stratified additive CQR.
struct CompactGBDT: Decodable, Equatable {
    var version: Int = 1
    var format: String = "vector_leaf_gbdt_q16"
    var features: [String]
    var quantiles: [Double] = [0.1, 0.5, 0.9]
    var baseScore: [Double]
    var leafScale: Double
    var cqrByK: [String: [Double]] = [:]
    var cqrGlobal: [Double] = [0.0, 0.0]
    var trees: [CompactGBDTTree]

    enum CodingKeys: String, CodingKey {
        case version, format, features, quantiles
        case baseScore = "base_score"
        case leafScale = "leaf_scale"
        case cqrByK = "cqr_by_k"
        case cqrGlobal = "cqr_global"
        case trees
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decodeIfPresent(Int.self, forKey: .version) ?? 1
        format = try c.decodeIfPresent(String.self, forKey: .format) ?? "vector_leaf_gbdt_q16"
        features = try c.decode([String].self, forKey: .features)
        quantiles = try c.decodeIfPresent([Double].self, forKey: .quantiles) ?? [0.1, 0.5, 0.9]
        baseScore = try c.decode([Double].self, forKey: .baseScore)
        leafScale = try c.decode(Double.self, forKey: .leafScale)
        cqrByK = try c.decodeIfPresent([String: [Double]].self, forKey: .cqrByK) ?? [:]
        cqrGlobal = try c.decodeIfPresent([Double].self, forKey: .cqrGlobal) ?? [0.0, 0.0]
        trees = try c.decode([CompactGBDTTree].self, forKey: .trees)
    }

    /// Evaluate a feature dictionary where `nil` or absent keys represent missing (NaN) values.
    func evaluate(features featureMap: [String: Double?]) -> (p10: Double, p50: Double, p90: Double) {
        let vals: [Double] = features.map { name in
            if let opt = featureMap[name], let v = opt, !v.isNaN { return Double(Float(v)) }
            return Double.nan
        }
        return evaluate(values: vals)
    }

    /// Evaluate a feature dictionary where `Double.nan` or absent keys represent missing values.
    func evaluate(features featureMap: [String: Double]) -> (p10: Double, p50: Double, p90: Double) {
        let vals: [Double] = features.map { name in
            if let v = featureMap[name], !v.isNaN { return Double(Float(v)) }
            return Double.nan
        }
        return evaluate(values: vals)
    }

    /// Evaluate a pre-ordered feature vector aligned with `self.features`.
    func evaluate(values vals: [Double]) -> (p10: Double, p50: Double, p90: Double) {
        guard baseScore.count >= 3 else { return (0, 0, 0) }
        var s0 = baseScore[0], s1 = baseScore[1], s2 = baseScore[2]
        for tr in trees {
            var node = 0
            while node >= 0 && node < tr.f.count && tr.f[node] >= 0 {
                let fi = tr.f[node]
                let v = fi < vals.count ? Double(Float(vals[fi])) : Double.nan
                if v.isNaN {
                    node = tr.d[node] != 0 ? tr.l[node] : tr.r[node]
                } else if v < tr.t[node] {
                    node = tr.l[node]
                } else {
                    node = tr.r[node]
                }
            }
            let li = tr.l[node] * 3
            s0 += Double(tr.w[li]) * leafScale
            s1 += Double(tr.w[li + 1]) * leafScale
            s2 += Double(tr.w[li + 2]) * leafScale
        }
        var p10 = s0 <= s1 ? s0 : s1
        let p50 = s1
        var p90 = s2 >= s1 ? s2 : s1
        var adj = cqrGlobal.count >= 2 ? cqrGlobal : [0.0, 0.0]
        if let kIdx = features.firstIndex(of: "k"), kIdx < vals.count, !vals[kIdx].isNaN {
            if let hit = cqrByK[String(Int(vals[kIdx]))], hit.count >= 2 { adj = hit }
        }
        p10 = min(p10 - adj[0], p50)
        p90 = max(p90 + adj[1], p50)
        return (p10, p50, p90)
    }
}
