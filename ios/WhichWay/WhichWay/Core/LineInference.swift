import Foundation

// Which train did the rider actually board? The sensors feel the moment the train pulls away; the feeds say when
// each train of each line reached the platform. The plan's line is the prior (the rider usually takes the route
// they picked), the felt departure against each train's time at the stop is the first evidence, the number of
// station stops felt during the ride (an express makes fewer than a local) and the time the rider walked off
// against each train's arrival at the alighting stop corroborate it. The transfer leg runs the same way with a
// stronger prior for the plan's line. Everything here is pure and runs in the package tests.

/// The candidates for the leg after a change, less the train the rider walked off to make it. At a change on the same
/// platform the train just left pulls out among the connecting trains, a few seconds from the rider's own pull-away,
/// and matched it better (Oct 20 at Hoyt: off the G at 9:24:23, onto the A at 9:25:17, and the change read as the G
/// again, "switched"). Stepping back onto the train just left is no change; staying on is read apart (`StayedOn`).
func excludingTrainLeft(_ cands: [BoardingCandidate], leftTrainId: String?) -> [BoardingCandidate] {
    guard let id = leftTrainId else { return cands }
    return cands.filter { $0.trainId != id }
}

/// The rider says they are not on a train while the train the phone has them on has already reached the stop the route
/// had them leave it at, by the feed (its time there, put back to the platform moment, has passed, or the feed has it
/// beyond): they got off there and the walk-off went unfelt, so the route goes on from the change (or the trip is over),
/// not back to the platform they boarded at. The moment they got off, else nil.
func unfeltAlighting(_ c: BoardingCandidate, departedTs: Double, now: Double) -> Double? {
    guard let off = c.alightIdx else { return nil }
    let at = (c.stopTs[off] ?? c.alightTs).map { PlatformTiming.atPlatform($0, route: c.route) }
    if let at = at, at > departedTs, at <= now { return at }
    if let p = c.progressIdx, p > off { return min(now, max(departedTs, at ?? now)) }
    return nil
}

/// How well a line at the boarding platform that is not one of the leg's suits the trip, for the line prior: 1 when its
/// train goes on to the destination or to the stop the leg leaves the train at (a rider could take it on purpose, the
/// A for the C), `oneChangeFit` when it reaches a station where a line to the destination calls (a change that makes
/// sense, `sensibleChangeStations`), else `noUseFit`: it leads away from the trip, and a rider with a route in hand does
/// not take it (none of the rider's trips to Nov 9 did; each time the phone said so it was wrong: the R under the F at
/// 4 Av-9 St, the D beside the F at W 4 St). `stationsAfter` are the line's stations past the boarding stop.
func platformLineFit(stationsAfter: [String], targets: Set<String>, changeStations: Set<String>,
                     oneChangeFit: Double = 0.6, noUseFit: Double = 0.05) -> Double {
    if stationsAfter.contains(where: targets.contains) { return 1 }
    if stationsAfter.contains(where: changeStations.contains) { return oneChangeFit }
    return noUseFit
}

/// The stations where changing onto a line that calls at `dest` makes sense for a rider on a leg riding `legKeys`: every
/// station of each line that calls at the destination, less those the leg's own lines call at (the leg's line takes the
/// rider there anyway: the D from W 4 St reaches Broadway-Lafayette, where the F home calls, and that is no reason to
/// take the D). `station` maps a stop to its complex.
func sensibleChangeStations(lines: [String: [String]], dest: String, legKeys: [String], station: (String) -> String) -> Set<String> {
    var out: Set<String> = []
    for stops in lines.values where stops.contains(where: { station($0) == dest }) {
        for st in stops { out.insert(station(st)) }
    }
    for k in legKeys { for st in lines[k] ?? [] { out.remove(station(st)) } }
    out.remove(dest)
    return out
}

/// A pull-away felt at a change sooner after the walk-off than `fraction` of the planned walk to the next platform: the
/// stairs or the passage, not a train (Oct 21 at W 4 St: off the F, then asked about the C before any train was taken).
/// Not for a change across the platform (no walk planned).
func departureTooSoonAfterChange(departedTs: Double, alightedTs: Double, walkSec: Double, fraction: Double = 0.5) -> Bool {
    walkSec > 0 && departedTs - alightedTs < fraction * walkSec
}

/// A train the rider could have boarded on one leg of the route: the line it runs, the feed's time at the
/// boarding stop (the last one published before the train moved on), the station stops it makes to the alighting
/// stop and the feed's time there.
/// The first and last poll at which the feed said something of a train (standing at a stop).
struct PollSpan: Equatable {
    var from: Double
    var to: Double
}

/// Modeled p50/p10/p90 stop arrival window captured from `LiveTrain.pred` (feed-timestamp frame).
struct ModeledStopWindow: Equatable {
    var p50: Double
    var lo: Double
    var hi: Double
}

struct BoardingCandidate: Equatable {
    var trainId: String          // LiveTrain.id, "F_N|tripId"
    var key: String              // line key, "F_N"
    var route: String            // "F"
    var boardTs: Double          // the feed's time at the boarding stop
    var alightTs: Double?        // the feed's time at the alighting stop, when this line serves it
    var stopsToAlight: Int?      // station stops from the boarding stop to the alighting stop on this line
    var chosen: Bool             // the itinerary's own train
    var onLeg: Bool              // one of the leg's lines (else another line at the station, same direction)
    var boardIdx: Int = 0        // the boarding stop's index on this line
    var alightIdx: Int? = nil    // the alighting stop's index on this line, when the line serves it
    var stoppedAtBoardTs: Double? = nil   // the last poll at which the feed placed the train standing at the boarding stop
    var stopTs: [Int: Double] = [:]       // the feed's latest time at each stop past the boarding stop (kept once the train has passed)
    var predStopTs: [Int: ModeledStopWindow] = [:] // modeled p50/lo/hi stop windows from `LiveTrain.pred`
    var progressIdx: Int? = nil           // the train's next stop index at the last poll
    var samePlatform: Bool = true         // boards at the leg's own platform (else another platform of the station: the 8 Av L beside the A/C/E)
    var stoodAt: [Int: PollSpan] = [:]    // past the boarding stop: the first and last poll at which the feed had the train standing at each stop
    var atOrigin: Bool = false            // the boarding stop is the train's first: its time there is the timetable's departure, not an arrival the feed saw
}

/// The train and line a leg was ridden on, as kept in the trip's record and shared if the rider shares trips.
struct BoardedLeg: Codable, Equatable {
    var leg: Int
    var key: String
    var trainId: String?
    var chosenKey: String?
    var confidence: Double
    var verdict: LineBelief.Verdict
    var evidence: [String]
}

/// What the phone believes about the train the rider boarded on a leg, after each piece of evidence.
struct LineBelief: Codable, Equatable {
    enum Verdict: String, Codable { case onPlan, switched, unsure }

    var leg: Int
    var byTrain: [String: Double]    // posterior per candidate train id
    var byLine: [String: Double]     // the same, summed per line key
    var chosenKey: String?           // the plan's line for this leg
    var evidence: [String] = []      // departure, stops, alighting

    /// The share held by "none of these trains": a train the feed did not show, or no train at all.
    static let noneKey = "?"
    var noneShare: Double { byLine[LineBelief.noneKey] ?? 0 }
    private var lines: [String: Double] { byLine.filter { $0.key != LineBelief.noneKey } }

    var bestKey: String? { lines.max { a, b in a.value != b.value ? a.value < b.value : a.key > b.key }?.key }
    var bestTrain: String? {
        guard let k = bestKey else { return nil }
        return byTrain.filter { $0.key.hasPrefix(k + "|") }.max { a, b in a.value != b.value ? a.value < b.value : a.key > b.key }?.key
    }
    var confidence: Double { lines.values.max() ?? 0 }
    var route: String? { bestKey.map { String($0.split(separator: "_").first ?? "") } }
    var chosenRoute: String? { chosenKey.map { String($0.split(separator: "_").first ?? "") } }

    /// Settled enough to say so: the best line holds 60% and leads the runner-up, or "none of these", by 20 points.
    var settled: Bool {
        let sorted = lines.values.sorted(by: >)
        guard let top = sorted.first, top >= 0.6 else { return false }
        let runnerUp = max(sorted.count > 1 ? sorted[1] : 0, noneShare)
        return top - runnerUp >= 0.2
    }

    var verdict: Verdict {
        guard settled, let b = bestKey else { return .unsure }
        return b == chosenKey ? .onPlan : .switched
    }

    var boarded: BoardedLeg? {
        guard let k = bestKey else { return nil }
        return BoardedLeg(leg: leg, key: k, trainId: bestTrain, chosenKey: chosenKey, confidence: confidence, verdict: verdict, evidence: evidence)
    }

    /// Taken from the plan because the boarding time passed with no departure felt (or none matched a train).
    var assumed: Bool { evidence.contains("schedule") || evidence.contains("plan") }
    /// The rider said so.
    var byHand: Bool { evidence.contains("hand") }

    /// The plan's own train and line, with nothing measured yet: the fallback when the sensors are off, missed
    /// the departure, or felt one that matched no train in the feed. `evidence` says which ("schedule", "plan").
    static func fromPlan(leg: Int, chosenKey: String?, chosenTrainId: String?, evidence: String) -> LineBelief? {
        guard let k = chosenKey else { return nil }
        return LineBelief(leg: leg, byTrain: chosenTrainId.map { [$0: 1.0] } ?? [:], byLine: [k: 1.0], chosenKey: k, evidence: [evidence])
    }

    /// The rider's own word: the line they boarded, with the candidate train of that line nearest the departure
    /// they felt (if any), and nothing later overrides it.
    static func byHand(leg: Int, key: String, chosenKey: String?, candidates: [BoardingCandidate], departedTs: Double?) -> LineBelief {
        let onLine = candidates.filter { $0.key == key }
        let train = departedTs.flatMap { ts in onLine.min { abs($0.boardTs - ts) < abs($1.boardTs - ts) } } ?? onLine.first
        return LineBelief(leg: leg, byTrain: train.map { [$0.trainId: 1.0] } ?? [:], byLine: [key: 1.0], chosenKey: chosenKey, evidence: ["hand"])
    }
}

/// Remembers, poll by poll, the feed's time at the boarding stop for every train of the lines at the platform,
/// so the train that just left can be matched after the feed has moved it on to its next stop.
struct DepartureLog: Equatable {
    struct Entry: Equatable {
        var trainId: String
        var key: String
        var route: String
        var boardTs: Double
        var alightTs: Double?
        var stops: Int?
        var onLeg: Bool
        var lastSeenTs: Double
        var boardIdx: Int = 0
        var alightIdx: Int? = nil
        var stoppedAtBoardTs: Double? = nil
        var stopTs: [Int: Double] = [:]
        var predStopTs: [Int: ModeledStopWindow] = [:]
        var progressIdx: Int? = nil
        var samePlatform: Bool = true
        var atOrigin: Bool = false
        /// The last poll at which the feed still listed the boarding stop, and the first at which it had gone past it:
        /// the train left the platform between the two, whatever its last published time there said.
        var listedTs: Double? = nil
        var passedTs: Double? = nil
        var stoodAt: [Int: PollSpan] = [:]
    }

    private(set) var entries: [String: Entry] = [:]
    /// The last poll the log took in.
    private(set) var lastPollTs = 0.0
    var keepSec = 3600.0

    /// One poll of one line's board. A train is taken up while it still lists the boarding stop; once known it
    /// keeps being followed after it has left: its next stop, the feed's time at every stop past the boarding stop
    /// (the last published time stands as the arrival once the stop has gone from its list), and the last poll at
    /// which the feed placed it standing at the platform. `span` is the leg's stop indices on this line (nil for a
    /// line that is at the platform but not on the leg).
    mutating func observe(trains: [LiveTrain], key: String, boardIdx: Int, span: (from: Int, to: Int)?, onLeg: Bool, now: Double, samePlatform: Bool = true) {
        let route = String(key.split(separator: "_").first ?? "")
        lastPollTs = max(lastPollTs, now)
        for t in trains {
            let pts = t.feedPoints ?? t.points
            let atBoard = pts.first(where: { $0.idx == boardIdx })?.ts
            var e: Entry
            if let known = entries[t.id] {
                e = known
            } else {
                guard let b = atBoard else { continue }
                e = Entry(trainId: t.id, key: key, route: route, boardTs: b, alightTs: nil, stops: nil, onLeg: onLeg, lastSeenTs: now, boardIdx: boardIdx, samePlatform: samePlatform,
                          atOrigin: boardIdx == 0)
            }
            if let b = atBoard { e.boardTs = b }
            if t.nextIdx <= boardIdx { e.listedTs = now } else if e.passedTs == nil { e.passedTs = now }
            e.lastSeenTs = now
            e.progressIdx = t.nextIdx
            for pt in pts where pt.idx > boardIdx { e.stopTs[pt.idx] = pt.ts }
            if let predPts = t.pred?.points {
                for pt in predPts where pt.idx > boardIdx {
                    e.predStopTs[pt.idx] = ModeledStopWindow(p50: pt.etaTs, lo: pt.loTs, hi: pt.hiTs)
                }
            }
            if let s = span {
                e.alightTs = pts.first(where: { $0.idx == s.to })?.ts ?? e.alightTs
                e.stops = s.to - s.from
                e.alightIdx = s.to
            }
            // standing at the platform just before the pull-away says which train left; a train laying over at its
            // terminal always stands there, so it says nothing
            if let pos = t.position, pos.status == "STOPPED_AT", pos.stopIdx == boardIdx, !pos.atTerminal, boardIdx > 0 { e.stoppedAtBoardTs = now }
            // standing at a stop beyond: a train held there keeps republishing its time at the stop as the moment it will
            // leave, so the time alone loses when it got there (Nov 2 at Jay St: in four minutes before its published time there)
            if let pos = t.position, pos.status == "STOPPED_AT", let i = pos.stopIdx, i > boardIdx {
                e.stoodAt[i] = PollSpan(from: e.stoodAt[i]?.from ?? now, to: now)
            }
            entries[t.id] = e
        }
        entries = entries.filter { now - $0.value.lastSeenTs <= keepSec }
    }

    private func candidate(_ e: Entry, chosenTrainId: String?) -> BoardingCandidate {
        BoardingCandidate(trainId: e.trainId, key: e.key, route: e.route, boardTs: e.boardTs, alightTs: e.alightTs,
                          stopsToAlight: e.stops, chosen: e.trainId == chosenTrainId, onLeg: e.onLeg, boardIdx: e.boardIdx, alightIdx: e.alightIdx,
                          stoppedAtBoardTs: e.stoppedAtBoardTs, stopTs: e.stopTs, predStopTs: e.predStopTs, progressIdx: e.progressIdx, samePlatform: e.samePlatform,
                          stoodAt: e.stoodAt, atOrigin: e.atOrigin)
    }

    /// All trains currently followed by this log, sorted deterministically by boarding time then trainId.
    func allCandidates(chosenTrainId: String? = nil) -> [BoardingCandidate] {
        entries.values
            .map { candidate($0, chosenTrainId: chosenTrainId) }
            .sorted { $0.boardTs != $1.boardTs ? $0.boardTs < $1.boardTs : $0.trainId < $1.trainId }
    }

    /// The trains whose time at the boarding stop fell within `windowSec` of a departure felt at `ts`.
    func candidates(departedTs ts: Double, windowSec: Double, chosenTrainId: String?) -> [BoardingCandidate] {
        entries.values
            .filter { abs($0.boardTs - ts) <= windowSec }
            .map { candidate($0, chosenTrainId: chosenTrainId) }
            .sorted { $0.boardTs != $1.boardTs ? $0.boardTs < $1.boardTs : $0.trainId < $1.trainId }
    }

    /// The same candidates with what the log has learned about them since (progress, stop times, arrival).
    func refreshed(_ cands: [BoardingCandidate]) -> [BoardingCandidate] {
        cands.map { c in
            guard let e = entries[c.trainId] else { return c }
            var r = candidate(e, chosenTrainId: nil)
            r.chosen = c.chosen
            return r
        }
    }

    func progressIdx(of trainId: String) -> Int? { entries[trainId]?.progressIdx }

    /// When each train the log follows that has gone past the boarding platform pulled away from it, by the feed
    /// (`onLegOnly`: the leg's own lines, at its own platform).
    func pullAways(onLegOnly: Bool = true) -> [Double] {
        entries.values.filter { (!onLegOnly || ($0.onLeg && $0.samePlatform)) && ($0.progressIdx ?? $0.boardIdx) > $0.boardIdx }
            .map { PlatformTiming.pullsAway($0.boardTs, route: $0.route) }.sorted()
    }

    /// The poll spans in which each such train left the platform: after the last poll that still listed it there and by
    /// the first that had it gone (a train's published time at the platform can be a minute off the moment it left).
    func pullAwaySpans(onLegOnly: Bool = true) -> [PollSpan] {
        entries.values.filter { (!onLegOnly || ($0.onLeg && $0.samePlatform)) && ($0.progressIdx ?? $0.boardIdx) > $0.boardIdx }
            .compactMap { e in e.listedTs.flatMap { l in e.passedTs.map { PollSpan(from: l, to: $0) } } }
            .sorted { $0.from < $1.from }
    }

    /// The moments each such train could have pulled away from the platform, wide enough for the feed's error: from a
    /// short dwell after its moment there (the feed's time less its usual lag, which can be off by tens of seconds) to the
    /// first poll that had it gone, or a long dwell when no poll has. A push inside one may be that train leaving.
    func departureWindows(onLegOnly: Bool = true, minDwellSec: Double = 15, lagErrorSec: Double = 20, longDwellSec: Double = 100) -> [PollSpan] {
        entries.values.filter { (!onLegOnly || ($0.onLeg && $0.samePlatform)) && ($0.progressIdx ?? $0.boardIdx) > $0.boardIdx }
            .map { e in
                let at = PlatformTiming.atPlatform(e.boardTs, route: e.route)
                return PollSpan(from: at + minDwellSec - lagErrorSec, to: max(at + longDwellSec, (e.passedTs ?? -.infinity) + 15))
            }
            .sorted { $0.from < $1.from }
    }

    /// When train `trainId` left the boarding platform, by the feed: seen gone past it (after the last poll that still
    /// listed the stop, by the first that did not, and not before its time there), or gone from the feed altogether once
    /// its time at the platform is `goneAfterSec` past (the feed drops a train as it leaves). Nil while the feed still
    /// lists it at the platform, however late (Oct 21 at 14 St: the A stood there past its time), or never saw it.
    func leftPlatformTs(_ trainId: String, goneAfterSec: Double = 90) -> Double? {
        guard let e = entries[trainId] else { return nil }
        let pull = PlatformTiming.pullsAway(e.boardTs, route: e.route)
        if let p = e.passedTs { return min(max(pull, e.listedTs ?? pull), p) }
        if e.lastSeenTs < lastPollTs, lastPollTs >= pull + goneAfterSec { return min(max(pull, e.lastSeenTs), lastPollTs) }
        return nil
    }

    /// One train the log follows, as a candidate, whatever its time at the platform was: the plan's own train
    /// when the sensors never named one.
    func entry(_ trainId: String, chosenTrainId: String? = nil) -> BoardingCandidate? {
        entries[trainId].map { candidate($0, chosenTrainId: chosenTrainId) }
    }

    /// A train the rider says they are on, taken up after it has left the platform (the log never saw it there):
    /// from here on the feed's polls keep its stop times and progress like any other entry.
    mutating func seed(_ c: BoardingCandidate, now: Double) {
        if var e = entries[c.trainId] {
            e.lastSeenTs = now
            entries[c.trainId] = e
            return
        }
        entries[c.trainId] = Entry(trainId: c.trainId, key: c.key, route: c.route, boardTs: c.boardTs, alightTs: c.alightTs, stops: c.stopsToAlight, onLeg: c.onLeg,
                                   lastSeenTs: now, boardIdx: c.boardIdx, alightIdx: c.alightIdx, stoppedAtBoardTs: c.stoppedAtBoardTs, stopTs: c.stopTs, predStopTs: c.predStopTs, progressIdx: c.progressIdx,
                                   samePlatform: c.samePlatform, atOrigin: c.atOrigin, stoodAt: c.stoodAt)
    }

    mutating func reset() { entries = [:]; lastPollTs = 0 }

    /// Did a train leave the boarding platform about when a pull-away was felt at `ts`? `left`: one went past the
    /// platform and pulled away within `windowSec` of it (by the feed's time, put back to the platform moment);
    /// `waiting`: some train the log follows has still not reached the platform, so the feed is alive here.
    /// Only trains at the rider's own platform can vouch for a pull-away: one leaving another platform of the station
    /// is what shook this one (Oct 12 at 4 Av-9 St: the R pulling out of the level below at 11:47:33 was felt on the
    /// F platform at 11:47:51, read as a ride on that R, and the trip ran a leg behind from there).
    ///
    /// A train held at the platform past its last published time there left when the feed stopped listing the stop: one
    /// still listed within `windowSec` before the pull-away and gone from the list within the feed's lag after it left
    /// then too (Oct 27 at W 4 St: the F the rider boarded at 16:58:29 had a time there two minutes earlier, the pull-away
    /// was withdrawn as no train's, and the next F, seven minutes behind, was taken for the ride).
    ///
    /// `onLegOnly` counts only the leg's own lines as having left (the F, not the G beside it), for the boarding gate.
    func departureCheck(at ts: Double, windowSec: Double = 120, onLegOnly: Bool = false) -> (left: Bool, waiting: Bool) {
        var left = false, waiting = false
        for e in entries.values {
            if onLegOnly, !e.onLeg { if (e.progressIdx ?? e.boardIdx) <= e.boardIdx { waiting = true }; continue }
            let passed = (e.progressIdx ?? e.boardIdx) > e.boardIdx
            if passed, e.samePlatform, abs(PlatformTiming.pullsAway(e.boardTs, route: e.route) - ts) <= windowSec { left = true }
            if passed, e.samePlatform, PlatformTiming.pullsAway(e.boardTs, route: e.route) <= ts + windowSec,
               let l = e.listedTs, let p = e.passedTs, l >= ts - windowSec, p >= ts - 30,
               p <= ts + PlatformTiming.recordedLag(route: e.route) + windowSec { left = true }
            if !passed { waiting = true }
        }
        return (left, waiting)
    }
}

/// The estimator. Likelihoods are a Gaussian on a floor, so one odd reading never rules a train out for good.
struct LineInference {
    var priorChosenFirstLeg = 0.5          // the plan is a coin toss against the other trains at the platform: the sensors decide
    var priorChosenLaterLeg = 0.7          // once the trip is under way the plan's transfer line is the stronger bet
    var otherLineAtPlatformWeight = 0.8    // a line that is not one of the leg's (a G beside the F) is a real choice, nearly on a par
    var otherPlatformWeight = 0.2          // a line at another platform of the station (the 8 Av L from the A/C/E, the R under the F) needs a detour the plan did not have
    var priorNone = 0.1                    // "none of these trains": one the feed did not show, or a departure that was not a train
    var noneLike = 0.2                     // how well "none of these" fits each piece of evidence: a candidate about 1.8 sigma off
    var dwellSec = PlatformTiming.dwellSec // the train pulls away about this long after it really reached the platform
    /// From a feed time at a stop to the moment the train really reached the platform (PlatformTiming); the feed's
    /// time runs 30 to 90 s late depending on the line. Tests that reason in feed time set this to zero.
    var recordedLag: (String) -> Double = { PlatformTiming.recordedLag(route: $0) }
    var departureSigmaSec = 40.0
    /// A train at its first stop (the L laying over at 8 Av) has no arrival the feed could have seen: its time
    /// there is the timetable's departure, which the real pull-away misses by a minute or two either way. The
    /// looser fit is also a weaker one: its likelihood is scaled by the ratio of the sigmas, so a train the feed
    /// actually tracked to the platform outweighs one whose time is a guess, even when the guess lands closer.
    var terminalDepartureSigmaSec = 120.0
    var departureWindowSec = 300.0
    var alightLagSec = 20.0                // the rider walks off about this long after the train really reached the platform
    var alightSigmaSec = 75.0
    /// Each station stop felt beyond those the train made costs this factor. Felt stops are a floor, not a count: the
    /// phone misses most of them (Nov 9: 0 of 31 legs felt the train's own count, every one of them short, 5 of 11 at
    /// best), so a train that made more stops than were felt is not counted against, or every short count reads as the
    /// express beside the local (Nov 4 at W 4 St: the F home, 5 stops felt of its 10, taken for the D).
    var stopMiscountFactor = 0.35
    var floor = 0.04                       // every candidate keeps this share of the peak likelihood
    var stoppedAtSigmaSec = 60.0           // the feed placed the train at the platform this long before the felt pull-away
    var stoppedAtFloor = 0.3               // a candidate the feed never showed standing at the platform keeps this much
    var rideSigmaSec = 90.0                // a felt station stop against the feed's time at the stop
    var stopLagSec = 0.0                   // a felt station stop begins when the train really reaches the platform
    var locationSigmaM = 150.0             // a fix after walking off against the alighting stop's position
    /// A train that does not serve the leg's alighting stop is judged at the walk-off against whichever of its own stops
    /// is nearest in time, and a train is nearly always within a minute of one: that match says about half what a match
    /// at the one stop the route names does, and counts as much.
    var nearestStopFactor = 0.5
    /// How far the timing of the station stops felt during the ride is trusted, as an exponent on its likelihood (1: in
    /// full, 0: not at all). The trip review has the felt stops matching the train's real ones on no leg, yet in full
    /// they outvoted the departure and the plan mid-ride (Nov 2, 4 and 5 at W 4 St: the F read as the D, the B, the F
    /// again). Until stop sensing matches the trains, they nudge and never decide. The count at the walk-off is a floor
    /// (`withStops`).
    var feltStopTrust = 0.25
    /// A fix (no worse than 100 m) kilometres from where a train would have left the rider rules it out more firmly than
    /// one odd timing does: where the rider is, not when, is what the plan's train cannot argue with.
    var locationFloor = 0.01

    /// The plan's line's share of the prior: the default for the leg, pulled halfway toward what this rider has
    /// actually done on this trip before, once that is known.
    func priorChosen(leg: Int, learnedShare: Double?) -> Double {
        let base = leg == 0 ? priorChosenFirstLeg : priorChosenLaterLeg
        guard let s = learnedShare else { return base }
        return min(0.95, max(0.3, 0.5 * base + 0.5 * s))
    }

    /// The prior over candidates: the plan's line gets its share, the leg's other lines split the rest, a line
    /// at the platform that is not on the leg counts half; within a line the trains are equal.
    /// `lineFit` scales the other lines' weights: how well each suits the trip (`platformLineFit`), times what the
    /// rider's own habits say of it, as the planner puts them on the leg's plan.
    /// When a personalized `corridorPrior` with `totalWeight >= 1.5` is supplied, bounded line-affinity scaling
    /// nudges Leg 0 toward usual corridor lines (`0.7..1.5x`) and Leg 1+ toward the active transfer corridor set
    /// (`1.35x+` vs `0.65x`), leaving timing/stop/GPS evidence free to override when contradictory.
    func prior(
        _ cands: [BoardingCandidate],
        leg: Int,
        chosenKey: String?,
        learnedShare: Double? = nil,
        lineFit: [String: Double] = [:],
        corridorPrior: CorridorPrior? = nil,
        transferStation: String? = nil
    ) -> [String: Double] {
        guard !cands.isEmpty else { return [:] }
        let pc = priorChosen(leg: leg, learnedShare: learnedShare)
        var lineWeight: [String: Double] = [:]
        for c in cands where c.key != chosenKey {
            lineWeight[c.key] = (c.onLeg ? 1.0 : (c.samePlatform ? otherLineAtPlatformWeight : otherPlatformWeight)) * (lineFit[c.key] ?? 1)
        }
        let hasChosen = chosenKey != nil && cands.contains { $0.key == chosenKey }
        let otherTotal = lineWeight.values.reduce(0, +)
        var lineMass: [String: Double] = [:]
        if hasChosen, let ck = chosenKey {
            lineMass[ck] = otherTotal > 0 ? pc : 1.0
            // the other lines share the rest in proportion to their weights; a lone weak alternative (the L from the
            // other platform, and nothing else) keeps its weight rather than inheriting the whole remainder
            for (k, w) in lineWeight { lineMass[k] = (1 - pc) * w / max(otherTotal, 1.0) }
        } else {
            for (k, w) in lineWeight { lineMass[k] = otherTotal > 0 ? w / otherTotal : 0 }
        }
        if let cp = corridorPrior, cp.totalWeight >= 1.5 {
            var scales: [String: Double] = [:]
            if leg == 0, !cp.leg0Shares.isEmpty {
                for k in lineMass.keys {
                    let s = cp.leg0Share(k)
                    scales[k] = min(1.5, max(0.7, 0.7 + 0.8 * s))
                }
            } else if leg >= 1, let st = transferStation, let corridorSet = cp.transferCorridorLines[st], !corridorSet.isEmpty {
                for k in lineMass.keys {
                    if corridorSet.contains(k) {
                        let ls = cp.transferLineShare(at: st, key: k)
                        scales[k] = min(1.60, 1.35 + 0.25 * ls)
                    } else {
                        scales[k] = 0.65
                    }
                }
            }
            if !scales.isEmpty {
                let origSum = lineMass.values.reduce(0, +)
                var scaled: [String: Double] = [:]
                for (k, m) in lineMass { scaled[k] = m * (scales[k] ?? 1.0) }
                let newSum = scaled.values.reduce(0, +)
                if origSum > 0, newSum > 0 {
                    for (k, v) in scaled { lineMass[k] = v * (origSum / newSum) }
                }
            }
        }
        var countByLine: [String: Int] = [:]
        for c in cands { countByLine[c.key, default: 0] += 1 }
        var out: [String: Double] = [:]
        for c in cands { out[c.trainId] = (1 - priorNone) * (lineMass[c.key] ?? 0) / Double(countByLine[c.key] ?? 1) }
        out[LineBelief.noneKey] = priorNone
        return out
    }

    private func gaussian(_ delta: Double, sigma: Double) -> Double {
        floor + (1 - floor) * exp(-0.5 * (delta / sigma) * (delta / sigma))
    }

    private func belief(leg: Int, chosenKey: String?, weights: [String: Double], cands: [BoardingCandidate], evidence: [String]) -> LineBelief {
        let total = weights.values.reduce(0, +)
        var byTrain: [String: Double] = [:]
        var byLine: [String: Double] = [:]
        if total > 0 {
            for (id, w) in weights { byTrain[id] = w / total }
            for c in cands { byLine[c.key, default: 0] += byTrain[c.trainId] ?? 0 }
            if let n = byTrain[LineBelief.noneKey] { byLine[LineBelief.noneKey] = n }
        }
        return LineBelief(leg: leg, byTrain: byTrain, byLine: byLine, chosenKey: chosenKey, evidence: evidence)
    }

    /// "None of these" against one piece of evidence: `noneLike` when the evidence said something about the
    /// candidates, unchanged when it said nothing.
    private func none(_ b: LineBelief, informative: Bool) -> [String: Double] {
        guard let n = b.byTrain[LineBelief.noneKey] else { return [:] }
        return [LineBelief.noneKey: n * (informative ? noneLike : 1)]
    }

    /// The belief right after the sensors felt the train leave at `departedTs`: each train's time at the stop
    /// against that moment, and, when the feed reported vehicle positions, whether it had the train standing at
    /// the platform just before (a train never seen standing there keeps `stoppedAtFloor`).
    func fromDeparture(_ cands: [BoardingCandidate], departedTs: Double, leg: Int, chosenKey: String?, learnedShare: Double? = nil,
                       lineFit: [String: Double] = [:], corridorPrior: CorridorPrior? = nil, transferStation: String? = nil) -> LineBelief {
        let p = prior(cands, leg: leg, chosenKey: chosenKey, learnedShare: learnedShare, lineFit: lineFit, corridorPrior: corridorPrior, transferStation: transferStation)
        let positions = cands.contains { $0.stoppedAtBoardTs != nil }
        var w: [String: Double] = [:]
        for c in cands {
            let delta = departedTs - (c.boardTs - recordedLag(c.route) + dwellSec)
            let sigma = c.atOrigin ? terminalDepartureSigmaSec : departureSigmaSec
            var like = gaussian(delta, sigma: sigma) * (departureSigmaSec / sigma)
            if positions {
                like *= c.stoppedAtBoardTs.map { stoppedAtFloor + (1 - stoppedAtFloor) * exp(-0.5 * pow(max(0, departedTs - $0 - 15) / stoppedAtSigmaSec, 2)) } ?? stoppedAtFloor
            }
            w[c.trainId] = (p[c.trainId] ?? 0) * like
        }
        if let n = p[LineBelief.noneKey], !cands.isEmpty { w[LineBelief.noneKey] = n * noneLike * (positions ? stoppedAtFloor : 1) }
        var evidence: [String] = cands.isEmpty ? [] : ["departure"]
        if positions { evidence.append("position") }
        return belief(leg: leg, chosenKey: chosenKey, weights: w, cands: cands, evidence: evidence)
    }

    /// The belief during the ride: the station stops felt so far (`stopTimes`, when each began) against each
    /// train's actual times at the stops past the boarding stop, and how many stops the train has reached by
    /// `now` against how many were felt. Recomputed from the departure belief at every poll, so it never
    /// compounds.
    func withRide(_ b: LineBelief, candidates cands: [BoardingCandidate], stopTimes: [Double], now: Double) -> LineBelief {
        guard !b.byTrain.isEmpty, !stopTimes.isEmpty, cands.contains(where: { !$0.stopTs.isEmpty }) else { return b }
        var w: [String: Double] = none(b, informative: true)
        if let n = b.byTrain[LineBelief.noneKey] { w[LineBelief.noneKey] = n * pow(noneLike, feltStopTrust * Double(stopTimes.count)) }
        for c in cands {
            let lag = recordedLag(c.route)
            let expected = c.stopTs.filter { $0.key > c.boardIdx }.sorted { $0.key < $1.key }.map { $0.value - lag + stopLagSec }
            guard !expected.isEmpty else { w[c.trainId] = b.byTrain[c.trainId] ?? 0; continue }
            let reached = expected.filter { $0 <= now }.count
            var like = floor + (1 - floor) * pow(stopMiscountFactor, Double(max(0, stopTimes.count - reached)))
            for felt in stopTimes {
                let nearest = expected.map { abs(felt - $0) }.min() ?? Double.infinity
                like *= gaussian(nearest, sigma: rideSigmaSec)
            }
            w[c.trainId] = (b.byTrain[c.trainId] ?? 0) * pow(like, feltStopTrust)
        }
        return belief(leg: b.leg, chosenKey: b.chosenKey, weights: w, cands: cands, evidence: b.evidence + ["ride"])
    }

    /// The belief after a location fix following the walk-off: `distanceM` is the fix's distance to each
    /// candidate's alighting stop (a candidate whose stop position is unknown keeps its weight). A fix is where the
    /// rider is, not one odd reading: its floor is `locationFloor`, so a train whose stop then was a kilometre off is
    /// all but ruled out (Nov 4: off at 7 Av on the F, and the D, which never goes there, kept the leg at 87%).
    func withLocation(_ b: LineBelief, candidates cands: [BoardingCandidate], distanceM: [String: Double]) -> LineBelief {
        guard !b.byTrain.isEmpty, !distanceM.isEmpty else { return b }
        var w: [String: Double] = none(b, informative: true)
        for c in cands {
            let like = distanceM[c.trainId].map { locationFloor + (1 - locationFloor) * exp(-0.5 * pow($0 / locationSigmaM, 2)) } ?? 1.0
            w[c.trainId] = (b.byTrain[c.trainId] ?? 0) * like
        }
        return belief(leg: b.leg, chosenKey: b.chosenKey, weights: w, cands: cands, evidence: b.evidence + ["location"])
    }

    /// The moment a candidate really reached stop `idx`, from the feed's time the log kept for it.
    private func atPlatform(_ c: BoardingCandidate, _ idx: Int) -> Double? {
        c.stopTs[idx].map { $0 - recordedLag(c.route) }
    }

    /// The stop a rider on this train walked off at, at `ts`: whichever of its stops past the boarding stop it was at then,
    /// the leg's own alighting stop when that fits about as well as the best (within `alightSigmaSec`). The same test for
    /// every train, on the plan or off it: a rider who gets off the plan's train two stops early (Oct 13: off the F at
    /// Carroll St, not 4 Av-9 St) is judged at Carroll St, as a train off the plan is judged at its own stop then. Judging
    /// the plan's train at the plan's stop only, and every other train at its best stop, handed such a walk-off to whatever
    /// train ran beside it (the D, 57%).
    func alightingStop(_ c: BoardingCandidate, at ts: Double) -> Int? {
        func off(_ feedTs: Double) -> Double { abs(feedTs - recordedLag(c.route) - ts) }
        let best = c.stopTs.filter { $0.key > c.boardIdx }.min { off($0.value) < off($1.value) }
        guard let a = c.alightIdx, let planned = c.stopTs[a] ?? c.alightTs else { return best?.key ?? c.alightIdx }
        guard let b = best, b.key != a else { return a }
        return off(planned) <= off(b.value) + alightSigmaSec ? a : b.key
    }

    /// The station stops this train made between the departure and the walk-off, by the feed's times, when the
    /// leg's own count does not apply (a line off the plan): how many of its stops fell inside the ride.
    func stopsMade(_ c: BoardingCandidate, departedTs: Double, alightedTs: Double) -> Int? {
        if let s = c.stopsToAlight { return s }
        let made = c.stopTs.keys.filter { $0 > c.boardIdx }.compactMap { atPlatform(c, $0) }.filter { $0 > departedTs && $0 <= alightedTs + alightLagSec }
        return c.stopTs.isEmpty ? nil : made.count
    }

    /// The belief after the ride: `stopsFelt` station stops were felt between the departure and walking off, at least
    /// that many made (felt stops are a floor: `stopMiscountFactor`). A
    /// train that does not serve the leg's alighting stop is judged on the stops it made over the ride, by the
    /// feed's own times, when `departedTs` and `alightedTs` are given.
    func withStops(_ b: LineBelief, candidates cands: [BoardingCandidate], stopsFelt: Int, departedTs: Double? = nil, alightedTs: Double? = nil) -> LineBelief {
        guard !b.byTrain.isEmpty else { return b }
        func expected(_ c: BoardingCandidate) -> Int? {
            if let d = departedTs, let a = alightedTs { return stopsMade(c, departedTs: d, alightedTs: a) }
            return c.stopsToAlight
        }
        guard cands.contains(where: { expected($0) != nil }) else { return b }
        // felt no more stops than any train made: a short count fits every train, and "none of these" no worse
        let informative = cands.contains { expected($0).map { stopsFelt > $0 } ?? false }
        var w: [String: Double] = none(b, informative: informative)
        for c in cands {
            let like = expected(c).map { floor + (1 - floor) * pow(stopMiscountFactor, Double(max(0, stopsFelt - $0))) } ?? 1.0
            w[c.trainId] = (b.byTrain[c.trainId] ?? 0) * like
        }
        return belief(leg: b.leg, chosenKey: b.chosenKey, weights: w, cands: cands, evidence: b.evidence + ["stops"])
    }

    /// The belief after the rider walked off at `alightedTs`: each train against the stop it was at then (`alightingStop`),
    /// in full at the leg's own alighting stop, at `nearestStopFactor` at any other stop (a train is nearly always within a
    /// minute of one); one with no stop times known keeps only the floor.
    func withAlighting(_ b: LineBelief, candidates cands: [BoardingCandidate], alightedTs: Double) -> LineBelief {
        guard !b.byTrain.isEmpty, cands.contains(where: { $0.alightTs != nil || !$0.stopTs.isEmpty }) else { return b }
        var w: [String: Double] = none(b, informative: true)
        for c in cands {
            let stop = alightingStop(c, at: alightedTs)
            let planned = stop == nil || stop == c.alightIdx
            let arrival = planned ? (stop.flatMap { c.stopTs[$0] } ?? c.alightTs) : stop.flatMap { c.stopTs[$0] }
            let own = planned ? 1 : nearestStopFactor
            let like = arrival.map { own * gaussian(alightedTs - ($0 - recordedLag(c.route) + alightLagSec), sigma: alightSigmaSec) } ?? floor
            w[c.trainId] = (b.byTrain[c.trainId] ?? 0) * like
        }
        return belief(leg: b.leg, chosenKey: b.chosenKey, weights: w, cands: cands, evidence: b.evidence + ["alighting"])
    }
}
