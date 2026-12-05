import Foundation
import CoreLocation
import Observation

/// One-shot "where am I" for picking the nearest station: asks for when-in-use permission the first time, then
/// requests a single fix. Errors and denial are reported as text for the UI.
@MainActor
@Observable
final class LocationService: NSObject, CLLocationManagerDelegate {
    private(set) var status: CLAuthorizationStatus
    private(set) var location: CLLocation?
    /// Pure telemetry snapshot of the latest valid fix (`horizontalAccuracy >= 0`), including speed, course,
    /// indoor floor level, and seconds since the previous valid fix.
    private(set) var lastFixTelemetry: LocationFixTelemetry?
    /// Previous valid fix telemetry, paired with `lastFixTelemetry` for `classifyUndergroundTransition`.
    private(set) var previousFixTelemetry: LocationFixTelemetry?
    private(set) var error: String?
    private(set) var locating = false
    /// Continuous fixes are on: a route is in progress.
    private(set) var tracking = false
    @ObservationIgnored private let manager = CLLocationManager()

    override init() {
        status = manager.authorizationStatus
        super.init()
        manager.delegate = self
        manager.desiredAccuracy = kCLLocationAccuracyHundredMeters
    }

    var authorized: Bool { status == .authorizedWhenInUse || status == .authorizedAlways }

    /// Current underground/surface visibility regime inferred from recent valid fixes.
    func undergroundState(now: Double = Date().timeIntervalSince1970) -> UndergroundState {
        classifyUndergroundTransition(prev: previousFixTelemetry, current: lastFixTelemetry, now: now)
    }

    /// The last fix if it is fresh and sure enough to act on: no older than `maxAgeSec` and no less accurate than
    /// `maxAccuracyM`. When the app comes back, the first fix Core Location hands over is often an old one from
    /// wherever it was last used, or a coarse one from cell towers; a route must not start from either.
    func fix(maxAgeSec: Double = 30, maxAccuracyM: Double = 100) -> CLLocation? {
        guard let l = location, Date().timeIntervalSince(l.timestamp) <= maxAgeSec,
              l.horizontalAccuracy >= 0, l.horizontalAccuracy <= maxAccuracyM else { return nil }
        return l
    }

    /// Ask for a fix (and for permission first when it was never asked). A recent fix is kept.
    func request() {
        error = nil
        switch manager.authorizationStatus {
        case .notDetermined:
            manager.requestWhenInUseAuthorization()
        case .denied, .restricted:
            error = "Location access is off for WhichWay. Allow it in Settings to pick the nearest station."
        default:
            if let l = location, Date().timeIntervalSince(l.timestamp) < 60 { return }
            locating = true
            manager.requestLocation()
        }
    }

    /// Continuous fixes for a route in progress: ten-metre accuracy, a fix every ten metres moved. Stops with
    /// the route; the one-shot `request()` is untouched.
    func startTracking() {
        guard authorized else { request(); return }
        guard !tracking else { return }
        precise = true
        manager.desiredAccuracy = kCLLocationAccuracyNearestTenMeters
        manager.distanceFilter = 10
        manager.activityType = .fitness
        // a route runs with the screen off and the phone in a pocket: background updates keep the app alive (and with it
        // the motion sampler and the feed polls) for the length of the route; the blue indicator shows the rider
        manager.pausesLocationUpdatesAutomatically = false
        manager.allowsBackgroundLocationUpdates = true
        manager.showsBackgroundLocationIndicator = true
        manager.startUpdatingLocation()
        tracking = true
    }

    /// Ten-metre fixes (the GPS) or fixes to a hundred metres (Wi-Fi and cell, the GPS mostly off) while tracking. A
    /// route in progress asks for coarse ones on the platform and the ride, where the GPS cannot see the sky and no
    /// fix decides anything (`TripTracker.needsPreciseFixes`); updates keep running either way, so the app stays alive
    /// in the background.
    private(set) var precise = true
    func setPrecise(_ on: Bool) {
        guard tracking, on != precise else { return }
        precise = on
        manager.desiredAccuracy = on ? kCLLocationAccuracyNearestTenMeters : kCLLocationAccuracyHundredMeters
        manager.distanceFilter = on ? 10 : 50
    }

    func stopTracking() {
        guard tracking else { return }
        precise = true
        manager.stopUpdatingLocation()
        manager.allowsBackgroundLocationUpdates = false
        manager.pausesLocationUpdatesAutomatically = true
        manager.desiredAccuracy = kCLLocationAccuracyHundredMeters
        manager.distanceFilter = kCLDistanceFilterNone
        tracking = false
    }

    nonisolated func locationManagerDidChangeAuthorization(_ m: CLLocationManager) {
        let st = m.authorizationStatus
        Task { @MainActor in
            self.status = st
            if st == .authorizedWhenInUse || st == .authorizedAlways {
                self.locating = true
                self.manager.requestLocation()
            } else if st == .denied || st == .restricted {
                self.error = "Location access is off for WhichWay. Allow it in Settings to pick the nearest station."
                self.locating = false
            }
        }
    }

    nonisolated func locationManager(_ m: CLLocationManager, didUpdateLocations locs: [CLLocation]) {
        let last = locs.last
        let validSnapshots: [LocationFixTelemetry] = locs.compactMap { l in
            let lat = l.coordinate.latitude
            let lon = l.coordinate.longitude
            let acc = l.horizontalAccuracy
            guard acc.isFinite, acc >= 0, lat.isFinite, lon.isFinite else { return nil }
            let ts = l.timestamp.timeIntervalSince1970
            guard ts.isFinite else { return nil }
            return LocationFixTelemetry(
                ts: ts,
                lat: lat,
                lon: lon,
                accuracyM: acc,
                speedMps: (l.speed.isFinite && l.speed >= 0) ? l.speed : nil,
                courseDeg: (l.course.isFinite && l.course >= 0) ? l.course : nil,
                floorLevel: l.floor?.level,
                secondsSincePrevValidFix: nil
            )
        }
        Task { @MainActor in
            if let l = last { self.location = l }
            for var snap in validSnapshots {
                if let prev = self.lastFixTelemetry {
                    if snap.ts > prev.ts {
                        snap.secondsSincePrevValidFix = snap.ts - prev.ts
                        self.previousFixTelemetry = prev
                        self.lastFixTelemetry = snap
                    } else if snap.ts == prev.ts, snap.accuracyM < prev.accuracyM {
                        snap.secondsSincePrevValidFix = prev.secondsSincePrevValidFix
                        self.lastFixTelemetry = snap
                    }
                } else {
                    self.lastFixTelemetry = snap
                }
            }
            self.locating = false
        }
    }

    nonisolated func locationManager(_ m: CLLocationManager, didFailWithError e: Error) {
        let text = e.localizedDescription
        Task { @MainActor in
            self.error = "Could not get your location (\(text))."
            self.locating = false
        }
    }
}
