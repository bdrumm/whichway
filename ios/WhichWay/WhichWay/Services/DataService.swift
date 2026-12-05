import Foundation
import Observation

struct StopSpan: Equatable {
    var from: Int
    var to: Int
}

/// One leg of the Go tab's selected route, for the Line tab: its line keys, where it boards and alights on each,
/// and the train the itinerary takes on it when the feeds have one.
struct FocusLeg: Equatable {
    var key: String                  // the line shown for this leg (the train's, else the leg's primary line)
    var keys: [String]               // every line the leg can use
    var idx: [String: StopSpan]      // board and alight stop index per line key
    var trainId: String?             // LiveTrain.id
    var walkSec: Double = 0          // walk before boarding this leg (0 for the first)
}

/// The Go tab's selected route: the train it boards (the Line tab follows it) and its legs.
struct TrainFocus: Equatable {
    var key: String        // line key of the boarding train's board, else the first leg's line
    var trainId: String    // LiveTrain.id, empty when no train is in the feeds yet
    var tripId: String
    var legs: [FocusLeg] = []
}

/// Optional engine endpoint URLs published inside client_schedule.json (when backed by the Cloudflare engine).
private struct ScheduleEndpoints: Decodable {
    var apiBase: String?
    var assessedAlertsUrl: String?
    enum CodingKeys: String, CodingKey {
        case apiBase = "api_base"
        case assessedAlertsUrl = "assessed_alerts_url"
    }
}

/// Loads the published data (client schedule, timetable extract, hold log, segment run times, per-line deviation
/// grids) from the site and polls the MTA GTFS-Realtime feeds the visible screens need, every `pollSec` seconds.
@MainActor
@Observable
final class DataService {
    static let publishedBase = "https://bdrumm.github.io/whichway/data/"
    /// The same files straight from the gh-pages branch, which the pipeline writes: the data when the Pages site
    /// is down or pointed at the wrong branch (Oct 9-10 2026, every phone "offline" for a day).
    static let rawBase = "https://raw.githubusercontent.com/bdrumm/whichway/gh-pages/data/"
    /// Where the published data lives, in the order to try: the site, the branch behind it, and where the site
    /// lived before the repository was renamed from Test-22222222 on Oct 7 2026 (GitHub Pages does not redirect a
    /// renamed project site). A failure at one is retried on the others, and the session stays where it found the
    /// data. The last one keys the disk cache, so the order's tail must not change.
    static let publishedBases = [publishedBase, rawBase, "https://bdrumm.github.io/Test-22222222/data/"]
    /// The disk cache is keyed by the base; the published bases share one key, so the rename keeps the cached copy.
    static func cacheKey(_ base: String) -> String {
        var b = base.trimmingCharacters(in: .whitespacesAndNewlines)
        if !b.hasSuffix("/") { b += "/" }
        return publishedBases.contains(b) ? publishedBases[publishedBases.count - 1] : base
    }
    static let localBase = "http://localhost:8000/data/"
    /// The Debug build can point at a local server through Config/Local.xcconfig (WHICHWAY_BASE_URL, carried
    /// into the generated Info.plist); otherwise the published site. A localhost address only means something
    /// on the Simulator: on a phone it would be the phone itself, so the phone falls back to the published site.
    static let defaultBase: String = {
        if let s = Bundle.main.object(forInfoDictionaryKey: "WhichWayBaseURL") as? String, s.hasPrefix("http") {
            #if targetEnvironment(simulator)
            return s
            #else
            let host = URL(string: s)?.host?.lowercased() ?? ""
            if host != "localhost" && host != "127.0.0.1" && host != "::1" { return s }
            #endif
        }
        return publishedBase
    }()

    private(set) var baseURL: String
    private(set) var pollSec: Double

    private(set) var schedule: ClientSchedule?
    private(set) var lineSched: [String: [LineSchedEntry]] = [:]
    private(set) var holds: HoldsSummary?
    private(set) var segments: SegmentsSummary?
    private(set) var deviations: [String: LineDeviation] = [:]
    private(set) var index: StationIndex?
    private(set) var feeds: [String: RTFeed] = [:]
    private(set) var boards: [String: LineBoard] = [:]
    /// Stop coordinates and tracks (data/client_geometry.json), fetched the first time a map is shown.
    private(set) var geometry: ClientGeometry?
    @ObservationIgnored private var geometryRequested = false
    /// The prediction engine's tables (data/client_model.json); nil means physical priors.
    private(set) var model: ClientModel?
    /// The delay-alert lifecycle model (delay_model.json): how long alerts stay posted and when they go stale.
    private(set) var delayModel: DelayModel?
    /// Per line key, the engine's projections per scenario ("baseline" always; the hold scenarios when a train is held).
    private(set) var predictions: [String: [String: LinePrediction]] = [:]
    /// Boards whose points are the engine's ETAs for the chosen scenario (the planner and diagrams read these).
    private(set) var predictedBoards: [String: LineBoard] = [:]
    /// The engine's forecast for the selected route's lines as it stood at the last poll with signal: what the route
    /// is shown from while the phone is offline, each train at the time it was predicted, so the countdown runs on
    /// instead of the engine re-projecting a stale feed or the planner falling back to the timetable (Oct 13: offline,
    /// "the schedule skips to a different time"). Per line, each board as of its own last poll with signal: a line's
    /// forecast is kept once the route has left its station behind (the forecast taken at each station departed from
    /// lasts the trip), and it is saved, so the app relaunched underground runs on it rather than on the timetable.
    @ObservationIgnored private var lastGoodPredicted: [String: LineBoard] = [:]
    /// A kept forecast older than this is no use to a ride.
    static let keptForecastMaxAgeSec = 2 * 3600.0
    /// When that forecast was made.
    private(set) var lastGoodPredictedTs: Double?
    /// The last poll fetched a train feed. Not `offline`, which a data file fetched while the feeds time out also
    /// clears (a patchy connection); the forecast is kept only from a feed fetched just now (Oct 13, the Simulator: a
    /// table fetched mid-outage cleared `offline` and the kept forecast was replaced by the stale feed re-projected).
    private var feedsLive = true
    /// A train feed has been fetched since launch: before then the boards come from the snapshots on disk, which must
    /// not replace the forecast saved with signal.
    @ObservationIgnored private var feedFetched = false
    /// The lines whose forecast is kept: every line of every route the Go tab offers to the destination (the selected
    /// one's and its alternatives': when a train leaves the planner may hand over to another route, and offline that one
    /// must run on the same forecast, not on a stale feed re-projected: Oct 13, a hand-over to the C showed "a hold
    /// ahead, +7 min" the moment the phone went offline).
    private var keptKeys: Set<String> {
        (wantedBy["planner"] ?? []).union(wantedBy["trip"] ?? []).union((focusOption?.legs ?? []).flatMap { $0.keys })
    }
    /// Offline, and the route is shown from the forecast made at the last poll with signal.
    var showingLastForecast: Bool { !feedsLive && !lastGoodPredicted.isEmpty && !keptKeys.isDisjoint(with: lastGoodPredicted.keys) }
    /// baseline | hold_persists | clears_now
    private(set) var scenario: String = "baseline"
    /// Newest feed timestamp seen; polls are aligned to the feeds' 30-second publication.
    private(set) var lastFeedTs: Double = 0
    private(set) var nextPollSec: Double = 30
    var anyHeld: Bool { predictions.values.contains { $0["hold_persists"] != nil } }
    private(set) var alerts: [RouteAlert] = []
    /// Per route, the median lateness and the held count of its started trains at each poll, kept three hours: the
    /// trajectory behind a delay alert's phase (its peak, its recovery) as far as the phone has seen it.
    private(set) var latenessHistory: [String: [LatenessSample]] = [:]
    /// The server's reading of each live delay alert (alerts.json), by the MTA's alert id.
    private(set) var publishedAssessments: [String: PublishedAssessment] = [:]
    /// Engine API origin and assessed alerts URL declared explicitly in client_schedule.json (when present).
    private(set) var engineApiBase: URL?
    private(set) var assessedAlertsURL: URL?
    private(set) var lastUpdate: Date?
    private(set) var lastError: String?
    private(set) var loading = false
    /// Bumps when the schedule, the hold log, the segment stats or a deviation grid (re)load.
    private(set) var staticVersion = 0
    /// Bumps after every feed poll.
    private(set) var tick = 0
    /// Line keys ("F_N") the visible screens need boards for.
    private(set) var wanted: Set<String> = []
    /// True after a fetch failed and the copy on disk was used instead; cleared by the next successful fetch.
    private(set) var offline = false
    /// The last time a feed came from the network (older data is the copy on disk).
    private(set) var lastFeedFetch: Date?
    /// The train the Go tab's selected itinerary boards; the Route tab follows it.
    var focus: TrainFocus?
    /// The Go tab's selected route itself, for the Route tab's map (set with `focus`, nil without a route).
    @ObservationIgnored var focusOption: PathOption?
    /// The last successful fetch of every file, so the app keeps working without signal.
    @ObservationIgnored private var cache: DiskCache

    @ObservationIgnored private var wantedBy: [String: Set<String>] = [:]
    @ObservationIgnored private var demoOffset: Double? = nil
    @ObservationIgnored private var pollTask: Task<Void, Never>? = nil
    @ObservationIgnored private var deviationRequested: Set<String> = []
    @ObservationIgnored private var pollCount = 0
    @ObservationIgnored private var staleRuns = 0
    @ObservationIgnored private var lastStaticLoad: Date? = nil
    @ObservationIgnored private var lastStaticAttempt: Date? = nil
    @ObservationIgnored private var staticLoading = false
    static let feedPeriodSec = 30.0
    static let staticRefreshIntervalSec: Double = 6 * 3600
    static let staticRetryMinIntervalSec: Double = 5 * 60

    init() {
        let base = UserDefaults.standard.string(forKey: "baseURL") ?? DataService.defaultBase
        baseURL = base
        let p = UserDefaults.standard.double(forKey: "pollSec")
        pollSec = p >= 10 ? p : 30
        cache = DiskCache(baseURL: DataService.cacheKey(base))
    }

    var cacheSummary: String {
        let kb = cache.sizeBytes / 1024
        let when = cache.date("client_schedule.json").map { Fmt.hhmm($0.timeIntervalSince1970) } ?? "–"
        return "\(kb) KB · schedule fetched \(when)"
    }

    func clearCache() { cache.clear() }

    /// True when the schedule pins the clock (the synthetic preview's demo_now).
    var isDemo: Bool { demoOffset != nil }

    /// Wall clock, shifted to the schedule's demo clock when it has one.
    var now: Double { Date().timeIntervalSince1970 + (demoOffset ?? 0) }

    /// Hosts that serve static data or read-only engine APIs and never accept local `/api/telemetry` POSTs.
    static func isStaticDataHost(_ host: String) -> Bool {
        let h = host.lowercased()
        return h == "github.io" || h.hasSuffix(".github.io")
            || h == "githubusercontent.com" || h.hasSuffix(".githubusercontent.com")
            || h == "data.trywhichway.com" || h == "trywhichway.com"
            || h == "api.trywhichway.com" || h.hasSuffix(".workers.dev")
    }

    /// The New York service date (rolls over at 03:00 America/New_York, matching the timetable export).
    static func serviceDateString(at epochSec: Double) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(identifier: "America/New_York") ?? TimeZone(secondsFromGMT: -5 * 3600)!
        let c = cal.dateComponents([.year, .month, .day], from: Date(timeIntervalSince1970: epochSec - 3 * 3600))
        return String(format: "%04d-%02d-%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0)
    }

    /// The local server behind the data (its /api/telemetry), when baseURL points at `mta-insights serve`.
    /// Static domains (GitHub Pages, raw.githubusercontent.com, data.trywhichway.com) and engine-backed static
    /// sites (which publish `api_base` in client_schedule.json) do not accept telemetry POSTs, so this is nil there.
    var apiBase: URL? {
        var base = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if !base.hasSuffix("/") { base += "/" }
        guard let u = URL(string: base), let host = u.host?.lowercased() else { return nil }
        if DataService.isStaticDataHost(host) { return nil }
        let isLocal = u.scheme?.lowercased() == "http" || host == "localhost" || host == "127.0.0.1" || host == "::1" || host.hasSuffix(".local")
        if !isLocal && engineApiBase != nil { return nil }
        if base.hasSuffix("/data/") { base.removeLast("data/".count) }
        return URL(string: base)
    }

    private func applyScheduleEndpoints(from data: Data) {
        let ep = try? JSONDecoder().decode(ScheduleEndpoints.self, from: data)
        let api = ep?.apiBase.flatMap { s -> URL? in
            let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { return nil }
            return URL(string: trimmed.hasSuffix("/") ? trimmed : trimmed + "/")
        }
        engineApiBase = api
        if let raw = ep?.assessedAlertsUrl?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty, let u = URL(string: raw) {
            assessedAlertsURL = u
        } else if let api = api {
            assessedAlertsURL = api.appendingPathComponent("data/alerts.json")
        } else {
            assessedAlertsURL = nil
        }
    }

    func url(_ path: String) -> URL? {
        if path.hasPrefix("http://") || path.hasPrefix("https://") { return URL(string: path) }
        var base = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if !base.hasSuffix("/") { base += "/" }
        return URL(string: base + path)
    }

    /// Raw bytes from the network (trying fallback published bases when applicable) without touching DiskCache.
    private func fetchNetwork(_ path: String) async throws -> (data: Data, movedBase: String?) {
        guard let u = url(path) else { throw URLError(.badURL) }
        var req = URLRequest(url: u)
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.timeoutInterval = 25
        do {
            let (data, resp) = try await URLSession.shared.data(for: req)
            if let http = resp as? HTTPURLResponse, http.statusCode >= 400 {
                if let moved = await fetchMovedNetwork(path) { return moved }
                throw URLError(.badServerResponse)
            }
            return (data, nil)
        } catch {
            // the site unreachable: the branch behind it may still answer (a service problem, not the signal)
            if (error as? URLError)?.code != .badServerResponse, let moved = await fetchMovedNetwork(path) { return moved }
            throw error
        }
    }

    /// The copy of a published table built into the app (Resources/Seed, refreshed with `make ios-seed`): a first
    /// launch with no data service at all still gets the timetable, the lines, the model, the holds, the segments
    /// and the geometry. Feeds and per-line histories are not seeded.
    static func seed(_ path: String) -> Data? {
        guard !path.contains("/"), path.hasSuffix(".json"), let u = Bundle.main.url(forResource: String(path.dropLast(5)), withExtension: "json") else { return nil }
        return try? Data(contentsOf: u)
    }

    /// The source failed: try where else the published data lives without writing unvalidated bytes to DiskCache.
    private func fetchMovedNetwork(_ path: String) async -> (data: Data, movedBase: String?)? {
        var base = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if !base.hasSuffix("/") { base += "/" }
        guard DataService.publishedBases.contains(base), !path.hasPrefix("http") else { return nil }
        for other in DataService.publishedBases where other != base {
            guard let u = URL(string: other + path) else { continue }
            var req = URLRequest(url: u)
            req.cachePolicy = .reloadIgnoringLocalCacheData
            req.timeoutInterval = 25
            guard let (data, resp) = try? await URLSession.shared.data(for: req),
                  let http = resp as? HTTPURLResponse, http.statusCode < 400 else { continue }
            return (data, other)
        }
        return nil
    }

    /// Fetches and decodes JSON **before** persisting raw bytes to DiskCache, so captive-portal HTML or truncated
    /// responses never overwrite valid cached tables; falls back to DiskCache or bundled Seed on failure.
    private func fetchDecoded<T: Decodable>(_ type: T.Type, _ path: String) async throws -> (value: T, data: Data, fromNetwork: Bool) {
        do {
            let res = try await fetchNetwork(path)
            let decoded = try JSONDecoder().decode(T.self, from: res.data)
            if let moved = res.movedBase { baseURL = moved }
            cache.write(path, res.data)
            offline = false
            return (decoded, res.data, true)
        } catch {
            if let cached = cache.read(path), let decoded = try? JSONDecoder().decode(T.self, from: cached) {
                offline = true
                return (decoded, cached, false)
            }
            if let seeded = DataService.seed(path), let decoded = try? JSONDecoder().decode(T.self, from: seeded) {
                offline = true
                return (decoded, seeded, false)
            }
            throw error
        }
    }

    private func fetchJSON<T: Decodable>(_ type: T.Type, _ path: String) async throws -> T {
        try await fetchDecoded(type, path).value
    }

    // MARK: - static data

    /// The tables as last fetched (else as built into the app), decoded at once. Opened for the first time at the
    /// station with weak signal (Oct 21), the app waited on six fetches of up to 25 s each before it had a route to
    /// pick, a station map to start the route by, or a first feed poll for the countdown. The fetch that follows
    /// replaces them.
    private func loadStaticFromDisk() {
        func local<T: Decodable>(_ type: T.Type, _ path: String) -> T? {
            guard let d = cache.read(path) ?? DataService.seed(path) else { return nil }
            return try? JSONDecoder().decode(T.self, from: d)
        }
        guard schedule == nil,
              let schedData = cache.read("client_schedule.json") ?? DataService.seed("client_schedule.json"),
              let sched = try? JSONDecoder().decode(ClientSchedule.self, from: schedData) else { return }
        schedule = sched
        index = StationIndex(schedule: sched)
        demoOffset = sched.demoNow.map { $0 - Date().timeIntervalSince1970 }
        applyScheduleEndpoints(from: schedData)
        if let lines = local(ClientLines.self, "client_lines.json")?.lines { lineSched = lines }
        if let h = local(HoldsSummary.self, "holds.json") { holds = h }
        if let s = local(SegmentsSummary.self, "segments.json") { segments = s }
        if let m = local(ClientModel.self, "client_model.json") { model = m }
        if let dm = local(DelayModel.self, "delay_model.json") { delayModel = dm }
        if geometry == nil { geometry = local(ClientGeometry.self, "client_geometry.json") }
        staticVersion += 1
    }

    /// True when static tables should be refreshed: across a 3 AM NY service-date rollover or after 6 hours.
    private var needsStaticRefresh: Bool {
        guard !isDemo, !staticLoading else { return false }
        guard let sched = schedule else { return true }
        let nowDate = Date()
        let rolledOver = sched.serviceDate.map { !$0.isEmpty && $0 != DataService.serviceDateString(at: now) } ?? false
        let staleByAge = lastStaticLoad.map { nowDate.timeIntervalSince($0) >= DataService.staticRefreshIntervalSec } ?? true
        guard rolledOver || staleByAge else { return false }
        if let attempt = lastStaticAttempt, nowDate.timeIntervalSince(attempt) < DataService.staticRetryMinIntervalSec {
            return false
        }
        return true
    }

    func loadStatic() async {
        guard !staticLoading else { return }
        staticLoading = true
        lastStaticAttempt = Date()
        loading = true
        defer { loading = false; staticLoading = false }
        do {
            let res = try await fetchDecoded(ClientSchedule.self, "client_schedule.json")
            schedule = res.value
            index = StationIndex(schedule: res.value)
            demoOffset = res.value.demoNow.map { $0 - Date().timeIntervalSince1970 }
            applyScheduleEndpoints(from: res.data)
            if res.fromNetwork { lastStaticLoad = Date() }
            lastError = nil
        } catch {
            lastError = "Could not load the schedule from \(baseURL): \(error.localizedDescription)"
            return
        }
        // Keep existing valid cached tables if any secondary fetch/decode fails transiently.
        if let cl = try? await fetchJSON(ClientLines.self, "client_lines.json") { lineSched = cl.lines }
        if let h = try? await fetchJSON(HoldsSummary.self, "holds.json") { holds = h }
        if let s = try? await fetchJSON(SegmentsSummary.self, "segments.json") { segments = s }
        if let m = try? await fetchJSON(ClientModel.self, "client_model.json") { model = m }
        if let dm = try? await fetchJSON(DelayModel.self, "delay_model.json") { delayModel = dm }
        deviationRequested = []
        for k in wanted { requestDeviation(k) }
        staticVersion += 1
        rebuildBoards()
    }

    func requestGeometry() {
        if geometryRequested { return }
        geometryRequested = true
        // the copy kept on the phone at once (the auto-start at the station needs it), the fresh one when it comes
        if geometry == nil, let d = cache.read("client_geometry.json") ?? DataService.seed("client_geometry.json"),
           let g = try? JSONDecoder().decode(ClientGeometry.self, from: d) {
            geometry = g
            staticVersion += 1
        }
        Task { [weak self] in
            guard let self = self else { return }
            if let g = try? await self.fetchJSON(ClientGeometry.self, "client_geometry.json") { self.geometry = g; self.staticVersion += 1 }
            else { self.geometryRequested = false }
        }
    }

    /// The deviation grid of one line (typical time lost per stop by hour), fetched once per line on demand.
    func requestDeviation(_ key: String) {
        if deviationRequested.contains(key) { return }
        deviationRequested.insert(key)
        Task { [weak self] in
            guard let self = self else { return }
            if let h = try? await self.fetchJSON(LineHistory.self, "lines/\(key).json"), let d = h.deviation {
                self.deviations[key] = d
                self.staticVersion += 1
            }
        }
    }

    // MARK: - polling

    func setScenario(_ s: String) {
        guard s != scenario else { return }
        scenario = s
        rebuildPredicted()
    }

    /// The MTA republishes each feed about every 30 s: the next poll is due just after the next publication
    /// (never sooner than 4 s, never later than the configured interval); a poll that returned the previous
    /// timestamp looks again after 5 s a few times.
    func nextDelay() -> Double {
        let interval = max(10, pollSec)
        if lastFeedTs == 0 || isDemo || Date().timeIntervalSince1970 - lastFeedTs > 120 { return interval }
        if staleRuns > 0 && staleRuns <= 4 { return 5 }
        let due = lastFeedTs + DataService.feedPeriodSec + 1.5 - Date().timeIntervalSince1970
        return max(4, min(interval, due))
    }

    func start() {
        if pollTask != nil { return }
        pollTask = Task { [weak self] in
            guard let self = self else { return }
            // the tables kept on the phone first, so the routes and the first poll do not wait on the network; the
            // fresh ones are fetched alongside
            self.loadStaticFromDisk()
            if self.schedule != nil { Task { await self.loadStatic() } }
            while !Task.isCancelled {
                if self.schedule == nil || self.needsStaticRefresh { await self.loadStatic() }
                if self.schedule != nil { await self.poll() }
                let secs = self.schedule == nil ? 15 : self.nextDelay()
                self.nextPollSec = secs
                try? await Task.sleep(nanoseconds: UInt64(secs * 1_000_000_000))
            }
        }
    }

    /// Coming back to the foreground: refresh stale/rolled-over static tables, and poll at once when the last poll is older than half a feed period.
    func refreshIfStale() {
        if needsStaticRefresh { Task { await loadStatic() } }
        guard schedule != nil else { return }
        if let t = lastUpdate, Date().timeIntervalSince(t) < DataService.feedPeriodSec / 2 { return }
        Task { await poll() }
    }

    func stop() {
        pollTask?.cancel()
        pollTask = nil
    }

    /// Change the data source or the interval, persist both and reload.
    func configure(baseURL: String, pollSec: Double) {
        self.baseURL = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        self.pollSec = max(10, pollSec)
        UserDefaults.standard.set(self.baseURL, forKey: "baseURL")
        UserDefaults.standard.set(self.pollSec, forKey: "pollSec")
        cache = DiskCache(baseURL: DataService.cacheKey(self.baseURL))
        restart()
    }

    /// Drop everything and reload (the base URL or the interval changed).
    func restart() {
        stop()
        feeds = [:]
        boards = [:]
        lastFeedTs = 0
        staleRuns = 0
        predictions = [:]
        predictedBoards = [:]
        alerts = []
        lastUpdate = nil
        lastError = nil
        VehicleHistory.shared.reset()
        schedule = nil
        lineSched = [:]
        holds = nil
        segments = nil
        deviations = [:]
        deviationRequested = []
        model = nil
        delayModel = nil
        engineApiBase = nil
        assessedAlertsURL = nil
        lastStaticLoad = nil
        lastStaticAttempt = nil
        index = nil
        start()
    }

    /// A screen declares the line keys it shows; boards are rebuilt from the cached feeds at once and any feed not
    /// fetched yet is polled immediately.
    func setWanted(_ keys: Set<String>, for screen: String) {
        wantedBy[screen] = keys
        var all = Set<String>()
        for s in wantedBy.values { all.formUnion(s) }
        if all == wanted { return }
        wanted = all
        for k in all { requestDeviation(k) }
        rebuildBoards()
        if !missingFeeds().isEmpty { Task { await poll() } }
    }

    func neededFeedKeys() -> Set<String> {
        guard let s = schedule else { return [] }
        if wanted.isEmpty { return Set(s.targetFeeds) }
        var out = Set<String>()
        for k in wanted {
            let route = String(k.split(separator: "_").first ?? "")
            if let f = s.routeFeeds[route] { out.insert(f) }
        }
        return out
    }

    private func missingFeeds() -> Set<String> { neededFeedKeys().filter { feeds[$0] == nil } }

    /// Debug builds: every feed fetch fails as it would without signal, to check what the app shows offline.
    static let simulateOfflineKey = "simulateOffline"
    var simulateOffline: Bool {
        #if DEBUG
        return UserDefaults.standard.bool(forKey: DataService.simulateOfflineKey)
        #else
        return false
        #endif
    }

    func poll() async {
        guard let sched = schedule else { return }
        let noSignal = simulateOffline
        var jobs: [(String, URL)] = []
        for k in neededFeedKeys() {
            if let p = sched.feeds[k], let u = url(p) { jobs.append((k, u)) }
        }
        var got: [String: RTFeed] = [:]
        var errs: [String] = []
        var fetched = 0
        let cache = self.cache
        await withTaskGroup(of: (String, RTFeed?, Data?, String?).self) { group in
            for (k, u) in jobs {
                group.addTask {
                    if noSignal { return (k, nil, nil, "\(k): no signal (simulated)") }
                    do {
                        var req = URLRequest(url: u)
                        req.cachePolicy = .reloadIgnoringLocalCacheData
                        req.timeoutInterval = 20
                        let (data, resp) = try await URLSession.shared.data(for: req)
                        if let http = resp as? HTTPURLResponse, http.statusCode >= 400 { return (k, nil, nil, "\(k): HTTP \(http.statusCode)") }
                        return (k, try GTFSRealtime.parse(data), data, nil)
                    } catch {
                        return (k, nil, nil, "\(k): \(error.localizedDescription)")
                    }
                }
            }
            for await (k, feed, data, err) in group {
                if let feed = feed, let data = data { got[k] = feed; fetched += 1; cache.write("feed/\(k)", data) }
                if let err = err { errs.append(err) }
            }
        }
        // without signal: the last snapshot on disk for any feed never fetched in this run, so the boards still
        // show the trains where they were last seen
        for (k, _) in jobs where got[k] == nil && feeds[k] == nil {
            if let data = cache.read("feed/\(k)"), let f = try? GTFSRealtime.parse(data) { got[k] = f }
        }
        if fetched > 0 { lastFeedFetch = Date(); offline = false; feedsLive = true; feedFetched = true } else if !jobs.isEmpty {
            offline = true
            feedsLive = false
            if lastFeedFetch == nil { lastFeedFetch = jobs.compactMap { cache.date("feed/\($0.0)") }.max() }
        }
        for (k, f) in got { feeds[k] = f }
        let maxTs = got.values.compactMap { $0.timestamp }.max() ?? 0
        if maxTs > 0 {
            staleRuns = maxTs <= lastFeedTs ? staleRuns + 1 : 0
            lastFeedTs = max(lastFeedTs, maxTs)
        }
        pollCount += 1
        if pollCount % 4 == 1, let au = sched.alertsUrl, let u = url(au) {
            if let (data, resp) = try? await URLSession.shared.data(from: u),
               (resp as? HTTPURLResponse).map({ $0.statusCode < 400 }) ?? true,
               (try? JSONSerialization.jsonObject(with: data)) != nil {
                alerts = Alerts.parse(data, now: now)
                cache.write("alerts", data)
            } else if alerts.isEmpty, let d = cache.read("alerts") {
                alerts = Alerts.parse(d, now: now)
            }
            // the server's reading of the live delay alerts, from the store's whole trajectory since each was posted
            let assessedPath = assessedAlertsURL?.absoluteString ?? "alerts.json"
            if let f = try? await fetchJSON(PublishedAlerts.self, assessedPath) {
                let iso = ISO8601DateFormatter()
                iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
                let plain = ISO8601DateFormatter()
                let gen = f.generatedAt.flatMap { iso.date(from: $0) ?? plain.date(from: $0) }?.timeIntervalSince1970 ?? 0
                var m: [String: PublishedAssessment] = [:]
                for e in f.alerts { if var x = e.assessment { x.generatedAt = gen; m[e.alertId] = x } }
                publishedAssessments = m
            }
        }
        rebuildBoards()
        lastUpdate = Date()
        if offline {
            let seen = lastFeedFetch.map { Fmt.hhmm($0.timeIntervalSince1970) } ?? "earlier"
            lastError = showingLastForecast
                ? "No signal · your route runs on the forecast made at \(lastGoodPredictedTs.map { Fmt.hhmm($0) } ?? seen) with the last live feed; other lines on trains as last seen."
                : "No signal · trains as last seen \(seen); times come from the timetable and the saved tables."
        } else {
            lastError = errs.isEmpty ? nil : errs.joined(separator: " · ")
        }
        tick += 1
    }

    func rebuildBoards() {
        guard let sched = schedule else { return }
        let t = now
        var out: [String: LineBoard] = [:]
        for k in wanted {
            if let b = lineBoard(schedule: sched, lineSched: lineSched[k] ?? [], feeds: feeds, key: k, now: t) { out[k] = b }
        }
        boards = out
        // the lines' lateness at this poll, for the delay alerts' trajectories: the extra wait the trains make (their gap
        // over the scheduled headway) where the board can tell, as the delay model is calibrated on
        var perRoute: [String: (lates: [Double], held: Int)] = [:]
        for b in out.values {
            var e = perRoute[b.route] ?? ([], 0)
            let started = b.trains.filter { $0.started }
            let gaps = started.compactMap { $0.practicalLatenessSec }
            e.lates += gaps.count >= 2 ? gaps : started.compactMap { $0.effectiveLatenessSec }
            e.held += b.nHolding + b.nStalled
            perRoute[b.route] = e
        }
        for (r, e) in perRoute where e.lates.count >= 2 {
            var h = latenessHistory[r] ?? []
            if let last = h.last, t - last.ts < 25 { continue }
            h.append(LatenessSample(ts: t, latenessSec: e.lates.sorted()[e.lates.count / 2], held: e.held))
            latenessHistory[r] = h.filter { t - $0.ts <= 3 * 3600 }
        }
        var preds: [String: [String: LinePrediction]] = [:]
        for (k, b) in out { if let line = sched.lines[k] { preds[k] = Predictor.predictBoard(b, line: line, model: model, now: t) } }
        predictions = preds
        rebuildPredicted()
    }

    /// Replace each train's points with the engine's ETAs for the current scenario, keeping the feed's own.
    func rebuildPredicted() {
        var p = predictedBoards(for: scenario)
        let keep = keptKeys
        if !feedsLive {
            // without signal the route's lines keep the forecast made with the last live feed, trains at their predicted times
            if lastGoodPredicted.isEmpty { loadKeptForecast() }
            for (k, b) in lastGoodPredicted where keep.contains(k) { p[k] = b }
        } else if feedFetched, !keep.isEmpty {
            // with signal: this forecast is the one to keep (the baseline's, the scenario a rider acts on), line by line;
            // lines no longer in view (a station the route has left) keep theirs until they are too old to matter
            let base = scenario == "baseline" ? p : predictedBoards(for: "baseline")
            for (k, b) in base where keep.contains(k) { lastGoodPredicted[k] = b }
            let t = now
            lastGoodPredicted = lastGoodPredicted.filter { t - $0.value.now <= DataService.keptForecastMaxAgeSec }
            lastGoodPredictedTs = t
            saveKeptForecast()
        }
        predictedBoards = p
    }

    private func saveKeptForecast() {
        let e = JSONEncoder()
        e.nonConformingFloatEncodingStrategy = .convertToString(positiveInfinity: "inf", negativeInfinity: "-inf", nan: "nan")
        if let d = try? e.encode(lastGoodPredicted) { cache.write("forecast/kept", d) }
    }

    /// The forecast saved before the app was last stopped (relaunched without signal, it is all there is).
    private func loadKeptForecast() {
        let dec = JSONDecoder()
        dec.nonConformingFloatDecodingStrategy = .convertFromString(positiveInfinity: "inf", negativeInfinity: "-inf", nan: "nan")
        guard let d = cache.read("forecast/kept"), let kept = try? dec.decode([String: LineBoard].self, from: d) else { return }
        let t = now
        lastGoodPredicted = kept.filter { t - $0.value.now <= DataService.keptForecastMaxAgeSec }
        lastGoodPredictedTs = lastGoodPredicted.values.map(\.now).max()
    }

    /// The boards under one assumption about a held train (baseline | hold_persists | clears_now).
    func predictedBoards(for scenario: String) -> [String: LineBoard] {
        var out: [String: LineBoard] = [:]
        for (k, b) in boards {
            guard let sc = predictions[k], let lp = sc[scenario] ?? sc["baseline"] else { out[k] = b; continue }
            var nb = b
            nb.trains = b.trains.map { t in
                guard let p = lp.train(t.tripId), !p.points.isEmpty else { return t }
                var nt = t
                nt.feedPoints = t.points
                nt.points = p.points.map { TrainPoint(idx: $0.idx, ts: $0.etaTs) }
                nt.pred = p
                return nt
            }
            out[k] = nb
        }
        return out
    }

    /// The delay model's reading of a live unplanned delay alert, with everything the phone has: the boards of its
    /// lines, the lateness seen on them while open, the schedule's station names, and the server's reading when fresh.
    func assess(_ a: RouteAlert) -> DelayAssessment? {
        guard let m = delayModel, a.kind == "delay", (a.type ?? "").lowercased().contains("delay") else { return nil }
        let bs = boards.values.filter { a.routes.contains($0.route) }
        let hist = a.routes.flatMap { latenessHistory[$0] ?? [] }.sorted { $0.ts < $1.ts }
        let pid = String(a.id.split(separator: "#").first ?? Substring(a.id))
        return m.assess(a, now: now, boards: bs, lines: schedule?.lines ?? [:], history: hist, published: publishedAssessments[pid])
    }

    /// Alerts in the order a rider should read them: the model's phase first (in effect, starting, waning, no sign,
    /// stale), the later trains first within a phase, then planned work and notices.
    func rankedAlerts(routes: [String]) -> [(alert: RouteAlert, assessment: DelayAssessment?)] {
        alertsFor(routes: routes).map { ($0, assess($0)) }.sorted { x, y in
            let px = x.1?.priority ?? (x.0.kind == "delay" ? 5 : (x.0.kind == "planned" ? 6 : 7))
            let py = y.1?.priority ?? (y.0.kind == "delay" ? 5 : (y.0.kind == "planned" ? 6 : 7))
            if px != py { return px < py }
            return (x.1?.excessSec ?? 0) > (y.1?.excessSec ?? 0)
        }
    }

    func alertsFor(routes: [String]) -> [RouteAlert] {
        alerts.filter { a in a.routes.contains(where: { routes.contains($0) }) }
    }

    /// Alerts that touch the selected route directly: anything naming one of its stations (entrance and
    /// elevator notices, skipped stops, station closures), and line-wide delays on its lines. Each comes with the
    /// station it names on the route, when it does.
    func alertsAffecting(legs: [FocusLeg], schedule: ClientSchedule) -> [(alert: RouteAlert, station: String?)] {
        var routes = Set<String>()
        var stationName: [String: String] = [:]      // platform id and its parent station id -> name
        for leg in legs {
            routes.insert(String(leg.key.split(separator: "_").first ?? ""))
            guard let line = schedule.lines[leg.key], let span = leg.idx[leg.key] else { continue }
            let lo = max(0, min(span.from, span.to)), hi = min(line.stops.count - 1, max(span.from, span.to))
            guard lo <= hi else { continue }
            for i in lo...hi {
                let sid = line.stops[i], name = i < line.names.count ? line.names[i] : sid
                stationName[sid] = name
                stationName[String(sid.dropLast())] = name
            }
        }
        var out: [(RouteAlert, String?)] = []
        for a in alerts {
            if let hit = a.stops.first(where: { stationName[$0] != nil }) {
                out.append((a, stationName[hit]))
            } else if a.stops.isEmpty, a.kind == "delay", a.routes.contains(where: { routes.contains($0) }) {
                out.append((a, nil))
            }
        }
        let rank = ["delay": 0, "notice": 1, "planned": 2]
        return out.sorted { x, y in
            let rx = rank[x.0.kind] ?? 3, ry = rank[y.0.kind] ?? 3
            if (x.1 != nil) != (y.1 != nil) { return x.1 != nil }        // station-specific first
            if rx != ry { return rx < ry }
            return (x.0.start ?? 0) > (y.0.start ?? 0)
        }
    }
}
