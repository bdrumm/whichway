import Foundation

// Trip candidates on a leg, itineraries on a path (one or two legs), scheduled headways and expected times.
// Port of segmentTrips / legTrips / pathTrips / schedHeadwayAt in site/rt-client.js.

struct TripCandidate: Identifiable {
    var id: String { train.id }
    var train: LiveTrain
    var key: String
    var boardTs: Double
    var arriveTs: Double
    var rideSec: Double
    var schedRideSec: Double?
    var stopsToOrigin: Int
    var arriveLoTs: Double? = nil
    var arriveHiTs: Double? = nil
    var feedArriveTs: Double? = nil
    var arriveSource: String? = nil
    /// A train the feed only plays the timetable for boards at the early edge of the engine's window (`boardTs`);
    /// this is the engine's central time, nil for a tracked train.
    var boardCentralTs: Double? = nil
    var rideVsSchedSec: Double? { schedRideSec.map { rideSec - $0 } }
    /// "not tracked yet · may come 1:30 early" for a train the feed only plays the timetable for.
    var timetableNote: String? {
        guard train.isTimetable else { return nil }
        return boardCentralTs.map { $0 - boardTs >= 30 ? "not tracked yet · may come \(Fmt.mmss($0 - boardTs)) early" : "not tracked yet" } ?? "not tracked yet"
    }

    /// "10:49–10:54 · feed says 10:49" when the engine's window and the feed's own time are known.
    var rangeText: String? {
        guard let lo = arriveLoTs, let hi = arriveHiTs else { return nil }
        var s = "\(Fmt.hhmm(lo))–\(Fmt.hhmm(hi))"
        if let f = feedArriveTs, abs(f - arriveTs) >= 60 { s += " · feed says \(Fmt.hhmm(f))" }
        return s
    }
}

struct Itinerary: Identifiable {
    var id: String { legs.map { $0.train.tripId }.joined(separator: "+") }
    var legs: [TripCandidate]
    var boardTs: Double
    var arriveTs: Double
    var totalSec: Double
    var walkSec: Double
    var waitAtTransferSec: Double?
    var connectionMarginSec: Double?
    var nextIfMissedSec: Double?
    var schedRideSec: Double
    var rideVsSchedSec: Double
    /// The connection is a train already standing across the platform when the rider gets there; the margin is then
    /// the time left before its doors close (TransferTiming.standingCatchSec after they opened).
    var catchesStanding = false
    /// The line of the train after the connection (`nextIfMissedSec` after it): the one to take if it is missed.
    var nextIfMissedRoute: String? = nil
    /// Structured bimodal transfer-risk and arrival-distribution summary when available.
    var transferRisk: TransferRiskSummary? = nil
}

/// The connection at a change for a rider ready to board at `ready`: the first train of the next leg whose doors open
/// after then, or, across the platform, one already standing there with its doors still open. The margin is what is
/// left to spare: until the doors open, or until a standing one's doors close. `ready` counts from the doors of the
/// train in hand opening (its `arriveTs`), so the doors-open shift at both ends leaves the choice and the margin as
/// they were when both ends were the feed's entry.
func connection(_ seconds: [TripCandidate], ready: Double, transfer: PathTransfer) -> (train: TripCandidate, marginSec: Double, standing: Bool)? {
    let from = transfer.acrossPlatform ? ready - TransferTiming.standingCatchSec : ready
    guard let b = seconds.first(where: { $0.boardTs >= from }) else { return nil }
    let standing = b.boardTs < ready
    return (b, standing ? b.boardTs + TransferTiming.standingCatchSec - ready : b.boardTs - ready, standing)
}

/// Trains of a line board that carry a rider from fromIdx to toIdx (feed ETAs at both stops). The times are the
/// moments the doors open (PlatformTiming.doorsOpen): to board, and to get off at the far end, not the feed's entry
/// into the station (Nov 2: the countdown read zero with the train just coming in) nor its later time for the stop
/// that the engine is calibrated on.
func segmentTrips(_ lb: LineBoard, line: LineTopology, fromIdx: Int, toIdx: Int, now: Double, maxN: Int = 6) -> [TripCandidate] {
    let sched = line.runBetween(fromIdx, toIdx).map(Double.init)
    var out: [TripCandidate] = []
    for t in lb.trains {
        guard let boardF = t.points.first(where: { $0.idx == fromIdx })?.ts, let arriveF = t.points.first(where: { $0.idx == toIdx })?.ts else { continue }
        let at = { (ts: Double) in PlatformTiming.doorsOpen(ts, route: t.route) }
        // a train the feed only plays the timetable for may be minutes ahead of it, unseen (Nov 4 2026: the G at 4 Av-9 St
        // minutes before the time every clock showed): be on the platform by the early edge of the engine's window
        let early = t.isTimetable ? t.pred?.point(at: fromIdx).map { min(boardF, $0.loTs) } : nil
        let board = at(early ?? boardF), arrive = at(arriveF)
        // a train that has pulled away is gone: the countdown reaching zero (the doors opening) keeps it until it pulls away
        if PlatformTiming.pullsAway(boardF, route: t.route) < now || arrive <= board { continue }
        var c = TripCandidate(train: t, key: lb.key, boardTs: board, arriveTs: arrive, rideSec: arrive - board, schedRideSec: sched, stopsToOrigin: max(1, fromIdx - t.nextIdx + 1))
        if early != nil { c.boardCentralTs = at(boardF) }
        if let pt = t.pred?.point(at: toIdx) { c.arriveLoTs = at(pt.loTs); c.arriveHiTs = at(pt.hiTs); c.arriveSource = pt.source }
        c.feedArriveTs = t.feedPoints?.first(where: { $0.idx == toIdx }).map { at($0.ts) }
        out.append(c)
    }
    out.sort { $0.boardTs < $1.boardTs }
    return Array(out.prefix(maxN))
}

/// Candidates for a merged leg (parallel routes), merged by boarding time.
func legTrips(boards: [String: LineBoard], schedule: ClientSchedule, leg: PathLeg, now: Double, maxN: Int = 6) -> [TripCandidate] {
    var out: [TripCandidate] = []
    for k in leg.keys {
        guard let lb = boards[k], let line = schedule.lines[k], let ix = leg.idx[k] else { continue }
        out.append(contentsOf: segmentTrips(lb, line: line, fromIdx: ix.from, toIdx: ix.to, now: now, maxN: maxN))
    }
    out.sort { $0.boardTs < $1.boardTs }
    return Array(out.prefix(maxN))
}

/// A rider reaching the platform this long after the doors opened still makes it: they stand open about
/// `dwellSec - doorsOpenSec` (20 s), and the last part of that is the chime.
let reachDoorsSec = 10.0

/// Live itineraries for a path option, earliest arrival first. `reachTs`: the moment the rider can be on the first
/// platform, at their own pace from where the phone is; a first train that has pulled in and gone by then cannot be
/// made and is skipped (one whose doors opened up to `reachDoorsSec` before is still caught), so the route offers the next
/// realistic one. Nil: the rider is at the station, or where they are is not known.
func pathTrips(boards: [String: LineBoard], schedule: ClientSchedule, option: PathOption, now: Double, maxN: Int = 5, reachTs: Double? = nil) -> [Itinerary] {
    let sched = Double(option.schedSec)
    // the trains the rider can make, out of all the feed has (filtered before counting: the next few trains of a
    // two-line leg cover only about 20 min); none in reach in the feed, the next ones anyway rather than nothing
    // (Oct 13: every route read "no train in the feeds yet" for a rider far from the station)
    func firstLeg(_ n: Int) -> [TripCandidate] {
        guard let r = reachTs else { return legTrips(boards: boards, schedule: schedule, leg: option.legs[0], now: now, maxN: n) }
        let all = legTrips(boards: boards, schedule: schedule, leg: option.legs[0], now: now, maxN: 60)
        let ok = all.filter { $0.boardTs + reachDoorsSec >= r }
        return Array((ok.isEmpty ? all : ok).prefix(n))
    }
    if option.legs.count == 1 {
        let its = firstLeg(maxN + 8).map { t in
            Itinerary(legs: [t], boardTs: t.boardTs, arriveTs: t.arriveTs, totalSec: t.arriveTs - now, walkSec: 0, waitAtTransferSec: nil, connectionMarginSec: nil,
                      nextIfMissedSec: nil, schedRideSec: sched, rideVsSchedSec: t.rideSec - sched,
                      transferRisk: TransferRisk.directSummary(leg: t))
        }
        return Array(its.sorted { $0.arriveTs < $1.arriveTs }.prefix(maxN))
    }
    guard let transfer = option.transfer, option.legs.count == 2 else { return [] }
    let walk = transfer.plannedSec
    let firsts = firstLeg(maxN + 6)
    let seconds = legTrips(boards: boards, schedule: schedule, leg: option.legs[1], now: now, maxN: 40)
    var out: [Itinerary] = []
    var seen = Set<String>()
    for a in firsts {
        // a first train the feed only plays the timetable for may reach the change minutes early, unseen (Nov 4 2026: the
        // G timetabled into Hoyt after the A had left came in early and made it): plan the connection from
        // the early edge of its window; the next train is shown as the one if it does not come early
        let early = a.train.isTimetable ? min(a.arriveTs, a.arriveLoTs ?? a.arriveTs) : a.arriveTs
        guard let c = connection(seconds, ready: early + walk, transfer: transfer), !seen.contains(c.train.train.tripId) else { continue }
        let b = c.train
        seen.insert(b.train.tripId)
        let next = seconds.first(where: { $0.boardTs > b.boardTs })
        let cands = Array(seconds.filter { $0.boardTs >= b.boardTs - 1e-6 }.prefix(4))
        let risk = TransferRisk.summary(
            leg1: a,
            transfer: transfer,
            connections: cands,
            walkSec: walk,
            fallbackHeadwaySec: option.wait2Sec > 0 ? option.wait2Sec * 2 : nil
        )
        out.append(Itinerary(legs: [a, b], boardTs: a.boardTs, arriveTs: b.arriveTs, totalSec: b.arriveTs - now, walkSec: walk,
                             waitAtTransferSec: max(0, b.boardTs - a.arriveTs), connectionMarginSec: c.marginSec,
                             nextIfMissedSec: next.map { $0.boardTs - b.boardTs }, schedRideSec: sched, rideVsSchedSec: (b.arriveTs - a.boardTs) - sched,
                             catchesStanding: c.standing, nextIfMissedRoute: next?.train.route, transferRisk: risk))
    }
    return Array(out.sorted { $0.arriveTs < $1.arriveTs }.prefix(maxN))
}

/// The itinerary of a ride in progress: leg `leg` is the train the rider is on (the departure log's time at the
/// platform, the feed's latest time at the leg's last stop), and the leg after it, if any, the first train that
/// makes the connection, as for a fresh itinerary. The planner's own itineraries moved on to the next train when
/// this one left, so they no longer say when this ride ends; this does. Nil when the train is gone from the feed
/// with no time kept for the alighting stop and no scheduled run to fall back on. Without a connecting train in the
/// feeds yet, the arrival is the schedule's (half a headway's wait and the scheduled ride) and the itinerary carries
/// only the leg in hand.
///
/// `departedTs`, the pull-away the phone felt: a train felt leaving well after the feed's time at the platform (held
/// there, or no feed to say) rides on from then, the scheduled run at least (Oct 21: the A at 14 St). A train gone from
/// the feed (offline underground) is followed from what the departure log kept of it, so the leg in hand is never left
/// showing the train of the leg before (Oct 21: "On the A" on the F from W 4 St).
func ridingItinerary(boards: [String: LineBoard], schedule: ClientSchedule, option: PathOption, leg: Int, boarded c: BoardingCandidate, now: Double,
                     departedTs: Double? = nil, calibrator: OnlineTripCalibrator? = nil, clientModel: ClientModel? = nil) -> Itinerary? {
    guard option.legs.indices.contains(leg), let ix = option.legs[leg].idx[c.key] else { return nil }
    let run = schedule.lines[c.key]?.runBetween(ix.from, ix.to).map(Double.init)
    let t = boards[c.key]?.trains.first(where: { $0.id == c.trainId }) ?? keptTrain(c)
    let at = { (ts: Double) in PlatformTiming.doorsOpen(ts, route: t.route) }
    guard let arriveF = t.points.first(where: { $0.idx == ix.to })?.ts ?? c.stopTs[ix.to] ?? c.alightTs ?? run.map({ c.boardTs + $0 }) else { return nil }
    var board = at(c.boardTs)
    var arriveTs = max(at(arriveF), board + 1)
    if let dep = departedTs, dep > board - PlatformTiming.doorsOpenSec + 60 {
        arriveTs = max(arriveTs, dep + (run ?? arriveTs - board))
        board = dep
    }
    var a = TripCandidate(train: t, key: c.key, boardTs: board, arriveTs: arriveTs, rideSec: arriveTs - board, schedRideSec: run, stopsToOrigin: 0)
    if let pt = t.pred?.point(at: ix.to) { a.arriveLoTs = at(pt.loTs); a.arriveHiTs = at(pt.hiTs); a.arriveSource = pt.source }
    a.feedArriveTs = t.feedPoints?.first(where: { $0.idx == ix.to }).map { at($0.ts) }
    if let cal = calibrator {
        let adj = cal.adjustArrival(
            baseArriveTs: a.arriveTs,
            baseLoTs: a.arriveLoTs,
            baseHiTs: a.arriveHiTs,
            feedArriveTs: a.feedArriveTs,
            now: now,
            clientModel: clientModel,
            route: t.route
        )
        a.arriveTs = adj.arriveTs
        a.rideSec = max(1, a.arriveTs - a.boardTs)
        if a.arriveLoTs != nil || adj.source == "onboard-hold" || adj.source == "onboard-stops" {
            a.arriveLoTs = adj.loTs
            a.arriveHiTs = adj.hiTs
        }
        if adj.source == "onboard-hold" || adj.source == "onboard-stops" {
            a.arriveSource = adj.source
        }
    }
    let sched = Double(option.schedSec)
    if leg == option.legs.count - 1 {
        return Itinerary(legs: [a], boardTs: board, arriveTs: a.arriveTs, totalSec: a.arriveTs - now, walkSec: 0, waitAtTransferSec: nil, connectionMarginSec: nil,
                         nextIfMissedSec: nil, schedRideSec: sched, rideVsSchedSec: a.rideSec - sched,
                         transferRisk: TransferRisk.directSummary(leg: a))
    }
    guard leg == 0, option.legs.count == 2, let transfer = option.transfer else { return nil }
    let walk = transfer.plannedSec
    // the connection: the first train at the transfer platform after the walk, or after now when the first leg is already
    // behind; across the platform, one still standing there when the rider steps off counts too (`connection`), and the
    // train in hand counts as getting in at the early end of its window: the train across the platform is worth the try,
    // the next one only a short wait behind it (Oct 22 at Jay St: the C named, the A that came two minutes after the F not)
    let early = transfer.acrossPlatform ? min(a.arriveTs, a.arriveLoTs ?? a.arriveTs) : a.arriveTs
    let earliest = max(early + walk, now)
    let seconds = legTrips(boards: boards, schedule: schedule, leg: option.legs[1], now: earliest - TransferTiming.standingCatchSec, maxN: 40)
    if let c = connection(seconds, ready: earliest, transfer: transfer) {
        let b = c.train
        let next = seconds.first(where: { $0.boardTs > b.boardTs })
        let cands = Array(seconds.filter { $0.boardTs >= b.boardTs - 1e-6 }.prefix(4))
        let risk = TransferRisk.summary(
            leg1: a,
            transfer: transfer,
            connections: cands,
            walkSec: walk,
            fallbackHeadwaySec: option.wait2Sec > 0 ? option.wait2Sec * 2 : nil
        )
        return Itinerary(legs: [a, b], boardTs: board, arriveTs: b.arriveTs, totalSec: b.arriveTs - now, walkSec: walk,
                         waitAtTransferSec: max(0, b.boardTs - a.arriveTs), connectionMarginSec: c.marginSec,
                         nextIfMissedSec: next.map { $0.boardTs - b.boardTs }, schedRideSec: sched, rideVsSchedSec: (b.arriveTs - board) - sched,
                         catchesStanding: c.standing, nextIfMissedRoute: next?.train.route, transferRisk: risk)
    }
    let ride2 = Double(option.legs[1].schedRideSec ?? 0)
    let arrive2 = earliest + option.wait2Sec + ride2
    return Itinerary(legs: [a], boardTs: board, arriveTs: arrive2, totalSec: arrive2 - now, walkSec: walk,
                     waitAtTransferSec: earliest + option.wait2Sec - a.arriveTs, connectionMarginSec: nil,
                     nextIfMissedSec: nil, schedRideSec: sched, rideVsSchedSec: (arrive2 - board) - sched)
}

/// A train the feed no longer carries, as the departure log kept it: its line, its progress, its time at the alighting stop.
private func keptTrain(_ c: BoardingCandidate) -> LiveTrain {
    let tripId = c.trainId.split(separator: "|", maxSplits: 1).last.map(String.init) ?? c.trainId
    return LiveTrain(key: c.key, tripId: tripId, trainId: nil, route: c.route, points: [], nextIdx: c.progressIdx ?? c.boardIdx + 1, nextName: "",
                     etaTs: c.alightTs ?? c.boardTs, schedTs: nil, schedMethod: nil, latenessSec: nil, effectiveLatenessSec: nil, position: nil,
                     corroboration: "kept", trackChanged: false, started: true, segment: nil, lastRun: nil)
}

/// Stops left on leg `leg` before the rider gets off (the alighting stop counted), from the train's progress in the
/// feed: the leg's whole count while the train has yet to reach the boarding stop, 0 once it is due at or past the
/// alighting one. `at`: the train stands at the alighting stop now.
func rideStopsLeft(_ c: TripCandidate, option p: PathOption, leg: Int) -> (left: Int, total: Int, at: Bool)? {
    guard p.legs.indices.contains(leg), let ix = p.legs[leg].idx[c.key] else { return nil }
    let total = max(1, ix.to - ix.from)
    if let pos = c.train.position, !pos.derived, pos.status == "STOPPED_AT", pos.stopIdx == ix.to { return (0, total, true) }
    return (max(0, min(ix.to - c.train.nextIdx + 1, total)), total, false)
}

/// The train the planner's itinerary boards on leg `leg` of `option`, as a boarding candidate the departure log
/// could have made for it: the feed's time at the boarding stop (the itinerary's doors-open moment put back to the
/// feed's, PlatformTiming.feedTs), the leg's stops and the train's times at them. The ride the plan has the rider on, when the sensors have
/// not named a train (or the rider has not), so the card and the Live Activity follow it from the boarding time
/// on instead of the planner's next train. `it` is the planner's full itinerary, or one carrying only this leg.
func plannedCandidate(_ it: Itinerary, option: PathOption, leg: Int) -> BoardingCandidate? {
    let i = it.legs.count == option.legs.count ? leg : 0
    guard it.legs.indices.contains(i), option.legs.indices.contains(leg) else { return nil }
    let tc = it.legs[i]
    guard let ix = option.legs[leg].idx[tc.key] else { return nil }
    let feed = { (ts: Double) in PlatformTiming.feedTs(doorsOpen: ts, route: tc.train.route) }
    var stopTs: [Int: Double] = [:]
    for p in tc.train.feedPoints ?? tc.train.points where p.idx > ix.from { stopTs[p.idx] = p.ts }
    return BoardingCandidate(trainId: tc.train.id, key: tc.key, route: tc.train.route, boardTs: feed(tc.boardTs), alightTs: feed(tc.arriveTs),
                             stopsToAlight: ix.to - ix.from, chosen: true, onLeg: true, boardIdx: ix.from, alightIdx: ix.to, stopTs: stopTs,
                             progressIdx: tc.train.nextIdx)
}

/// Between trains at the change: the next train of leg `leg` from its platform, the one the rider can still make
/// (a train standing there counts until it pulls away), with the one after it in case it is missed.
func connectionItinerary(boards: [String: LineBoard], schedule: ClientSchedule, option: PathOption, leg: Int, now: Double) -> Itinerary? {
    guard option.legs.indices.contains(leg) else { return nil }
    let trains = legTrips(boards: boards, schedule: schedule, leg: option.legs[leg], now: now, maxN: 6)
    guard let b = trains.first else { return nil }
    let next = trains.first { $0.boardTs > b.boardTs }
    let sched = Double(option.legs[leg].schedRideSec ?? 0)
    return Itinerary(legs: [b], boardTs: b.boardTs, arriveTs: b.arriveTs, totalSec: b.arriveTs - now, walkSec: 0, waitAtTransferSec: nil, connectionMarginSec: nil,
                     nextIfMissedSec: next.map { $0.boardTs - b.boardTs }, schedRideSec: sched, rideVsSchedSec: b.rideSec - sched)
}

/// Scheduled headway (s) of a leg's routes at a stop around `now`, from the per-line schedules.
func schedHeadwayAt(schedule: ClientSchedule, lineSched: [String: [LineSchedEntry]], keys: [String], stop: String, now: Double, windowSec: Double = 1800) -> Double? {
    var rate = 0.0
    for k in keys {
        guard let line = schedule.lines[k], let i = line.stops.firstIndex(of: stop), let entries = lineSched[k], !entries.isEmpty else { continue }
        var n = 0
        for e in entries {
            if e.lastIdx < i { continue }
            guard let run = line.runBetween(i, e.lastIdx) else { continue }
            if abs((e.ts - Double(run)) - now) <= windowSec { n += 1 }
        }
        if n >= 1 { rate += Double(n) / (2 * windowSec) }
    }
    return rate > 0 ? 1 / rate : nil
}

/// Expected time: half the scheduled headway as the wait at the origin and at the change, scheduled rides, the typical
/// time lost on each stretch at this hour, and a hold risk from the hold log.
func evaluate(_ option: inout PathOption, schedule: ClientSchedule, lineSched: [String: [LineSchedEntry]], now: Double,
              holds: HoldsSummary?, deviations: [String: LineDeviation], hour: Int) {
    let hw1 = schedHeadwayAt(schedule: schedule, lineSched: lineSched, keys: option.legs[0].keys, stop: option.legs[0].from, now: now)
    option.wait1Sec = hw1.map { min($0 / 2, 900) } ?? 300
    if option.legs.count > 1 {
        let hw2 = schedHeadwayAt(schedule: schedule, lineSched: lineSched, keys: option.legs[1].keys, stop: option.legs[1].from, now: now)
        option.wait2Sec = hw2.map { min($0 / 2, 900) } ?? 300
    } else {
        option.wait2Sec = 0
    }
    var holdMap: [String: HoldStop] = [:]
    for h in holds?.byStop ?? [] { holdMap[h.stopId] = h }
    for i in option.legs.indices {
        let leg = option.legs[i]
        guard let line = schedule.lines[leg.primaryKey], let ix = leg.idx[leg.primaryKey] else { continue }
        var typical: Double? = nil
        if let dev = deviations[leg.primaryKey] {
            var sum = 0.0
            var any = false
            var s = ix.from + 1
            while s <= ix.to { if let v = dev.typical(stopId: line.stops[s], hour: hour) { sum += v; any = true }; s += 1 }
            typical = any ? sum : nil
        }
        let trips = max(60, (lineSched[leg.primaryKey] ?? []).count)
        var risk = 0.0
        var s = ix.from + 1
        while s <= ix.to { if let h = holdMap[line.stops[s]] { risk += h.perDay * h.medianSec / Double(trips) }; s += 1 }
        option.legs[i].typicalSec = typical
        option.legs[i].holdRiskSec = risk
    }
    option.expectedSec = option.wait1Sec + Double(option.schedSec) + option.typicalSec + option.holdRiskSec + option.wait2Sec
}

func nyHour(_ ts: Double) -> Int {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(identifier: "America/New_York") ?? .current
    return cal.component(.hour, from: Date(timeIntervalSince1970: ts))
}

// MARK: - Exact Joint Bimodal Transfer-Catch Risk

/// Asymmetric arrival window `(p10, p50, p90)` modeled as a continuous two-piece normal anchored at median `p50`
/// (exact 10th, 50th, and 90th percentiles, respecting right-skewed subway delay tails).
struct LegWindow: Equatable {
    var p10: Double
    var p50: Double
    var p90: Double

    init(p10: Double, p50: Double, p90: Double) {
        self.p50 = p50
        self.p10 = min(p10, p50)
        self.p90 = max(p90, p50)
    }

    /// Lower half-scale sigma_minus = (p50 - p10) / z_0.9.
    var sigmaMinus: Double { max(0.0, (p50 - p10) / TransferRisk.z90) }
    /// Upper half-scale sigma_plus = (p90 - p50) / z_0.9.
    var sigmaPlus: Double { max(0.0, (p90 - p50) / TransferRisk.z90) }

    /// Closed-form exact mean of the two-piece normal: `p50 + (sigmaPlus - sigmaMinus) / sqrt(2*pi)`.
    var mean: Double { p50 + (sigmaPlus - sigmaMinus) / TransferRisk.sqrt2Pi }

    /// Exact CDF `P(X <= x)` with optional extra Gaussian std `extraStd` combined in quadrature.
    func cdf(_ x: Double, extraStd: Double = 0.0) -> Double {
        let baseSigma = x <= p50 ? sigmaMinus : sigmaPlus
        let sigma = (baseSigma * baseSigma + extraStd * extraStd).squareRoot()
        if sigma <= 1e-9 { return x < p50 ? 0.0 : 1.0 }
        return TransferRisk.normalCDF((x - p50) / sigma)
    }

    func shifted(by delta: Double) -> LegWindow {
        LegWindow(p10: p10 + delta, p50: p50 + delta, p90: p90 + delta)
    }
}

/// One candidate connecting train on the second leg at the transfer platform.
struct ConnectionOption: Equatable {
    var id: String
    var route: String
    var boardTs: Double
    var boardStdSec: Double = 0.0
    var arrive: LegWindow

    init(id: String, route: String, boardTs: Double, boardStdSec: Double = 0.0, arrive: LegWindow) {
        self.id = id
        self.route = route
        self.boardTs = boardTs
        self.boardStdSec = max(0.0, boardStdSec)
        self.arrive = arrive
    }
}

/// One weighted component of the bimodal / multi-modal final arrival mixture.
struct ArrivalMixtureComponent: Equatable {
    var prob: Double
    var arrive: LegWindow
}

/// Structured bimodal transfer-risk and arrival-distribution summary attached to itineraries, ranked routes, and lanes.
struct TransferRiskSummary: Equatable {
    /// Probability of catching the planned connecting train (`1.0` for direct rides).
    var catchProb: Double
    /// Expected final arrival timestamp `E[A]` under the arrival mixture.
    var expectedArriveTs: Double
    /// 90th-percentile final arrival timestamp `Q_0.9(A)` under the arrival mixture.
    var p90ArriveTs: Double
    /// Extra seconds incurred if the planned connection is missed (`0` for direct rides).
    var missPenaltySec: Double
    /// Arrival timestamp on the missed-connection branch (next train after the planned connection); nil when direct.
    var missBranchArriveTs: Double?
    /// Concise 1-line causal transfer risk text, e.g. `"85% catch at W 4 St · miss +8m"`.
    var causalReason: String?
    /// Transfer station name when this summary describes a 2-leg transfer; nil for direct rides.
    var station: String? = nil
    /// Normalized mixture components for exact `arriveByProb(_:)`.
    var components: [ArrivalMixtureComponent] = []

    /// Exact arrive-by probability `P(A <= deadlineTs)` under the bimodal mixture.
    func arriveByProb(_ deadlineTs: Double) -> Double {
        if !components.isEmpty {
            var p = 0.0
            for c in components where c.prob > 0 { p += c.prob * c.arrive.cdf(deadlineTs) }
            return min(max(p, 0.0), 1.0)
        }
        let spread = max(0.0, p90ArriveTs - expectedArriveTs)
        if spread <= 1e-6 { return deadlineTs >= expectedArriveTs ? 1.0 : 0.0 }
        let sigma = spread / TransferRisk.z90
        return min(max(TransferRisk.normalCDF((deadlineTs - expectedArriveTs) / sigma), 0.0), 1.0)
    }

    /// Concise bimodal callout for cards/lanes (`"85% catch at W 4 St · miss +8m"`), nil when safe or direct.
    var catchCallout: String? {
        guard let st = station, catchProb < 0.95, missPenaltySec >= 60 else { return nil }
        let pct = max(1, min(99, Int((catchProb * 100).rounded())))
        let missMin = max(1, Int((missPenaltySec / 60.0).rounded()))
        return "\(pct)% catch at \(st) · miss +\(missMin)m"
    }

    /// True when the miss-branch tail should be drawn on `LaneBar` (`catchProb < 0.90 && missPenaltySec >= 180`).
    var showsMissBranch: Bool {
        station != nil && catchProb < 0.90 && missPenaltySec >= 180 && missBranchArriveTs != nil
    }
}

/// Exact analytical transfer-catch distribution and bimodal arrival summary.
struct TransferRiskResult: Equatable {
    /// Catch probability `P(catch T2^(m) | T1)` for each candidate connection in ascending departure order.
    var catchProbabilities: [Double]
    /// Probability of catching the earliest listed candidate (`catchProbabilities.first ?? 0`).
    var catchFirstProb: Double
    /// Residual probability of missing all listed candidate trains (covered by the fallback-headway mode in `components`).
    var missAllProb: Double
    /// Exact bimodal / multi-modal expected final arrival timestamp `E[A]`.
    var expectedArriveTs: Double
    /// Exact mixture 10th percentile `Q_0.1(A)`.
    var p10ArriveTs: Double
    /// Exact mixture median `Q_0.5(A)`.
    var p50ArriveTs: Double
    /// Exact mixture 90th percentile `Q_0.9(A)`.
    var p90ArriveTs: Double
    /// Normalized mixture components (probabilities sum to 1) used for `arriveByProb(_:)`.
    var components: [ArrivalMixtureComponent]

    /// Exact arrive-by probability `P(A <= deadlineTs)` under the joint bimodal mixture.
    func arriveByProb(_ deadlineTs: Double) -> Double {
        var p = 0.0
        for c in components where c.prob > 0 {
            p += c.prob * c.arrive.cdf(deadlineTs)
        }
        return min(max(p, 0.0), 1.0)
    }
}

/// Exact joint bimodal transfer-catch and arrival-distribution utility.
/// Mirrors `TransferRisk` in `mta_delay_insights/realtime/journey.py`.
enum TransferRisk {
    /// Standard normal 90th percentile quantile `Phi^{-1}(0.9)`.
    static let z90 = 1.2815515655446004
    static let sqrt2Pi = 2.5066282746310002
    static let defaultFallbackHeadwaySec = 480.0

    static func normalCDF(_ x: Double) -> Double {
        0.5 * (1.0 + erf(x / 2.0.squareRoot()))
    }

    /// Compute exact catch probabilities `P(catch T2^(m) | T1)`, bimodal `E[A]`, `Q_0.1/Q_0.5/Q_0.9(A)`,
    /// and `P(A <= T*)` from asymmetric leg arrival distributions and personal walk time.
    static func evaluate(
        leg1Arrive: LegWindow,
        walkSec: Double,
        walkStdSec: Double = 0.0,
        standingCatchSec: Double = 0.0,
        connections: [ConnectionOption],
        fallbackHeadwaySec: Double? = nil
    ) -> TransferRiskResult? {
        let sorted = connections.sorted { $0.boardTs < $1.boardTs }
        guard !sorted.isEmpty else { return nil }
        let ready = leg1Arrive.shifted(by: max(0.0, walkSec))
        let wStd = max(0.0, walkStdSec)
        let grace = max(0.0, standingCatchSec)

        var probs: [Double] = []
        var prevCum = 0.0
        for c in sorted {
            let deadline = c.boardTs + grace
            let extraStd = (wStd * wStd + c.boardStdSec * c.boardStdSec).squareRoot()
            let cum = max(prevCum, min(1.0, ready.cdf(deadline, extraStd: extraStd)))
            probs.append(max(0.0, cum - prevCum))
            prevCum = cum
        }
        let missAll = max(0.0, 1.0 - prevCum)

        // Infer fallback headway from candidate spacing when not explicitly supplied.
        let inferredHw: Double
        if let hw = fallbackHeadwaySec, hw > 0 {
            inferredHw = hw
        } else if sorted.count >= 2 {
            var gaps: [Double] = []
            for i in 1..<sorted.count {
                let g = sorted[i].boardTs - sorted[i - 1].boardTs
                if g > 30 { gaps.append(g) }
            }
            gaps.sort()
            inferredHw = gaps.isEmpty ? defaultFallbackHeadwaySec : gaps[gaps.count / 2]
        } else {
            inferredHw = defaultFallbackHeadwaySec
        }

        var components: [ArrivalMixtureComponent] = []
        for (p, c) in zip(probs, sorted) where p > 0 {
            components.append(ArrivalMixtureComponent(prob: p, arrive: c.arrive))
        }
        if missAll > 1e-12, let last = sorted.last {
            components.append(ArrivalMixtureComponent(prob: missAll, arrive: last.arrive.shifted(by: inferredHw)))
        }
        // Normalize against tiny floating-point drift
        let totalP = components.reduce(0.0) { $0 + $1.prob }
        if totalP > 0 {
            for i in components.indices { components[i].prob /= totalP }
        }

        let expected = components.reduce(0.0) { $0 + $1.prob * $1.arrive.mean }
        let p10 = mixtureQuantile(components, q: 0.1)
        let p50 = mixtureQuantile(components, q: 0.5)
        let p90 = mixtureQuantile(components, q: 0.9)

        return TransferRiskResult(
            catchProbabilities: probs,
            catchFirstProb: probs.first ?? 0.0,
            missAllProb: missAll,
            expectedArriveTs: expected,
            p10ArriveTs: min(p10, p50),
            p50ArriveTs: p50,
            p90ArriveTs: max(p90, p50),
            components: components
        )
    }

    /// Convenience helper over live `TripCandidate`s and a `PathTransfer` (using `PersonalModel`'s walk time when passed).
    static func evaluate(
        leg1: TripCandidate,
        transfer: PathTransfer,
        connections: [TripCandidate],
        walkSec: Double? = nil,
        walkStdSec: Double = 0.0,
        fallbackHeadwaySec: Double? = nil
    ) -> TransferRiskResult? {
        let l1 = LegWindow(p10: leg1.arriveLoTs ?? leg1.arriveTs, p50: leg1.arriveTs, p90: leg1.arriveHiTs ?? leg1.arriveTs)
        let opts = connections.map { c in
            let w = LegWindow(p10: c.arriveLoTs ?? c.arriveTs, p50: c.arriveTs, p90: c.arriveHiTs ?? c.arriveTs)
            return ConnectionOption(id: c.id, route: c.train.route, boardTs: c.boardTs, arrive: w)
        }
        return evaluate(
            leg1Arrive: l1,
            walkSec: walkSec ?? transfer.plannedSec,
            walkStdSec: walkStdSec,
            standingCatchSec: transfer.acrossPlatform ? TransferTiming.standingCatchSec : 0.0,
            connections: opts,
            fallbackHeadwaySec: fallbackHeadwaySec
        )
    }

    /// Structured summary for a 1-leg direct ride when an arrival window is known.
    static func directSummary(leg: TripCandidate) -> TransferRiskSummary? {
        guard leg.arriveLoTs != nil || leg.arriveHiTs != nil else { return nil }
        let w = LegWindow(p10: leg.arriveLoTs ?? leg.arriveTs, p50: leg.arriveTs, p90: leg.arriveHiTs ?? leg.arriveTs)
        return TransferRiskSummary(
            catchProb: 1.0,
            expectedArriveTs: w.mean,
            p90ArriveTs: w.p90,
            missPenaltySec: 0.0,
            missBranchArriveTs: nil,
            causalReason: nil,
            station: nil,
            components: [ArrivalMixtureComponent(prob: 1.0, arrive: w)]
        )
    }

    /// Structured bimodal summary for a 2-leg transfer ride, suitable for `RouteRank`, `RouteLanes`, and thin views.
    static func summary(
        leg1: TripCandidate,
        transfer: PathTransfer,
        connections: [TripCandidate],
        walkSec: Double? = nil,
        walkStdSec: Double = 0.0,
        fallbackHeadwaySec: Double? = nil
    ) -> TransferRiskSummary? {
        let sorted = connections.sorted { $0.boardTs < $1.boardTs }
        guard let first = sorted.first,
              let res = evaluate(leg1: leg1, transfer: transfer, connections: sorted, walkSec: walkSec, walkStdSec: walkStdSec, fallbackHeadwaySec: fallbackHeadwaySec) else {
            return nil
        }
        let missArr: Double
        if sorted.count >= 2 {
            missArr = max(sorted[1].arriveTs, first.arriveTs + max(0.0, sorted[1].boardTs - first.boardTs))
        } else {
            let hw = (fallbackHeadwaySec ?? 0) > 0 ? fallbackHeadwaySec! : defaultFallbackHeadwaySec
            missArr = first.arriveTs + hw
        }
        let missPenalty = max(0.0, missArr - first.arriveTs)
        var reason: String? = nil
        if res.catchFirstProb < 0.95, missPenalty >= 60 {
            let pct = max(1, min(99, Int((res.catchFirstProb * 100).rounded())))
            let missMin = max(1, Int((missPenalty / 60.0).rounded()))
            reason = "\(pct)% catch at \(transfer.station) · miss +\(missMin)m"
        }
        return TransferRiskSummary(
            catchProb: res.catchFirstProb,
            expectedArriveTs: res.expectedArriveTs,
            p90ArriveTs: res.p90ArriveTs,
            missPenaltySec: missPenalty,
            missBranchArriveTs: missPenalty > 0 ? missArr : nil,
            causalReason: reason,
            station: transfer.station,
            components: res.components
        )
    }

    /// Build a `TransferRiskSummary` directly from an already-evaluated `TransferRiskResult` (for ranking / unit tests).
    static func summary(
        from result: TransferRiskResult,
        station: String? = nil,
        plannedArriveTs: Double? = nil,
        missBranchArriveTs: Double? = nil
    ) -> TransferRiskSummary {
        let base = plannedArriveTs ?? result.components.first?.arrive.p50 ?? result.p50ArriveTs
        let missArr = missBranchArriveTs ?? (result.components.count > 1 ? result.components[1].arrive.p50 : nil)
        let missPenalty = missArr.map { max(0.0, $0 - base) } ?? 0.0
        var reason: String? = nil
        if let st = station, result.catchFirstProb < 0.95, missPenalty >= 60 {
            let pct = max(1, min(99, Int((result.catchFirstProb * 100).rounded())))
            let missMin = max(1, Int((missPenalty / 60.0).rounded()))
            reason = "\(pct)% catch at \(st) · miss +\(missMin)m"
        }
        return TransferRiskSummary(
            catchProb: result.catchFirstProb,
            expectedArriveTs: result.expectedArriveTs,
            p90ArriveTs: result.p90ArriveTs,
            missPenaltySec: missPenalty,
            missBranchArriveTs: missPenalty > 0 ? missArr : nil,
            causalReason: reason,
            station: station,
            components: result.components
        )
    }

    private static func mixtureQuantile(_ components: [ArrivalMixtureComponent], q: Double) -> Double {
        guard !components.isEmpty else { return 0.0 }
        var lo = Double.infinity
        var hi = -Double.infinity
        for c in components {
            lo = min(lo, c.arrive.p10 - 6.0 * max(c.arrive.sigmaMinus, 30.0))
            hi = max(hi, c.arrive.p90 + 6.0 * max(c.arrive.sigmaPlus, 30.0))
        }
        func cdf(_ x: Double) -> Double {
            components.reduce(0.0) { $0 + $1.prob * $1.arrive.cdf(x) }
        }
        for _ in 0..<64 {
            let mid = 0.5 * (lo + hi)
            if cdf(mid) < q { lo = mid } else { hi = mid }
        }
        return 0.5 * (lo + hi)
    }
}
