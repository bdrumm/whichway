import XCTest
@testable import WhichWayCore

final class TransferRiskTests: XCTestCase {
    func testAsymmetricLegWindowExactQuantilesAndMean() {
        let w = LegWindow(p10: 940, p50: 1000, p90: 1180)
        XCTAssertEqual(w.cdf(940), 0.1, accuracy: 1e-6)
        XCTAssertEqual(w.cdf(1000), 0.5, accuracy: 1e-6)
        XCTAssertEqual(w.cdf(1180), 0.9, accuracy: 1e-6)
        // Right-skewed (p90 - p50 = 180 > p50 - p10 = 60) -> mean strictly above median
        XCTAssertGreaterThan(w.mean, 1000)
        // Symmetric window -> mean equals median
        let sym = LegWindow(p10: 900, p50: 1000, p90: 1100)
        XCTAssertEqual(sym.mean, 1000, accuracy: 1e-9)
    }

    func testTightTransferProducesBimodalExpectationP90AndArriveByProb() throws {
        // Leg 1 arrives around t=1000 (right-skewed 940..1120); personal walk = 120s -> ready around 1120 (1060..1240).
        // Train 2a leaves at 1120 (exact median -> 50% catch!) and arrives at 2000 (1960..2060).
        // Train 2b leaves at 1720 (+10 min headway -> ~50% catch!) and arrives at 2600 (2560..2660).
        let leg1 = LegWindow(p10: 940, p50: 1000, p90: 1120)
        let c1 = ConnectionOption(id: "t2a", route: "A", boardTs: 1120, arrive: LegWindow(p10: 1960, p50: 2000, p90: 2060))
        let c2 = ConnectionOption(id: "t2b", route: "A", boardTs: 1720, arrive: LegWindow(p10: 2560, p50: 2600, p90: 2660))
        let res = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 120, connections: [c2, c1]))

        // Candidates sorted by boardTs; catch first train is exactly 0.50, almost all remainder catches second train
        XCTAssertEqual(res.catchProbabilities.count, 2)
        XCTAssertEqual(res.catchFirstProb, 0.5, accuracy: 1e-6)
        XCTAssertEqual(res.catchProbabilities[1], 0.5, accuracy: 1e-4)
        XCTAssertLessThan(res.missAllProb, 1e-4)
        // Bimodal E[A] is ~300s later than deterministic first train (2000 -> ~2306)
        XCTAssertGreaterThan(res.expectedArriveTs, 2290)
        XCTAssertLessThan(res.expectedArriveTs, 2325)
        // Q_0.9 sits firmly in the missed-train second mode (~2640)
        XCTAssertGreaterThan(res.p90ArriveTs, 2600)
        XCTAssertLessThan(res.p10ArriveTs, 2000)
        XCTAssertLessThanOrEqual(res.p10ArriveTs, res.p50ArriveTs)
        XCTAssertLessThanOrEqual(res.p50ArriveTs, res.p90ArriveTs)
        // Arrive-by probability at t=2300 (between the two modes) equals P(catch 2a) ~= 0.50
        XCTAssertEqual(res.arriveByProb(2300), 0.5, accuracy: 1e-3)
        XCTAssertGreaterThan(res.arriveByProb(2800), 0.999)
        XCTAssertLessThan(res.arriveByProb(1800), 0.001)
    }

    func testComfortableTransferAndAcrossPlatformStandingCatch() throws {
        let leg1 = LegWindow(p10: 970, p50: 1000, p90: 1040)
        let c1 = ConnectionOption(id: "t2a", route: "C", boardTs: 1300, arrive: LegWindow(p10: 2050, p50: 2100, p90: 2170))
        let c2 = ConnectionOption(id: "t2b", route: "C", boardTs: 1900, arrive: LegWindow(p10: 2650, p50: 2700, p90: 2770))
        let comfortable = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 60, connections: [c1, c2]))
        XCTAssertGreaterThan(comfortable.catchFirstProb, 0.999)
        XCTAssertEqual(comfortable.expectedArriveTs, c1.arrive.mean, accuracy: 1.0)

        // Longer personal walk time reduces catch probability; standingCatchSec increases it
        let tight = ConnectionOption(id: "t2a", route: "C", boardTs: 1060, arrive: LegWindow(p10: 1850, p50: 1900, p90: 1960))
        let fastWalk = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 30, connections: [tight], fallbackHeadwaySec: 600))
        let slowWalk = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 90, connections: [tight], fallbackHeadwaySec: 600))
        let withStandingGrace = try XCTUnwrap(TransferRisk.evaluate(leg1Arrive: leg1, walkSec: 90, standingCatchSec: 20, connections: [tight], fallbackHeadwaySec: 600))
        XCTAssertGreaterThan(fastWalk.catchFirstProb, slowWalk.catchFirstProb)
        XCTAssertGreaterThan(withStandingGrace.catchFirstProb, slowWalk.catchFirstProb)
        XCTAssertLessThan(fastWalk.expectedArriveTs, slowWalk.expectedArriveTs)
    }

    func testDeterministicStationComplexNameTieBreaker() throws {
        // Two parent stops joined by a transfer, each appearing once (exact tie in count) with distinct names:
        // "Alpha St" must always beat "Zeta St" regardless of dictionary hashing across runs.
        let json = """
        {
          "generated_at": "2026-10-31T12:00:00-04:00",
          "lines": {
            "A_N": {"stops": ["A1N", "A2N"], "names": ["Zeta St", "North End"], "run_sec": [120]},
            "B_N": {"stops": ["B1N", "B2N"], "names": ["Alpha St", "East End"], "run_sec": [120]}
          },
          "transfers": {
            "A1N": [{"line": "B_N", "stop": "B1N", "min_sec": 120}],
            "B1N": [{"line": "A_N", "stop": "A1N", "min_sec": 120}]
          }
        }
        """
        let sched = try JSONDecoder().decode(ClientSchedule.self, from: Data(json.utf8))
        for _ in 0..<25 {
            let index = StationIndex(schedule: sched)
            let complexId = index.stationOf("A1N")
            XCTAssertEqual(complexId, index.stationOf("B1N"))
            XCTAssertEqual(index.stations[complexId]?.name, "Alpha St")
        }
    }
}
