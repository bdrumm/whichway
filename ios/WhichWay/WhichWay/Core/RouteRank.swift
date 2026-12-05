import Foundation

// The order the routes are listed in, on the routes page and on the home's lanes alike (the home is a short copy of
// that list). The rider's usual way for this trip at this hour (`RouteHabits.routeAffinity`) comes first unless
// another way gets in a margin sooner that is worth breaking the habit for (`RouteRank.significantSec`); the rest
// by arrival, a train in the feeds ahead of a timetable guess, with the small habit nudge (`RouteHabits.rankNudgeSec`)
// settling near ties.

/// One route as the ranking weighs it.
struct RankedRoute: Equatable {
    var id: String
    /// The arrival of its next train in the feeds; nil while it has none.
    var arriveTs: Double?
    /// Its expected door-to-door seconds, which order the routes with no train in the feeds.
    var expectedSec: Double
    /// The share of the rider's trips like this one that took it; nil until the habits know enough.
    var affinity: Double?
    /// Structured bimodal transfer/arrival risk summary when known; nil falls back to `arriveTs`.
    var risk: TransferRiskSummary? = nil
}

enum RouteRank {
    /// The usual way is the one the rider took on at least this share of trips like this one, ahead of every other.
    static let typicalMinShare = 0.35
    /// A way that gets in at least this much sooner than the usual one goes ahead of it: a real difference, not noise
    /// in the feeds' predictions (a train or two minutes either way) that the rider would rather not chase.
    static let significantSec = 240.0
    /// Weight on upper-tail arrival spread `(Q_0.9(A) - E[A])` in risk-adjusted ranking `J(path)`.
    static let riskLambda = 0.30

    /// Risk-adjusted arrival timestamp `J(path) = E[A] + lambda * (Q_0.9(A) - E[A])`.
    /// Falls back cleanly to `arriveTs` when no `TransferRiskSummary` is attached.
    static func riskAdjustedTs(_ r: RankedRoute, lambda: Double = riskLambda) -> Double? {
        guard let base = r.arriveTs else { return nil }
        guard let risk = r.risk else { return base }
        let tail = max(0.0, risk.p90ArriveTs - risk.expectedArriveTs)
        return risk.expectedArriveTs + lambda * tail
    }

    /// Probability `P(A <= deadlineTs)` of making `deadlineTs` on route `r`; nil when no live train is in the feeds.
    static func arriveByProb(_ r: RankedRoute, deadlineTs: Double) -> Double? {
        guard let base = r.arriveTs else { return nil }
        if let risk = r.risk { return risk.arriveByProb(deadlineTs) }
        return base <= deadlineTs ? 1.0 : 0.0
    }

    /// Concise badge text for Arrive-By mode, e.g. `"Arrive by 09:00 · 90% safe"`.
    static func arriveByBadge(prob: Double, deadlineTs: Double) -> String {
        let pct = max(0, min(100, Int((prob * 100.0).rounded())))
        return "Arrive by \(Fmt.hhmm(deadlineTs)) · \(pct)% safe"
    }

    /// The rider's usual way among `routes`: the one with the largest share of their trips like this one, when that
    /// share is at least `typicalMinShare` and no other way ties it; nil when the habits do not single one out.
    static func typical(_ routes: [RankedRoute]) -> String? {
        let known = routes.compactMap { r in r.affinity.map { (id: r.id, share: $0) } }.sorted { $0.share > $1.share }
        guard let top = known.first, top.share >= typicalMinShare else { return nil }
        if known.count > 1, known[1].share >= top.share - 1e-9 { return nil }
        return top.id
    }

    /// `routes` best first:
    /// - Default (`arriveByTs == nil`): by risk-adjusted arrival `J(path) = E[A] + 0.30 * (Q_0.9(A) - E[A])` (a route
    ///   with a train in the feeds ahead of one without), each counting the habit nudge sooner, then the usual way
    ///   moved up ahead of every route that does not beat it by `significantSec`.
    /// - Arrive-by mode (`arriveByTs != nil`): maximizes `P(A <= T*)` among routes with live trains, breaking near ties
    ///   (within 1% probability) by lower risk-adjusted arrival `J(path)`.
    static func order(_ routes: [RankedRoute], arriveByTs: Double? = nil, lambda: Double = riskLambda) -> [RankedRoute] {
        func nudge(_ r: RankedRoute) -> Double { RouteHabits.rankNudgeSec(r.affinity) }
        if let deadline = arriveByTs {
            return routes.sorted { a, b in
                let na = nudge(a), nb = nudge(b)
                switch (riskAdjustedTs(a, lambda: lambda), riskAdjustedTs(b, lambda: lambda)) {
                case let (x?, y?):
                    let pa = arriveByProb(a, deadlineTs: deadline) ?? 0.0
                    let pb = arriveByProb(b, deadlineTs: deadline) ?? 0.0
                    if abs(pa - pb) > 0.01 { return pa > pb }
                    return x - na != y - nb ? x - na < y - nb : (a.expectedSec != b.expectedSec ? a.expectedSec < b.expectedSec : a.id < b.id)
                case (.some, .none): return true
                case (.none, .some): return false
                case (.none, .none): return a.expectedSec - na != b.expectedSec - nb ? a.expectedSec - na < b.expectedSec - nb : a.id < b.id
                }
            }
        }
        var list = routes.sorted { a, b in
            let na = nudge(a), nb = nudge(b)
            switch (riskAdjustedTs(a, lambda: lambda), riskAdjustedTs(b, lambda: lambda)) {
            case let (x?, y?): return x - na != y - nb ? x - na < y - nb : (a.expectedSec != b.expectedSec ? a.expectedSec < b.expectedSec : a.id < b.id)
            case (.some, .none): return true
            case (.none, .some): return false
            case (.none, .none): return a.expectedSec - na != b.expectedSec - nb ? a.expectedSec - na < b.expectedSec - nb : a.id < b.id
            }
        }
        guard let t = typical(routes), let i = list.firstIndex(where: { $0.id == t }) else { return list }
        let usual = list.remove(at: i)
        let at = list.firstIndex { !beats($0, usual, lambda: lambda) } ?? list.count
        list.insert(usual, at: min(at, i))
        return list
    }

    /// Whether `a` stays ahead of the usual way `usual`: its risk-adjusted arrival gets in `significantSec` sooner,
    /// or it has a train in the feeds and the usual way has none (a way nobody can board yet never outranks one with a
    /// train on its way).
    static func beats(_ a: RankedRoute, _ usual: RankedRoute, lambda: Double = riskLambda) -> Bool {
        switch (riskAdjustedTs(a, lambda: lambda), riskAdjustedTs(usual, lambda: lambda)) {
        case let (x?, y?): return y - x >= significantSec
        case (.some, .none): return true
        case (.none, .some): return false
        case (.none, .none): return usual.expectedSec - a.expectedSec >= significantSec
        }
    }
}

/// The routes in a fixed order (Nov 4: "keep ranking static"): ranked once (`RouteRank.order`), when the trains are in,
/// then held as the times change, so the list does not reshuffle under the rider's thumb. A route that turns up later
/// goes at the end; one that drops out leaves the others where they were. `reset` ranks afresh (another trip, the app
/// opened again).
struct SteadyOrder: Equatable {
    private(set) var ids: [String] = []
    /// Ranked with at least one train in the feeds: held from here on.
    private(set) var settled = false

    mutating func reset() { ids = []; settled = false }

    /// The order to show for `ranked` (the live ranking's ids); `hasTrains`: any route has a train in the feeds.
    @discardableResult
    mutating func update(ranked: [String], hasTrains: Bool) -> [String] {
        if !settled {
            ids = ranked
            settled = hasTrains && !ranked.isEmpty
            return ids
        }
        let now = Set(ranked)
        ids = ids.filter { now.contains($0) }
        let kept = Set(ids)
        ids += ranked.filter { !kept.contains($0) }
        return ids
    }

    /// `items` in this order (`id` names each); any not in it after, in the order given.
    func arrange<T>(_ items: [T], id: (T) -> String) -> [T] {
        let pos = Dictionary(ids.enumerated().map { ($1, $0) }, uniquingKeysWith: { a, _ in a })
        return items.enumerated().sorted { a, b in
            let pa = pos[id(a.element)] ?? ids.count + a.offset, pb = pos[id(b.element)] ?? ids.count + b.offset
            return pa != pb ? pa < pb : a.offset < b.offset
        }.map(\.element)
    }
}
