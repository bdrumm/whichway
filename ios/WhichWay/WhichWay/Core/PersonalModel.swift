import Foundation

/// A running estimate that leans toward recent trips: the first few samples average, later ones blend in at a
/// quarter weight each, so a change of habit shows within a few trips.
struct PaceStat: Codable, Equatable {
    var mean = 0.0
    var n = 0

    mutating func add(_ v: Double) {
        mean = n == 0 ? v : mean + (v - mean) * max(0.25, 1.0 / Double(n + 1))
        n += 1
    }
}

/// What this phone has learned about its rider: how fast they walk on the street, how long they take from the
/// street to the platform at each station, how long their changes take, and how long their usual places are
/// from their stations. Lives on the phone; nothing here is shared unless the rider opts into telemetry, and
/// then only each trip's own measurements go.
struct PersonalModel: Codable, Equatable {
    var walkSpeed = PaceStat()                        // metres per minute toward the station
    var access: [String: PaceStat] = [:]              // origin station id -> seconds from the radius to the platform
    var accessDefault = PaceStat()
    var transfer: [String: PaceStat] = [:]            // transfer station name -> seconds walking between trains
    /// "station|<stop off>><stop on>" -> seconds walking between those two platforms. Optional so models saved
    /// before it still load.
    var transferPair: [String: PaceStat]? = nil
    var transferDefault = PaceStat()
    var placeToStation: [String: PaceStat] = [:]      // "placeId|stationId" -> seconds from leaving the place to the station
    /// "origin|dest|leg" -> line key -> rides the sensors put on that line. Optional so models saved before it
    /// still load.
    var lineChoices: [String: [String: Int]]? = nil
    var trips = 0
    var lastLearnedTs: Double?

    static let defaultWalkSpeed = 80.0

    var walkSpeedMPerMin: Double { walkSpeed.n > 0 ? min(130, max(45, walkSpeed.mean)) : PersonalModel.defaultWalkSpeed }

    /// Seconds from the street to the platform at a station: its own figure, else the rider's average anywhere.
    func accessSec(station: String) -> Double? {
        if let s = access[station], s.n > 0 { return s.mean }
        return accessDefault.n > 0 ? accessDefault.mean : nil
    }

    /// Seconds the rider's changes take at a station, once seen twice there (else the average, once seen three times).
    func transferSec(station: String) -> Double? {
        if let s = transfer[station], s.n >= 2 { return s.mean }
        return transferDefault.n >= 3 ? transferDefault.mean : nil
    }

    /// The walk the planner should allow for a change at a station: the rider's own, once known there, in place of
    /// the timetable's minimum, whichever way it differs (the MTA's figure is 3 minutes even across the platform at
    /// Jay St, where this rider takes a quarter of a minute), never under `floorSec`.
    static let transferFloorSec = 15.0
    func plannedTransferSec(station: String, scheduled: Int) -> Int {
        guard let s = transfer[station], s.n >= 2 else { return scheduled }
        return Int(max(PersonalModel.transferFloorSec, s.mean).rounded())
    }

    static func pairKey(station: String, stops: String) -> String { "\(station)|\(stops)" }

    /// The walk for a change between two particular platforms: the rider's own between them, once seen twice;
    /// else the station's figure, which mixes all its platforms, so it is taken only where it cannot mislead. Across
    /// the platform it is never used (a long walk elsewhere in the complex would slow the step across); between
    /// platforms only when longer than `scheduled` (Oct 21: at 14 St-8 Av the quick step from the A to the E is no
    /// measure of the walk to the L, which is much farther).
    func plannedTransferSec(station: String, stops: String, scheduled: Int, acrossPlatform: Bool) -> Int {
        if let s = transferPair?[PersonalModel.pairKey(station: station, stops: stops)], s.n >= 2 {
            return Int(max(PersonalModel.transferFloorSec, s.mean).rounded())
        }
        guard !acrossPlatform, let s = transfer[station], s.n >= 2 else { return scheduled }
        return max(scheduled, Int(s.mean.rounded()))
    }

    /// Learned transfer seconds for this specific change when backed by at least two of the rider's trips;
    /// nil while the planner is still relying on the timetable or platform-distance estimate.
    func learnedTransferSec(station: String, stops: String, acrossPlatform: Bool) -> Int? {
        if let s = transferPair?[PersonalModel.pairKey(station: station, stops: stops)], s.n >= 2 {
            return Int(max(PersonalModel.transferFloorSec, s.mean).rounded())
        }
        guard !acrossPlatform, let s = transfer[station], s.n >= 2 else { return nil }
        return Int(max(PersonalModel.transferFloorSec, s.mean).rounded())
    }

    func placeToStationSec(place: String, station: String) -> Double? {
        guard let s = placeToStation["\(place)|\(station)"], s.n > 0 else { return nil }
        return s.mean
    }

    /// How often this rider has actually ridden the plan's line on a leg of this trip, once three rides are
    /// known; the line inference pulls its prior toward it. nil until then.
    func chosenLineShare(origin: String, dest: String, leg: Int, chosenKey: String) -> Double? {
        guard let m = lineChoices?["\(origin)|\(dest)|\(leg)"] else { return nil }
        let n = m.values.reduce(0, +)
        guard n >= 3 else { return nil }
        return Double(m[chosenKey] ?? 0) / Double(n)
    }

    /// Minutes from a point this far away to standing on the platform at the station.
    func walkMinutes(meters: Double, station: String?) -> Int {
        let sec = meters / walkSpeedMPerMin * 60 + (station.flatMap { accessSec(station: $0) } ?? 0)
        return max(1, Int((sec / 60).rounded()))
    }

    /// Learns what a finished trip measured. Returns whether anything was learned.
    @discardableResult
    mutating func learn(_ t: TripTimeline) -> Bool {
        var any = false
        if let v = t.walkSpeedMPerMin { walkSpeed.add(min(150, max(30, v))); any = true }
        if let a = t.accessSec, a >= 15, a <= 900 {
            access[t.originStation, default: PaceStat()].add(a)
            accessDefault.add(a)
            any = true
        }
        // a change across the platform is a quarter of a minute of walking (Jay St, 17 s on Oct 6; 11 to 12 s on Oct
        // 8); anything shorter is a false alighting, not a change
        if let x = t.transferStation, let s = t.transferWalkSec, s >= 8, s <= 900 {
            transfer[x, default: PaceStat()].add(s)
            transferDefault.add(s)
            if let p = t.transferStops {
                var m = transferPair ?? [:]
                m[PersonalModel.pairKey(station: x, stops: p), default: PaceStat()].add(s)
                transferPair = m
            }
            any = true
        }
        if let p = t.placeId, let arr = t.arrivedStationTs, arr - t.startTs >= 30, arr - t.startTs <= 3600 {
            placeToStation["\(p)|\(t.originStation)", default: PaceStat()].add(arr - t.startTs)
            any = true
        }
        for b in t.boarded where b.verdict != .unsure {
            var m = lineChoices ?? [:]
            m["\(t.originStation)|\(t.destStation)|\(b.leg)", default: [:]][b.key, default: 0] += 1
            lineChoices = m
            any = true
        }
        if any { trips += 1; lastLearnedTs = t.endedTs }
        return any
    }
}

/// Proactive walking guidance to the origin station: "Leave by HH:MM (in N min)", flagging slack under 2 min.
struct WalkAdvice: Equatable {
    var text: String
    /// True when slack before leaving is under 2 minutes (amber highlight).
    var tight: Bool
    var leaveByTs: Double?
    var slackSec: Double?
}

/// Pure leave-by walk copy for a rider approaching `originId`, tested in `WhichWayCoreTests`.
func walkAdvice(
    meters: Double,
    walkSpeedMPerMin: Double,
    accessSec: Double,
    placeName: String?,
    placeUsualSec: Double?,
    boardTs: Double?,
    now: Double
) -> WalkAdvice {
    let speed = max(30.0, walkSpeedMPerMin)
    let walkSec = placeUsualSec ?? (meters / speed * 60.0 + accessSec)
    let mins = max(1, Int((walkSec / 60.0).rounded()))
    let prefix = placeName.map { "\($0): " } ?? ""

    guard let board = boardTs else {
        var text = prefix + (placeUsualSec != nil ? "usually \(mins) min" : "\(Fmt.miles(meters)) away · \(mins) min walk")
        if placeUsualSec == nil, accessSec >= 30 { text += " · \(Int((accessSec / 60.0).rounded())) min to platform" }
        return WalkAdvice(text: text, tight: false, leaveByTs: nil, slackSec: nil)
    }

    let leaveBy = board - walkSec
    let slack = leaveBy - now
    let tight = slack < 120.0
    if slack < 0 {
        let left = max(0.0, board - now)
        let reach = speed * max(0.0, left - accessSec) / 60.0
        let shortM = max(0.0, meters - reach)
        var text = "\(prefix)Leave now · \(mins) min walk"
        if placeUsualSec == nil, shortM > 15 { text += " · you'd be \(Fmt.miles(shortM)) short" }
        return WalkAdvice(text: text, tight: true, leaveByTs: leaveBy, slackSec: slack)
    }
    let inPart: String
    if slack < 60.0 {
        inPart = "now"
    } else {
        let inMin = max(1, Int((slack / 60.0).rounded()))
        inPart = "in \(inMin) min"
    }
    let text = "\(prefix)Leave by \(Fmt.hhmm(leaveBy)) (\(inPart)) · \(mins) min walk"
    return WalkAdvice(text: text, tight: tight, leaveByTs: leaveBy, slackSec: slack)
}
