import CoreMotion
import Foundation

/// Reads the motion sensors (device motion, barometer, and authorized pedometer) while a route is in progress
/// and hands one summarised second at a time to the boarding detector via `summarizeMotionSecond`.
/// Raw sensor samples are reduced here and never stored or sent.
final class MotionSampler {
    private let manager = CMMotionManager()
    private let altimeter = CMAltimeter()
    private let pedometer = CMPedometer()
    private let queue: OperationQueue = {
        let q = OperationQueue(); q.maxConcurrentOperationCount = 1; q.name = "whichway.motion"; return q
    }()

    /// Mutable sampling state accessed exclusively on `queue`.
    private final class Window: @unchecked Sendable {
        var token = UUID()
        var start = 0.0
        var samples: [RawMotionSample] = []
        var relAltitudeM: Double? = nil
        var pedometerActive = false
        var stepCadence: Double? = nil
        var stepCadenceTs = 0.0
        var prevSteps = 0
        var prevStepsTs = 0.0

        func resetWindow(_ now: Double) {
            start = now
            samples = []
        }

        func resetSession(token: UUID, initialAltitudeM: Double?, hasPedometer: Bool) {
            self.token = token
            start = 0.0
            samples = []
            relAltitudeM = initialAltitudeM
            pedometerActive = hasPedometer
            stepCadence = hasPedometer ? 0.0 : nil
            stepCadenceTs = 0.0
            prevSteps = 0
            prevStepsTs = 0.0
        }
    }
    private let w = Window()

    static var isAvailable: Bool { CMMotionManager().isDeviceMotionAvailable }
    var isRunning: Bool { manager.isDeviceMotionActive }

    func start(_ onSecond: @escaping @Sendable (MotionSecond) -> Void) {
        guard manager.isDeviceMotionAvailable, !manager.isDeviceMotionActive else { return }
        manager.deviceMotionUpdateInterval = 1.0 / 25.0

        let altAuth = CMAltimeter.authorizationStatus()
        let canAltimeter = CMAltimeter.isRelativeAltitudeAvailable()
            && altAuth != .denied && altAuth != .restricted
        let initialAltitudeM: Double? = (canAltimeter && altAuth == .authorized) ? 0.0 : nil
        let canPedometer = CMPedometer.isStepCountingAvailable()
            && CMPedometer.authorizationStatus() == .authorized

        let token = UUID()
        let w = self.w
        let q = self.queue
        q.addOperation {
            w.resetSession(token: token, initialAltitudeM: initialAltitudeM, hasPedometer: canPedometer)
        }

        if canAltimeter {
            altimeter.startRelativeAltitudeUpdates(to: q) { [weak self] data, error in
                guard w.token == token else { return }
                guard error == nil, let d = data else {
                    w.relAltitudeM = nil
                    self?.altimeter.stopRelativeAltitudeUpdates()
                    return
                }
                let alt = d.relativeAltitude.doubleValue
                if alt.isFinite { w.relAltitudeM = alt }
            }
        }

        if canPedometer {
            pedometer.startUpdates(from: Date()) { [weak self] data, error in
                let receivedAt = Date().timeIntervalSince1970
                guard error == nil, let d = data else {
                    q.addOperation {
                        guard w.token == token else { return }
                        w.pedometerActive = false
                        w.stepCadence = nil
                    }
                    self?.pedometer.stopUpdates()
                    return
                }
                let steps = d.numberOfSteps.intValue
                let endTs = d.endDate.timeIntervalSince1970
                let liveCadence = d.currentCadence?.doubleValue
                q.addOperation {
                    guard w.token == token, w.pedometerActive else { return }
                    let cadence: Double
                    if let c = liveCadence, c.isFinite, c >= 0 {
                        cadence = c
                    } else if w.prevStepsTs > 0, endTs > w.prevStepsTs, endTs - w.prevStepsTs <= 10.0 {
                        cadence = Double(max(0, steps - w.prevSteps)) / (endTs - w.prevStepsTs)
                    } else {
                        cadence = 0.0
                    }
                    w.prevSteps = steps
                    w.prevStepsTs = endTs
                    w.stepCadence = cadence
                    w.stepCadenceTs = receivedAt
                }
            }
        }

        manager.startDeviceMotionUpdates(to: q) { motion, _ in
            guard w.token == token, let m = motion else { return }
            let now = Date().timeIntervalSince1970
            let g = m.gravity, u = m.userAcceleration, r = m.rotationRate
            let gSq = g.x * g.x + g.y * g.y + g.z * g.z
            guard gSq.isFinite, gSq > 0 else { return }

            w.samples.append(RawMotionSample(
                vx: u.x, vy: u.y, vz: u.z,
                gx: g.x, gy: g.y, gz: g.z,
                rx: r.x, ry: r.y, rz: r.z
            ))
            if w.start == 0 { w.start = now }
            let elapsed = now - w.start
            guard elapsed >= 1.0, w.samples.count >= 5 else { return }

            let sampleRateHz = max(1.0, Double(w.samples.count) / elapsed)
            let cadence: Double? = w.pedometerActive
                ? ((w.stepCadenceTs > 0 && now - w.stepCadenceTs <= 4.0) ? w.stepCadence : 0.0)
                : nil
            let second = summarizeMotionSecond(
                ts: w.start,
                samples: w.samples,
                sampleRateHz: sampleRateHz,
                relAltitudeM: w.relAltitudeM,
                stepCadence: cadence
            )
            w.resetWindow(now)
            onSecond(second)
        }
    }

    func stop() {
        manager.stopDeviceMotionUpdates()
        altimeter.stopRelativeAltitudeUpdates()
        pedometer.stopUpdates()
        let w = self.w
        queue.addOperation {
            w.resetSession(token: UUID(), initialAltitudeM: nil, hasPedometer: false)
        }
    }
}
