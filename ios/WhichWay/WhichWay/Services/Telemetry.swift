import Foundation
import Observation

/// One trip, as the opted-in phone records it: the route and the forecast, then what the sensors saw. No
/// location, no raw sensor data, nothing that identifies the rider; a random per-install id groups a phone's
/// trips and is rotated when telemetry is switched off.
struct TripObservation: Codable, Identifiable {
    struct Leg: Codable { var line: String; var from: String; var to: String }
    var id: String
    var installId: String
    var appVersion: String
    var createdTs: Double
    var routeLabel: String
    var legs: [Leg]
    var transferStation: String?
    var transferWalkSec: Int?             // the planner's figure for the change
    var predictedBoardTs: Double?
    var predictedArriveTs: Double?
    var expectedSec: Double
    var schedSec: Int
    var extraMin: Int
    var trainLateSec: Double?
    var trainGapSec: Double? = nil        // the first train's gap behind the one before over the scheduled headway (practical lateness)
    var trainHeld: Bool
    var offline: Bool
    var startedBy: String                 // "gps" | "hand"
    var events: [MotionEvent] = []
    var motionSeconds: Int = 0
    var endedTs: Double?
    var endedBy: String?
    /// The first departure the sensors saw within 5 minutes of the predicted boarding time.
    var corroboratedDepartureTs: Double?
    // what the trip measured (the same figures the rider's own pace model learns from)
    var startDistanceM: Double?           // to the origin station when the route started, to the nearest 50 m
    var arrivedStationTs: Double?
    var platformTs: Double?
    var accessSec: Double?                // from the station radius to standing on the platform
    var measuredTransferSec: Double?      // seconds walking between the two trains
    var walkSpeedMPerMin: Double?         // on the street, toward the station
    var rideAssumed: Bool?
    /// The train and line each leg was ridden on, as far as the sensors and the feeds could tell.
    var boarded: [BoardedLeg]?
    /// Station stops felt on each ride, the alighting stop included.
    var rideStops: [Int]?
    var stopSpans: [FeltStop]? = nil      // ultra training mode: each station stop felt, for the training corpus
    var beliefLog: [BeliefNote]? = nil    // each change in the train the phone believed the rider was on
    var ultraTraining: Bool? = nil
    /// The build the trip ran on ("202610221741"): the version is 1.0 on every TestFlight build (Oct 27: which build
    /// a trip ran on could only be told from the fields its record had).
    var appBuild: String? = nil
    /// Pull-aways felt that no train made, withdrawn (the platform shaking).
    var withdrawnDepartures: [Double]?
    /// When the rider said "not on the train" by hand.
    var notOnTrainTaps: [Double]? = nil
    /// When the rider said they changed short of the route's change.
    var changedEarlyTaps: [Double]? = nil
    /// Each faster route offered on the way, as the banner put it.
    var rerouteNotes: [RerouteNote]? = nil
    /// The route the trip started on, kept once the route first changes (`routeLabel` and `legs` follow the route ridden),
    /// and each change after it: so a replay starts where the rider did.
    var startRouteLabel: String? = nil
    var startLegs: [Leg]? = nil
    struct RouteChange: Codable { var ts: Double; var label: String; var legs: [Leg] }
    var routeChanges: [RouteChange]? = nil
    /// The rider's notes on how the app behaved, each at its moment, with what the phone had in hand then.
    var devNotes: [DevNote]? = nil
    var uploaded: Bool?
    /// Written to the private GitHub data repository.
    var uploadedGitHub: Bool?
}

@MainActor
@Observable
final class Telemetry {
    static let shared = Telemetry()
    static let optInKey = "telemetryOptIn"
    static let installKey = "telemetryInstallId"
    static let serverKey = "tripServer"
    /// The Debug build can name the Mac that receives trips through Config/Local.xcconfig (WHICHWAY_TRIP_SERVER,
    /// carried into the generated Info.plist), e.g. http://my-mac.local:8000/ on the home network.
    static let defaultServer: String = {
        if let s = Bundle.main.object(forInfoDictionaryKey: "WhichWayTripServer") as? String, s.hasPrefix("http") { return s }
        return ""
    }()

    private(set) var optIn: Bool
    private(set) var installId: String
    private(set) var observations: [TripObservation] = []
    private(set) var current: TripObservation?
    private(set) var lastUpload: Date?
    private(set) var lastUploadError: String?
    /// Where the trips go: the local server on the home network, set here or by the build; empty means the data
    /// server, when that is one (the published site cannot receive).
    private(set) var server: String
    @ObservationIgnored private let file: URL
    /// The trip in progress, written every half minute while it lasts and removed when it ends: what survives an app
    /// killed mid-route.
    @ObservationIgnored private let inProgressFile: URL
    @ObservationIgnored private var uploadingGitHub = false
    @ObservationIgnored private var githubUploadQueued = false
    @ObservationIgnored private var uploadingLocal = false

    static let maxObservations = 200
    static let maxStoredBytes = 4 * 1024 * 1024        // cap observations.json at 4 MB
    static let retentionSec: Double = 90 * 86400       // prune uploaded observations older than 90 days
    static let uploadChunkMaxBytes = 500 * 1024        // stay safely under server.py's 1 MB POST /api/telemetry limit

    var pendingUpload: Int { observations.filter { $0.uploaded != true }.count }
    var pendingGitHub: Int { observations.filter { $0.uploadedGitHub != true }.count }
    var sensorsAvailable: Bool { MotionSampler.isAvailable }

    /// Whether the rider has ever set the switch themselves (else sharing is off until they turn it on).
    static var decided: Bool { UserDefaults.standard.object(forKey: Telemetry.optInKey) != nil }

    init() {
        let d = UserDefaults.standard
        // off unless the rider turns it on (matches README "Off unless the rider turns it on")
        let on = d.object(forKey: Telemetry.optInKey) == nil ? false : d.bool(forKey: Telemetry.optInKey)
        let id = d.string(forKey: Telemetry.installKey) ?? UUID().uuidString
        d.set(id, forKey: Telemetry.installKey)
        let root = (try? FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask, appropriateFor: nil, create: true)) ?? FileManager.default.temporaryDirectory
        let dir = root.appendingPathComponent("WhichWay/telemetry", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let f = dir.appendingPathComponent("observations.json")
        optIn = on
        installId = id
        server = d.string(forKey: Telemetry.serverKey) ?? Telemetry.defaultServer
        file = f
        inProgressFile = dir.appendingPathComponent("in-progress.json")
        if let data = try? Data(contentsOf: f), let obs = try? JSONDecoder().decode([TripObservation].self, from: data) { observations = obs }
        let beforePrune = observations.count
        pruneObservations()
        if observations.count != beforePrune { save() }
        recoverInterrupted()
    }

    /// A trip the app was killed in the middle of (nothing runs at launch yet, so any trip on disk is one): kept as
    /// interrupted, with what it had measured by its last checkpoint, and sent like any other.
    private func recoverInterrupted() {
        defer { try? FileManager.default.removeItem(at: inProgressFile) }
        MotionTrace.shared.recoverInterrupted()
        guard let data = try? Data(contentsOf: inProgressFile), let o = try? JSONDecoder().decode(TripObservation.self, from: data),
              !observations.contains(where: { $0.id == o.id }), !o.events.isEmpty || o.motionSeconds >= 60 else { return }
        observations.append(o); save()
    }

    /// The route so far, to disk: the record as it would end now, marked interrupted.
    func checkpoint(timeline tl: TripTimeline, now: Double) {
        guard optIn, let c = current else { return }
        var o = merged(c, tl)
        o.endedBy = "interrupted"
        o.endedTs = now
        if let d = try? JSONEncoder().encode(o) { try? d.write(to: inProgressFile, options: .atomic) }
    }

    private func isSafelyUploaded(_ o: TripObservation) -> Bool {
        TripRepository.configured ? (o.uploadedGitHub == true) : (o.uploaded == true)
    }

    /// Prune aged uploaded observations and enforce `maxObservations` so `observations.json` stays bounded.
    private func pruneObservations(now: Double = Date().timeIntervalSince1970) {
        let cutoff = now - Telemetry.retentionSec
        observations.removeAll { o in
            let ts = o.endedTs ?? o.createdTs
            return isSafelyUploaded(o) && ts < cutoff && (now - ts) > Telemetry.noteAfterSec
        }
        while observations.count > Telemetry.maxObservations {
            if let idx = observations.enumerated()
                .filter({ isSafelyUploaded($0.element) && (now - ($0.element.endedTs ?? $0.element.createdTs)) > Telemetry.noteAfterSec })
                .min(by: { $0.element.createdTs < $1.element.createdTs })?.offset {
                observations.remove(at: idx)
            } else if let idx = observations.enumerated()
                .filter({ (now - ($0.element.endedTs ?? $0.element.createdTs)) > Telemetry.noteAfterSec })
                .min(by: { $0.element.createdTs < $1.element.createdTs })?.offset {
                observations.remove(at: idx)
            } else if let idx = observations.indices.min(by: { observations[$0].createdTs < observations[$1].createdTs }) {
                observations.remove(at: idx)
            } else {
                break
            }
        }
    }

    private func save() {
        pruneObservations()
        let enc = JSONEncoder()
        guard var d = try? enc.encode(observations) else { return }
        while d.count > Telemetry.maxStoredBytes && observations.count > 1 {
            if let idx = observations.enumerated()
                .filter({ isSafelyUploaded($0.element) })
                .min(by: { $0.element.createdTs < $1.element.createdTs })?.offset {
                observations.remove(at: idx)
            } else if let idx = observations.indices.min(by: { observations[$0].createdTs < observations[$1].createdTs }) {
                observations.remove(at: idx)
            } else {
                break
            }
            guard let next = try? enc.encode(observations) else { return }
            d = next
        }
        try? d.write(to: file, options: .atomic)
    }

    /// Switching off drops the trip in hand, deletes everything collected and rotates the id.
    func setOptIn(_ on: Bool) {
        guard on != optIn else { return }
        optIn = on
        UserDefaults.standard.set(on, forKey: Telemetry.optInKey)
        if !on {
            current = nil
            UserDefaults.standard.set(false, forKey: UltraTraining.key)     // ultra training rides on sharing
            deleteAll()
            installId = UUID().uuidString
            UserDefaults.standard.set(installId, forKey: Telemetry.installKey)
        }
    }

    // MARK: - a trip

    func beginTrip(_ base: TripObservation) {
        guard optIn else { return }
        var o = base
        o.id = UUID().uuidString; o.installId = installId; o.createdTs = Date().timeIntervalSince1970
        current = o
        if let d = try? JSONEncoder().encode(o) { try? d.write(to: inProgressFile, options: .atomic) }
    }

    /// The forecast as it stands; frozen once the sensors have seen a departure, so the record keeps the
    /// forecast the rider acted on.
    func updatePrediction(boardTs: Double?, arriveTs: Double?, expectedSec: Double, extraMin: Int, trainLateSec: Double?, trainGapSec: Double? = nil,
                          held: Bool, offline: Bool, departed: Bool) {
        guard var o = current, !departed else { return }
        o.predictedBoardTs = boardTs; o.predictedArriveTs = arriveTs; o.expectedSec = expectedSec; o.extraMin = extraMin
        o.trainLateSec = trainLateSec; o.trainGapSec = trainGapSec; o.trainHeld = held; o.offline = offline
        current = o
    }

    /// The route changed under the rider (they boarded a line off the plan): the record follows the route they
    /// are actually riding, so its legs and change are the ones the trip measured.
    func updateRoute(label: String, legs: [TripObservation.Leg], transferStation: String?, transferWalkSec: Int?) {
        guard var o = current else { return }
        if o.startLegs == nil { o.startRouteLabel = o.routeLabel; o.startLegs = o.legs }
        if o.routeLabel != label || o.legs.map(\.from) + o.legs.map(\.to) != legs.map(\.from) + legs.map(\.to) {
            o.routeChanges = Array(((o.routeChanges ?? []) + [TripObservation.RouteChange(ts: Date().timeIntervalSince1970, label: label, legs: legs)]).suffix(20))
        }
        o.routeLabel = label; o.legs = legs; o.transferStation = transferStation; o.transferWalkSec = transferWalkSec
        current = o
    }

    /// The trip is over: what the tracker measured joins the record, which is kept when it saw anything.
    func endTrip(timeline tl: TripTimeline?, api: URL?) {
        try? FileManager.default.removeItem(at: inProgressFile)
        guard var o = current else { return }
        current = nil
        if let tl = tl { o = merged(o, tl) }
        guard !o.events.isEmpty || o.motionSeconds >= 60 || o.accessSec != nil || o.walkSpeedMPerMin != nil else { return }
        observations.append(o); save()
        Task {
            if let api = api { await upload(to: api) }
            await uploadToGitHub()
        }
    }

    // MARK: - notes after the trip

    /// How long after a trip ends a note still joins it.
    static let noteAfterSec = 3 * 3600.0

    /// The trip a note goes to when no route is in progress: the last one kept, ended within `noteAfterSec`.
    func recentTrip(now: Double) -> TripObservation? {
        guard optIn, current == nil, let o = observations.max(by: { $0.createdTs < $1.createdTs }),
              now - (o.endedTs ?? o.createdTs) <= Telemetry.noteAfterSec else { return nil }
        return o
    }

    /// A note, or the words for a mark, onto the trip just taken: the record is sent again with it (the data
    /// repository, the relay and the local server all replace a trip by its id).
    @discardableResult
    func noteRecentTrip(now: Double, _ change: (inout [DevNote]) -> Bool) -> Bool {
        guard let o = recentTrip(now: now), let i = observations.firstIndex(where: { $0.id == o.id }) else { return false }
        var notes = observations[i].devNotes ?? []
        guard change(&notes) else { return false }
        observations[i].devNotes = notes.isEmpty ? nil : notes
        observations[i].uploaded = nil
        observations[i].uploadedGitHub = nil
        save()
        Task { await uploadToGitHub() }
        return true
    }

    /// The record with what the tracker has measured so far.
    private func merged(_ base: TripObservation, _ tl: TripTimeline) -> TripObservation {
        var o = base
        do {
            o.events = tl.events; o.motionSeconds = tl.motionSeconds
            o.endedTs = tl.endedTs; o.endedBy = tl.endedBy
            o.corroboratedDepartureTs = tl.corroboratedDepartureTs
            o.startDistanceM = tl.startDistanceM.map { ($0 / 50).rounded() * 50 }
            o.arrivedStationTs = tl.arrivedStationTs; o.platformTs = tl.platformObserved ? tl.platformTs : nil
            o.accessSec = tl.accessSec; o.measuredTransferSec = tl.transferWalkSec
            o.walkSpeedMPerMin = tl.walkSpeedMPerMin; o.rideAssumed = tl.rideAssumed
            o.boarded = tl.boarded.isEmpty ? nil : tl.boarded
            o.rideStops = tl.rideStops.isEmpty ? nil : tl.rideStops
            if UltraTraining.enabled {
                o.ultraTraining = true
                o.stopSpans = tl.stopSpans.map { sp in
                    var r = sp
                    r.start = (sp.start * 10).rounded() / 10
                    r.end = sp.end.map { ($0 * 10).rounded() / 10 }
                    return r
                }
            }
            o.withdrawnDepartures = tl.withdrawnDepartures
            o.notOnTrainTaps = tl.notOnTrainTaps
            o.changedEarlyTaps = tl.changedEarlyTaps
            o.rerouteNotes = tl.rerouteNotes
            o.devNotes = tl.devNotes
            o.beliefLog = tl.beliefLog.isEmpty ? nil : tl.beliefLog
            if o.predictedBoardTs == nil { o.predictedBoardTs = tl.forecastBoardTs; o.predictedArriveTs = tl.forecastArriveTs }
        }
        return o
    }

    /// Every trip not yet in the private data repository, one file each, from any connection: through the relay
    /// when the build names one, else with the rider's own GitHub token; the motion traces waiting on the phone
    /// follow. Guarded against overlapping invocations that would race on GitHub SHAs (409).
    func uploadToGitHub() async {
        guard optIn, TripRepository.configured else { return }
        if uploadingGitHub {
            githubUploadQueued = true
            return
        }
        uploadingGitHub = true
        defer { uploadingGitHub = false }
        repeat {
            githubUploadQueued = false
            let enc = JSONEncoder()
            enc.outputFormatting = [.sortedKeys, .prettyPrinted]
            let pending = observations.filter { $0.uploadedGitHub != true }
            var failed = false
            for o in pending {
                guard optIn else { return }
                var copy = o
                copy.uploaded = nil
                copy.uploadedGitHub = nil
                do {
                    try await TripRepository.putTrip(createdTs: o.createdTs, id: o.id, data: try enc.encode(copy), message: "trip: \(o.routeLabel)")
                    if let i = observations.firstIndex(where: { $0.id == o.id }) { observations[i].uploadedGitHub = true }
                    save()
                    TripRepository.noteResult(nil)
                } catch {
                    TripRepository.noteResult(error)
                    failed = true
                    break
                }
            }
            if !failed { await MotionTrace.shared.uploadPending() }
            if failed { break }
        } while githubUploadQueued && optIn && TripRepository.configured
    }

    // MARK: - leaving the phone

    func setServer(_ s: String) {
        server = s.trimmingCharacters(in: .whitespacesAndNewlines)
        UserDefaults.standard.set(server, forKey: Telemetry.serverKey)
    }

    /// The server to send to: the trip server when one is set, else the data server (nil on the published site).
    func uploadURL(fallback api: URL?) -> URL? {
        guard !server.isEmpty else { return api }
        var s = server
        if !s.hasPrefix("http") { s = "http://" + s }
        if !s.hasSuffix("/") { s += "/" }
        return URL(string: s) ?? api
    }

    /// POSTs the observations not sent yet to the server's /api/telemetry in chunks below 500 KB (well under
    /// server.py's 1 MB limit). The published site cannot receive them, so with no server they stay on the phone.
    func upload(to api: URL?) async {
        guard let api = api, !uploadingLocal else { return }
        let pending = observations.filter { $0.uploaded != true }
        guard !pending.isEmpty else { return }
        uploadingLocal = true
        defer { uploadingLocal = false }
        let enc = JSONEncoder()
        var chunks: [[TripObservation]] = []
        var cur: [TripObservation] = []
        var curBytes = 2  // JSON array brackets "[]"
        for o in pending {
            guard let itemData = try? enc.encode(o) else { continue }
            let added = itemData.count + (cur.isEmpty ? 0 : 1)  // comma separator
            if !cur.isEmpty && curBytes + added > Telemetry.uploadChunkMaxBytes {
                chunks.append(cur)
                cur = [o]
                curBytes = 2 + itemData.count
            } else {
                cur.append(o)
                curBytes += added
            }
        }
        if !cur.isEmpty { chunks.append(cur) }
        for chunk in chunks {
            do {
                var req = URLRequest(url: api.appendingPathComponent("api/telemetry"))
                req.httpMethod = "POST"
                req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                req.httpBody = try enc.encode(chunk)
                req.timeoutInterval = 20
                let (_, resp) = try await URLSession.shared.data(for: req)
                guard let http = resp as? HTTPURLResponse, http.statusCode == 200 else { throw URLError(.badServerResponse) }
                let sent = Set(chunk.map { $0.id })
                for i in observations.indices where sent.contains(observations[i].id) { observations[i].uploaded = true }
                lastUpload = Date(); lastUploadError = nil
                save()
            } catch {
                lastUploadError = "Could not send: \(error.localizedDescription)"
                return
            }
        }
    }

    /// A file of everything collected, for the share sheet.
    func exportURL() -> URL? {
        guard !observations.isEmpty, let d = try? JSONEncoder().encode(observations) else { return nil }
        let u = FileManager.default.temporaryDirectory.appendingPathComponent("whichway-trips.json")
        return (try? d.write(to: u, options: .atomic)) != nil ? u : nil
    }

    func deleteAll() {
        observations = []
        lastUpload = nil; lastUploadError = nil
        try? FileManager.default.removeItem(at: file)
    }
}
