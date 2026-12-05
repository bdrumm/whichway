import Foundation
import Observation

/// Which trips this rider makes, when and from where, and which trains they ride on them: on the phone only.
/// Suggests the likely route for the moment and the stations that look like Home and Work; gives the line
/// inference the rider's usual lines and the planner their usual routes.
@MainActor
@Observable
final class HabitStore {
    static let shared = HabitStore()
    private static let profileDefaultsKey = "personalRideProfile"
    private(set) var habits: Habits
    private(set) var routes: RouteHabits
    private(set) var profile: PersonalRideProfile
    @ObservationIgnored private let file: URL
    @ObservationIgnored private let routesFile: URL

    init() {
        let root = (try? FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask, appropriateFor: nil, create: true)) ?? FileManager.default.temporaryDirectory
        let dir = root.appendingPathComponent("WhichWay/personal", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let f = dir.appendingPathComponent("habits.json")
        habits = (try? Data(contentsOf: f)).flatMap { try? JSONDecoder().decode(Habits.self, from: $0) } ?? Habits()
        file = f
        let rf = dir.appendingPathComponent("routes.json")
        let loadedRoutes = (try? Data(contentsOf: rf)).flatMap { try? JSONDecoder().decode(RouteHabits.self, from: $0) } ?? RouteHabits()
        routes = loadedRoutes
        routesFile = rf
        if let data = UserDefaults.standard.data(forKey: Self.profileDefaultsKey),
           let decoded = try? JSONDecoder().decode(PersonalRideProfile.self, from: data),
           (!decoded.records.isEmpty || loadedRoutes.rides.isEmpty) {
            profile = decoded
        } else if !loadedRoutes.rides.isEmpty {
            let migrated = PersonalRideProfile.fromRouteHabits(loadedRoutes)
            profile = migrated
            if let data = try? JSONEncoder().encode(migrated) {
                UserDefaults.standard.set(data, forKey: Self.profileDefaultsKey)
            }
        } else {
            profile = PersonalRideProfile()
        }
    }

    private func saveProfile() {
        if let data = try? JSONEncoder().encode(profile) {
            UserDefaults.standard.set(data, forKey: Self.profileDefaultsKey)
        }
    }

    /// Context-aware corridor prior for `(origin, dest)` at `now`.
    func corridorPrior(origin: String, dest: String, now: Double) -> CorridorPrior {
        let w = HabitStore.when(now)
        return profile.corridorPrior(origin: origin, dest: dest, hour: w.hour, weekday: w.weekday, now: now)
    }

    /// Learned per-route feed-lag shrinkage offsets (seconds) for seeding `RideSession.personalRouteLagOffset`.
    var routeLagOffsets: [String: Double] {
        var out: [String: Double] = [:]
        for route in profile.routeLagOffsets.keys {
            let off = profile.routeLagOffsetSec(route: route)
            if off != 0 { out[route] = off }
        }
        return out
    }

    /// Learn corridor history, transfer walk/altitude signatures, and per-route lag residuals from a finished trip.
    func learnRideProfile(_ t: TripTimeline, transferAbsAltitudeM: Double?, routeLagObs: [(route: String, lagSec: Double)]) {
        if profile.learn(from: t, timeZone: Fmt.ny, transferAbsAltitudeM: transferAbsAltitudeM, routeLagObs: routeLagObs) {
            saveProfile()
        }
    }

    /// A finished trip's lines, where the phone settled them.
    func learnRide(_ t: TripTimeline) {
        if routes.record(t, timeZone: Fmt.ny), let d = try? JSONEncoder().encode(routes) { try? d.write(to: routesFile, options: .atomic) }
    }

    /// New York hour and weekday of a moment, as the habits keep them.
    static func when(_ ts: Double) -> (hour: Double, weekday: Int) {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = Fmt.ny
        let c = cal.dateComponents([.hour, .minute, .weekday], from: Date(timeIntervalSince1970: ts))
        return (Double(c.hour ?? 0) + Double(c.minute ?? 0) / 60, c.weekday ?? 1)
    }

    /// The rider's lines boarding at a station on a leg, heading for `dest` (`RouteHabits.linePrior`).
    func linePrior(boardingAt station: String, leg: Int, toward dest: String?, after fromKey: String? = nil, now: Double) -> LinePrior? {
        let w = HabitStore.when(now)
        return routes.linePrior(boardingAt: station, leg: leg, toward: dest, after: fromKey, hour: w.hour, weekday: w.weekday, now: now)
    }

    /// The share of the rider's trips like this one that took route `p` (`RouteHabits.routeAffinity`).
    func routeAffinity(_ p: PathOption, origin: String, dest: String, now: Double) -> Double? {
        let w = HabitStore.when(now)
        return routes.routeAffinity(p, origin: origin, dest: dest, hour: w.hour, weekday: w.weekday, now: now)
    }

    func record(origin: String, dest: String, ts: Double, lat: Double?, lon: Double?) {
        let before = habits.uses.count
        habits.record(origin: origin, dest: dest, ts: ts, lat: lat, lon: lon, timeZone: Fmt.ny)
        if habits.uses.count != before, let d = try? JSONEncoder().encode(habits) { try? d.write(to: file, options: .atomic) }
    }

    func likelyTrip(now: Double, lat: Double?, lon: Double?) -> HabitGuess? {
        let w = HabitStore.when(now)
        return habits.likelyTrip(hour: w.hour, weekday: w.weekday, lat: lat, lon: lon)
    }

    func resetRouteHabits() {
        routes = RouteHabits()
        profile = PersonalRideProfile()
        try? FileManager.default.removeItem(at: routesFile)
        UserDefaults.standard.removeObject(forKey: Self.profileDefaultsKey)
    }

    func reset() {
        habits = Habits()
        try? FileManager.default.removeItem(at: file)
        resetRouteHabits()
    }
}
