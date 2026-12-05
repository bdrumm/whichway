import XCTest
@testable import WhichWayCore

final class DelayModelTests: XCTestCase {
    private func makeModel() throws -> DelayModel {
        let json = """
        {
          "version": 1,
          "grid_min": 10,
          "n_events": 200,
          "lifetime": {
            "all": { "n": 200, "survival": [1.0, 0.85, 0.65, 0.45, 0.30, 0.20, 0.10] }
          },
          "stale": {
            "all": { "n": 50, "share_removed_within_30": 0.60 }
          },
          "phases": {
            "margin_sec": 120,
            "stale_min": 10,
            "evidence": { "start_min": 10, "never_min": 30 },
            "by_phase": {
              "in effect": { "n_alerts": 40, "n_gone_30": 40, "p_gone_30": 0.30 },
              "waning": { "n_alerts": 30, "n_gone_30": 30, "p_gone_30": 0.45 },
              "stale": { "n_alerts": 30, "n_gone_30": 30, "p_gone_30": 0.50 },
              "starting": { "n_alerts": 20, "n_gone_30": 20, "p_gone_30": 0.40 },
              "unconfirmed": { "n_alerts": 20, "n_gone_30": 20, "p_gone_30": 0.45 }
            }
          }
        }
        """
        return try JSONDecoder().decode(DelayModel.self, from: Data(json.utf8))
    }

    private func makeBoard(route: String = "F", direction: String = "N", latenessSec: Double, now: Double) -> LineBoard {
        let trains = (0..<3).map { i in
            LiveTrain(key: "\(route)_\(direction)", tripId: "t\(i)", trainId: nil, route: route,
                      points: [TrainPoint(idx: i, ts: now + Double(60 * (i + 1)))],
                      nextIdx: i, nextName: "Stop \(i)", etaTs: now + Double(60 * (i + 1)),
                      schedTs: now + Double(60 * (i + 1)) - latenessSec, schedMethod: "trip_stem",
                      latenessSec: latenessSec, effectiveLatenessSec: latenessSec, practicalLatenessSec: latenessSec,
                      position: nil, corroboration: "agree", trackChanged: false, started: true,
                      segment: nil, lastRun: nil)
        }
        return LineBoard(key: "\(route)_\(direction)", route: route, direction: direction, now: now,
                         trains: trains, nHolding: 0, nStalled: 0, nFeedOptimistic: 0)
    }

    func testWorkerEmptyTrajectoryBinsDoesNotOverwritePhoneLocalTrajectory() throws {
        let model = try makeModel()
        let created = 1_760_000_000.0
        let now = created + 40 * 60 // 40 min after posting
        let alert = RouteAlert(id: "a1", kind: "delay", type: "Delays", header: "Northbound [F] trains are delayed at Jay St",
                               routes: ["F"], start: created, end: nil, createdAt: created, updatedAt: now)
        // Phone watched trains run 6 min late 15 min ago, and now trains are back to normal (<120s) -> phone knows it's stale!
        let normalBoard = makeBoard(route: "F", direction: "N", latenessSec: 30, now: now)
        let phoneHistory = [
            LatenessSample(ts: created + 15 * 60, latenessSec: 360, held: 0),
            LatenessSample(ts: created + 25 * 60, latenessSec: 360, held: 0),
        ]
        // Stateless Worker alerts.json has phase="unconfirmed", seen=false, trajectory.bins=[] (no store history)
        let workerJson = """
        {
          "generated_at": "2026-10-09T12:00:00-04:00",
          "alerts": [
            {
              "alert_id": "a1",
              "assessment": {
                "phase": "unconfirmed",
                "active": false,
                "interpretation": "no sign in the feed",
                "trajectory": {
                  "excess_now_sec": 30,
                  "peak_excess_sec": 0,
                  "recovered_min": null,
                  "seen": false,
                  "bins": []
                }
              }
            }
          ]
        }
        """
        let decoded = try JSONDecoder().decode(PublishedAlerts.self, from: Data(workerJson.utf8))
        var pub = try XCTUnwrap(decoded.alerts.first?.assessment)
        pub.generatedAt = now - 60
        XCTAssertFalse(pub.hasTrajectory, "Worker assessment has empty bins")

        let res = model.assess(alert, now: now, boards: [normalBoard], history: phoneHistory, published: pub)
        XCTAssertEqual(res.source, "phone", "Worker's empty-bins assessment must not overwrite phone's local trajectory")
        XCTAssertEqual(res.phase, .stale)
        XCTAssertEqual(res.peakSec, 360, accuracy: 1e-6)
        XCTAssertEqual(res.recoveredMin ?? -1, 15, accuracy: 1e-6)
    }

    func testStoreBackedServerTrajectoryAppliesWhenBinsNonEmptyAndFresh() throws {
        let model = try makeModel()
        let created = 1_760_000_000.0
        let now = created + 40 * 60
        let alert = RouteAlert(id: "a1", kind: "delay", type: "Delays", header: "Northbound [F] trains are delayed at Jay St",
                               routes: ["F"], start: created, end: nil, createdAt: created, updatedAt: now)
        let normalBoard = makeBoard(route: "F", direction: "N", latenessSec: 20, now: now)
        // Store-backed server alerts.json carries real trajectory.bins from arrival history
        let serverJson = """
        {
          "generated_at": "2026-10-09T12:00:00-04:00",
          "alerts": [
            {
              "alert_id": "a1",
              "assessment": {
                "phase": "stale",
                "active": false,
                "trajectory": {
                  "excess_now_sec": 20,
                  "peak_excess_sec": 420,
                  "recovered_min": 14.5,
                  "seen": true,
                  "bins": [
                    { "age_min": 5, "excess_sec": 420, "n": 4 },
                    { "age_min": 25, "excess_sec": 20, "n": 4 }
                  ]
                }
              }
            }
          ]
        }
        """
        let decoded = try JSONDecoder().decode(PublishedAlerts.self, from: Data(serverJson.utf8))
        var pub = try XCTUnwrap(decoded.alerts.first?.assessment)
        pub.generatedAt = now - 120
        XCTAssertTrue(pub.hasTrajectory)

        // Phone just opened (empty local history), so server's trajectory informs it
        let res = model.assess(alert, now: now, boards: [normalBoard], history: [], published: pub)
        XCTAssertEqual(res.source, "server")
        XCTAssertEqual(res.phase, .stale)
        XCTAssertEqual(res.peakSec, 420, accuracy: 1e-6)
        XCTAssertEqual(res.recoveredMin ?? -1, 14.5, accuracy: 1e-6)

        // Live boards showing an active delay still override the server's stale reading
        let lateBoard = makeBoard(route: "F", direction: "N", latenessSec: 300, now: now)
        let activeRes = model.assess(alert, now: now, boards: [lateBoard], history: [], published: pub)
        XCTAssertEqual(activeRes.source, "phone")
        XCTAssertEqual(activeRes.phase, .inEffect)

        // Stale server snapshot (>20 min old) is ignored even with bins
        pub.generatedAt = now - 25 * 60
        let expiredRes = model.assess(alert, now: now, boards: [normalBoard], history: [], published: pub)
        XCTAssertEqual(expiredRes.source, "phone")
        XCTAssertEqual(expiredRes.phase, .unconfirmed)
    }

    func testPhaseNowAndHeaderParsing() {
        XCTAssertEqual(DelayModel.phaseNow(age: 5, excess: 240, seen: true, peak: 240, recoveredMin: nil, neverMin: 30, margin: 120, staleMin: 10), .inEffect)
        XCTAssertEqual(DelayModel.phaseNow(age: 20, excess: 130, seen: true, peak: 400, recoveredMin: nil, neverMin: 30, margin: 120, staleMin: 10), .waning)
        XCTAssertEqual(DelayModel.phaseNow(age: 35, excess: 20, seen: true, peak: 400, recoveredMin: 12, neverMin: 30, margin: 120, staleMin: 10), .stale)
        XCTAssertEqual(DelayModel.phaseNow(age: 10, excess: 20, seen: false, peak: 0, recoveredMin: nil, neverMin: 30, margin: 120, staleMin: 10), .starting)
        XCTAssertEqual(DelayModel.phaseNow(age: 35, excess: 20, seen: false, peak: 0, recoveredMin: nil, neverMin: 30, margin: 120, staleMin: 10), .unconfirmed)
        XCTAssertEqual(DelayModel.station(in: "Southbound [F] trains are delayed because of signal problems at W 4 St-Wash Sq and 2 Av."), "W 4 St-Wash Sq")
        XCTAssertEqual(DelayModel.direction(in: "Uptown [6] trains are delayed"), "N")
        XCTAssertEqual(DelayModel.direction(in: "Brooklyn-bound [F] trains are delayed"), "S")
        XCTAssertEqual(DelayModel.direction(in: "Manhattan-bound [F] trains are delayed"), "unknown")
        XCTAssertEqual(DelayModel.classifyCause("Signal problems at Jay St"), "signal")
    }
}
