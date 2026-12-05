import Foundation

/// A change the rider can make before the route's own: off the line being ridden at a station it calls at short of
/// the planned change, onto a line that reaches the same destination (Oct 22 and Oct 27: the F planned to change at
/// W 4 St, the rider stepped across the platform onto the A at Jay St). Nothing the sensors feel tells such a change
/// apart from staying on: two steps across, then a train that moves like the one left. So the route offers it to the
/// rider, and it is the rider's word that hands the trip over.
struct EarlyChange: Equatable {
    var option: PathOption            // the route that changes there
    var station: String               // the change's station id
    var stationName: String
    var stopIdx: Int                  // the change's stop on the line being ridden
    var nextKeys: [String]            // the lines to change to there
    var acrossPlatform: Bool
    /// True when this offer is the route's own planned transfer station (approaching, at, or within +10 min while still on leg 0).
    var isPlanned: Bool = false

    /// "A/C at Jay St-MetroTech"
    var text: String { "\(option.legs[1].routesLabel) at \(stationName)" }

    /// One-tap button wording: `"On the A/C at W 4 St-Wash Sq"` for the planned change, `"Changed to the A/C at Jay St-MetroTech"` for an earlier one.
    var buttonLabel: String { isPlanned ? "On the \(text)" : "Changed to the \(text)" }

    static func == (a: EarlyChange, b: EarlyChange) -> Bool { a.option.id == b.option.id && a.isPlanned == b.isPlanned }
}

/// The route's own planned change on `ridingKey`, offered when the rider is approaching, at, or within +10 min of
/// the planned transfer station while still marked on leg 0 (covering zero-step standing-across transfers without
/// forcing "Not on train").
func plannedChange(for sel: PathOption, ridingKey: String, index: StationIndex) -> EarlyChange? {
    guard sel.legs.count == 2, let tr = sel.transfer, let ix = sel.legs[0].idx[ridingKey] else { return nil }
    let st = index.stationOf(sel.legs[0].to)
    return EarlyChange(option: sel, station: st, stationName: tr.station, stopIdx: ix.to, nextKeys: sel.legs[1].keys,
                       acrossPlatform: tr.acrossPlatform, isPlanned: true)
}

/// Every change the phone can proactively offer on `ridingKey`: earlier changes short of the plan (`earlierChanges`)
/// plus the route's own planned transfer (`plannedChange`).
func changeOffers(from sel: PathOption, ridingKey: String, among options: [PathOption], index: StationIndex) -> [EarlyChange] {
    var out = earlierChanges(from: sel, ridingKey: ridingKey, among: options, index: index)
    if let p = plannedChange(for: sel, ridingKey: ridingKey, index: index) { out.append(p) }
    return out
}

/// The routes that ride `ridingKey` from the same station as `sel` and change before `sel` does, to a line that reaches
/// the same destination: nearest the boarding station first, across the platform before a walk at the same station.
/// This is what the phone offers on its own (`earlyChangeOffer`); the rider's own list is `changesOnTheWay`.
func earlierChanges(from sel: PathOption, ridingKey: String, among options: [PathOption], index: StationIndex) -> [EarlyChange] {
    guard sel.legs.count == 2, let planned = sel.legs[0].idx[ridingKey]?.to else { return [] }
    return changesOnTheWay(from: sel, ridingKey: ridingKey, among: options, index: index).filter { $0.stopIdx < planned }
}

/// Every change the rider could have made off `ridingKey` on the way to `sel`'s destination: at a station short of the
/// route's own change, past it (stayed on, then changed), or at the same station onto another line; on a route with no
/// change at all, anywhere along the ride. The rider's word in the "On a train?" sheet: listed whatever the phone
/// believes about where the train is, since that belief is what the list overrides. Nearest the boarding station
/// first, across the platform before a walk at the same station; `sel` itself is not listed (its change is the plan).
func changesOnTheWay(from sel: PathOption, ridingKey: String, among options: [PathOption], index: StationIndex) -> [EarlyChange] {
    guard let first = sel.legs.first, let last = sel.legs.last else { return [] }
    let origin = index.stationOf(first.from), dest = index.stationOf(last.to)
    var out: [EarlyChange] = []
    var seen = Set<String>([sel.id])
    for p in options where p.legs.count == 2 && !seen.contains(p.id) {
        guard let ix = p.legs[0].idx[ridingKey], let tr = p.transfer,
              index.stationOf(p.legs[0].from) == origin, index.stationOf(p.legs[1].to) == dest else { continue }
        seen.insert(p.id)
        let st = index.stationOf(p.legs[0].to)
        out.append(EarlyChange(option: p, station: st, stationName: tr.station, stopIdx: ix.to, nextKeys: p.legs[1].keys, acrossPlatform: tr.acrossPlatform))
    }
    return out.sorted { $0.stopIdx != $1.stopIdx ? $0.stopIdx < $1.stopIdx : ($0.acrossPlatform && !$1.acrossPlatform) }
}

/// The rider's list of changes, in the order to show: the one the phone offers now (`offered`) first, the rest in
/// their order on the line. Nothing is dropped: the phone's reading only orders the list it may have wrong.
func changesToName(_ changes: [EarlyChange], offered: EarlyChange?) -> [EarlyChange] {
    guard let o = offered else { return changes }
    var out = changes
    if let i = out.firstIndex(of: o) {
        out.insert(out.remove(at: i), at: 0)
    } else if o.isPlanned {
        out.insert(o, at: 0)
    }
    return out
}

/// The change to offer now, on the train `c`: the latest one at a station the train has reached (by the feed, put back
/// to the platform, `leadSec` early as it pulls in — or while approaching the planned transfer stop), until `holdSec`
/// (+10 min) after it was there, time for a rider to reach for the phone once on the other train; nil before the first
/// or once all are well behind. `stopTs` keys are stop indices on the ridden line, as in `BoardingCandidate`.
func earlyChangeOffer(_ changes: [EarlyChange], train c: BoardingCandidate, now: Double, leadSec: Double = 60, holdSec: Double = 600) -> (change: EarlyChange, atTs: Double)? {
    var best: (change: EarlyChange, atTs: Double)?
    for ch in changes {
        let feedTs = c.stopTs[ch.stopIdx] ?? (ch.isPlanned && c.alightIdx == ch.stopIdx ? c.alightTs : nil)
        if let feedTs {
            let at = PlatformTiming.atPlatform(feedTs, route: c.route)
            let approaching = ch.isPlanned && c.progressIdx == ch.stopIdx
            if (now >= at - leadSec || approaching), now <= at + holdSec, at > (best?.atTs ?? -.infinity) {
                best = (ch, at)
            }
        } else if ch.isPlanned, c.progressIdx == ch.stopIdx, now > (best?.atTs ?? -.infinity) {
            best = (ch, now)
        }
    }
    return best
}

/// The latest change in `changes` that the train `c` has reached since the pull-away at `departedTs`, by the feed put back
/// to the platform moment: where a rider who says they are no longer on it most likely got off. Only changes off the
/// train's own line count (`stopIdx` is on the ridden line); nil before the first.
func changeReached(_ changes: [EarlyChange], train c: BoardingCandidate, departedTs: Double, now: Double) -> (change: EarlyChange, atTs: Double)? {
    var best: (change: EarlyChange, atTs: Double)?
    for ch in changes where ch.option.legs.first?.idx[c.key]?.to == ch.stopIdx {
        guard let feedTs = c.stopTs[ch.stopIdx] else { continue }
        let at = PlatformTiming.atPlatform(feedTs, route: c.route)
        if at > departedTs, at <= now, at > (best?.atTs ?? -.infinity) { best = (ch, at) }
    }
    return best
}

/// What "not on the train" means, said on a ride the phone believes is under way. The rider changes trains at a station
/// on the route far more often than they stay on or never left the platform (Nov 9: off the F at Jay St, waiting for the
/// C; the tap sent the route back to 4 Av-9 St, where a G leaving two stops behind was taken for the next ride and the
/// route switched to the G). So, in order:
/// - the train has reached the stop the route had them leave it at: they got off there unfelt (`unfeltAlighting`);
/// - it has reached a station where another route changes toward the destination (`changesOnTheWay`): they changed
///   there, the latest such station the train has reached;
/// - neither: the pull-away was not a train they boarded, and the leg starts over at the platform.
enum NotOnTrainReading: Equatable {
    case alighted(at: Double)
    case changed(EarlyChange, at: Double)
    case backToPlatform
}

func readNotOnTrain(train c: BoardingCandidate?, departedTs: Double?, changes: [EarlyChange], now: Double) -> NotOnTrainReading {
    guard let c = c, let dep = departedTs else { return .backToPlatform }
    if let at = unfeltAlighting(c, departedTs: dep, now: now) { return .alighted(at: at) }
    if let r = changeReached(changes, train: c, departedTs: dep, now: now) {
        return .changed(r.change, at: earlyChangeAlightTs(r.change, train: c, now: now))
    }
    return .backToPlatform
}

/// When the rider stepped off at `ch`, as the ride's record has it: the train's arrival there by the feed, put back to
/// its doors opening, plus the step across; failing a time for that stop, now.
func earlyChangeAlightTs(_ ch: EarlyChange, train c: BoardingCandidate?, now: Double) -> Double {
    let feedTs = c?.stopTs[ch.stopIdx] ?? (ch.isPlanned && c?.alightIdx == ch.stopIdx ? c?.alightTs : nil)
    guard let c = c, let feedTs else { return now }
    return min(now, PlatformTiming.doorsOpen(feedTs, route: c.route) + TransferTiming.stepAcrossSec)
}

/// Resolves the connecting train on leg 1 after the rider tapped an early or planned change override at `alightTs`:
/// inspects BOTH trains that already left the transfer platform (`trainsAhead`) AND trains standing at or pulling into
/// the platform right now (covering zero-step standing-across transfers where the next train has not departed yet).
/// Returns the best matching train to board immediately (when not `waiting`) plus all candidates to seed leg 1's log.
func connectionAfterChange(
    _ change: EarlyChange,
    alightTs: Double,
    boards: [String: LineBoard],
    schedule: ClientSchedule,
    now: Double,
    maxAgoSec: Double = 900,
    lookAheadSec: Double = 120
) -> (boarded: BoardingCandidate?, seeded: [BoardingCandidate]) {
    guard change.option.legs.count > 1 else { return (nil, []) }
    let next = change.option.legs[1]
    var boardIdx: [String: Int] = [:], alightIdx: [String: Int] = [:]
    for (k, ix) in next.idx { boardIdx[k] = ix.from; alightIdx[k] = ix.to }
    let onLegKeys = Set(next.keys)

    // 1. Trains that have already departed the transfer platform.
    var cands = trainsAhead(boards: boards, schedule: schedule, boardIdx: boardIdx, alightIdx: alightIdx,
                            onLegKeys: onLegKeys, now: now, maxAgoSec: maxAgoSec)
    var seen = Set(cands.map(\.trainId))

    // 2. Trains currently standing at or arriving at the transfer platform (zero-step standing transfer).
    for (key, bi) in boardIdx {
        guard let lb = boards[key] else { continue }
        let ai = alightIdx[key]
        for t in lb.trains where !seen.contains(t.id) {
            let standing = t.position.map { $0.status == "STOPPED_AT" && $0.stopIdx == bi } ?? false
            let pt = t.points.first(where: { $0.idx == bi })
            guard standing || (t.nextIdx == bi && pt != nil) else { continue }
            let boardTs = pt?.ts ?? now
            guard standing || (boardTs >= alightTs - TransferTiming.standingCatchSec && boardTs <= now + lookAheadSec) else { continue }
            var stopTs: [Int: Double] = [:]
            for p in t.points where p.idx > bi { stopTs[p.idx] = p.ts }
            seen.insert(t.id)
            cands.append(BoardingCandidate(
                trainId: t.id, key: key, route: t.route, boardTs: boardTs,
                alightTs: ai.flatMap { stopTs[$0] }, stopsToAlight: ai.map { $0 - bi },
                chosen: false, onLeg: onLegKeys.contains(key), boardIdx: bi, alightIdx: ai,
                stoppedAtBoardTs: standing ? now : nil, stopTs: stopTs, progressIdx: t.nextIdx,
                samePlatform: change.acrossPlatform
            ))
        }
    }

    let after = alightTs - TransferTiming.standingCatchSec
    let best = cands
        .filter { $0.stoppedAtBoardTs != nil || PlatformTiming.pullsAway($0.boardTs, route: $0.route) >= after }
        .min { a, b in
            if a.boardTs != b.boardTs { return a.boardTs < b.boardTs }
            return a.trainId < b.trainId
        }
    return (best, cands)
}
