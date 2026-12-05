import ActivityKit
import AppIntents
import SwiftUI
import WidgetKit

/// The route in progress: the train to take with a live countdown, the arrival, the standing against the
/// timetable and the train's state; compact in the Dynamic Island, fuller on the lock screen and when expanded.
struct TripLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: TripActivityAttributes.self) { context in
            LockScreenView(attributes: context.attributes, state: context.state, isStale: context.isStale)
                .activityBackgroundTint(Color.black.opacity(0.55))
                .activitySystemActionForegroundColor(Color.white)
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    HStack(spacing: 6) {
                        RouteBullet(route: context.state.route, size: 26)
                        VStack(alignment: .leading, spacing: 1) {
                            if context.state.riding, let next = context.state.connectionTs, let c = context.state.changeAt {
                                Text("next \(Fmt.hhmm(next))").font(.headline)
                                Text("off \(Fmt.hhmm(context.state.offTs)) · \(c)").font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                            } else if context.state.riding, let off = context.state.offAt {
                                Text("off \(Fmt.hhmm(context.state.offTs))").font(.headline)
                                Text(off).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                            } else {
                                Text("at \(Fmt.hhmm(context.state.boardTs))").font(.headline)
                                Text(context.attributes.originName).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                            }
                        }
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Countdown(boardTs: context.state.countdownTs)
                        .font(.system(size: 26, weight: .bold, design: .rounded))
                }
                DynamicIslandExpandedRegion(.bottom) {
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 6) {
                            Text(aheadText(context.state, destName: context.attributes.destName)).font(.subheadline.weight(.semibold)).lineLimit(1)
                            Spacer()
                            ExtraBadge(state: context.state)
                            MarkMomentButton(marked: context.state.notesMarked ?? 0)
                            EndRouteButton()
                        }
                        Text(subline(context.state, isStale: context.isStale)).font(.caption2).foregroundStyle(.secondary).lineLimit(2)
                        if context.state.boarding {
                            HStack(spacing: 6) {
                                OnTheTrainButton()
                                NotOnTrainButton()
                            }
                        }
                        if context.state.riding {
                            HStack(spacing: 6) {
                                if let here = context.state.changeHere {
                                    ChangedHereButton(text: here, isPlanned: context.state.changeHereIsPlanned == true)
                                }
                                NotOnTrainButton()
                            }
                        }
                    }
                    .padding(.horizontal, 6)
                }
            } compactLeading: {
                RouteBullet(route: context.state.route, size: 20)
            } compactTrailing: {
                Countdown(boardTs: context.state.countdownTs)
                    .font(.system(size: 14, weight: .semibold, design: .rounded)).frame(maxWidth: 52)
            } minimal: {
                RouteBullet(route: context.state.route, size: 20)
            }
        }
    }

    private func subline(_ s: TripActivityAttributes.ContentState, isStale: Bool = false) -> String {
        var bits: [String] = []
        if isStale { bits.append("In tunnel · est.") }
        if s.stopsToChange != nil { bits.append("ETA \(Fmt.hhmm(s.arriveTs))") }
        if s.riding, let c = s.changeAt, let r = s.changeRoutes { bits.append("then the \(r) at \(Fmt.hhmm(s.boardTs)) from \(c)") }
        if !s.status.isEmpty { bits.append(s.status) }
        if let n = s.nextBoardTs { bits.append("next at \(Fmt.hhmm(n))") }
        if s.offline && !isStale { bits.append("offline") }
        return bits.joined(separator: " · ")
    }
}

/// What is ahead of the rider: the stops left to the change while one is ahead, else the estimated arrival.
func aheadText(_ s: TripActivityAttributes.ContentState, destName: String) -> String {
    guard let c = s.changeAt, let n = s.stopsToChange else { return "ETA \(Fmt.hhmm(s.arriveTs)) at \(destName)" }
    if n == 0 { return s.riding ? "Arriving at \(c)" : "Change at \(c)" }
    return "\(n) stop\(n == 1 ? "" : "s") to \(c)"
}

/// Counts down to the boarding time (on the train, the connection's) on its own, no updates needed; sits at 0:00
/// once it has passed.
struct Countdown: View {
    let boardTs: Double

    var body: some View {
        let board = Date(timeIntervalSince1970: boardTs)
        if board > Date() {
            Text(timerInterval: Date()...board, countsDown: true, showsHours: false).monospacedDigit().multilineTextAlignment(.trailing)
        } else {
            Text("0:00").monospacedDigit()
        }
    }
}

/// On the train: the rider says the ride the phone detected is not one (`NotOnTrainIntent`, run by the app).
struct NotOnTrainButton: View {
    var body: some View {
        Button(intent: NotOnTrainIntent()) {
            Label("Not on the train", systemImage: "xmark.circle").font(.caption.weight(.semibold))
        }
        .buttonStyle(.bordered).tint(.white)
    }
}

/// Boarding: a pull-away felt and not yet backed by the feed; the rider says they are on the train (`OnTheTrainIntent`).
struct OnTheTrainButton: View {
    var body: some View {
        Button(intent: OnTheTrainIntent()) {
            Label("On it", systemImage: "checkmark.circle").font(.caption.weight(.semibold))
        }
        .buttonStyle(.borderedProminent).tint(.green)
    }
}

/// On the train, approaching or at a transfer (earlier or planned): the rider says they changed there (`ChangedTrainIntent`).
struct ChangedHereButton: View {
    let text: String
    var isPlanned: Bool = false

    var body: some View {
        Button(intent: ChangedTrainIntent()) {
            Label(isPlanned ? "On the \(text)" : "Changed to the \(text)",
                  systemImage: isPlanned ? "tram.fill" : "arrow.left.arrow.right")
                .font(.caption.weight(.semibold)).lineLimit(1)
        }
        .buttonStyle(.borderedProminent).tint(.green)
    }
}

/// Marks this moment for a note on how the app behaved (`MarkMomentIntent`); the words follow in the app. Small, beside
/// the arrival, so it fits before and on the train alike.
struct MarkMomentButton: View {
    let marked: Int

    var body: some View {
        Button(intent: MarkMomentIntent()) {
            Label(marked > 0 ? "\(marked)" : "Note", systemImage: marked > 0 ? "flag.fill" : "square.and.pencil")
                .font(.caption2.weight(.semibold)).labelStyle(.titleAndIcon).lineLimit(1)
        }
        .buttonStyle(.bordered).tint(.white)
        .accessibilityLabel(marked > 0 ? "Marked \(marked) for a note; mark this moment too" : "Mark this moment for a note")
    }
}

/// Ends the route (`EndRouteIntent`): on the activity in every phase, so the rider can always close a route the phone
/// thinks is still going (Nov 9 evening: "still on the train" long after the ride, and no way to say so from the lock screen).
struct EndRouteButton: View {
    var body: some View {
        Button(intent: EndRouteIntent()) {
            Label("End", systemImage: "stop.circle").font(.caption2.weight(.semibold)).labelStyle(.titleAndIcon).lineLimit(1)
        }
        .buttonStyle(.bordered).tint(.white)
        .accessibilityLabel("End the route")
    }
}

struct ExtraBadge: View {
    let state: TripActivityAttributes.ContentState

    var body: some View {
        if state.extraMin > 0 {
            Text("+\(state.extraMin) min")
                .font(.caption.weight(.semibold))
                .foregroundStyle(state.level >= 2 ? Color.red : (state.level == 1 ? Color.yellow : Color.secondary))
        }
    }
}

struct LockScreenView: View {
    let attributes: TripActivityAttributes
    let state: TripActivityAttributes.ContentState
    var isStale: Bool = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if state.riding {
                // on the train: the line, where the rider gets off it, and both alighting + connection times when changing
                HStack(alignment: .center, spacing: 6) {
                    Text("On the").font(.subheadline).foregroundStyle(.secondary)
                    RouteBullet(route: state.route, size: 26)
                    if state.presumed {
                        Text("· est.").font(.caption.weight(.medium)).foregroundStyle(.secondary)
                    }
                    if let next = state.connectionTs {
                        Text("off \(Fmt.hhmm(state.offTs)) · next \(Fmt.hhmm(next))").font(.headline.bold()).lineLimit(1).minimumScaleFactor(0.75)
                    } else {
                        Text("off \(Fmt.hhmm(state.offTs))").font(.title3.bold()).lineLimit(1).minimumScaleFactor(0.8)
                    }
                    Spacer()
                    Countdown(boardTs: state.countdownTs).font(.system(size: 30, weight: .bold, design: .rounded))
                }
                if let off = state.offAt {
                    HStack(spacing: 6) {
                        if let c = state.changeAt, let r = state.changeRoutes, off == c {
                            Text("Change at \(c) to the \(r) at \(Fmt.hhmm(state.boardTs))").font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        } else {
                            Text("Get off at \(off)").font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        }
                    }
                }
            } else {
                HStack(alignment: .center, spacing: 8) {
                    Text(state.boarding ? "Boarding the" : "Take the").font(.subheadline).foregroundStyle(.secondary)
                    RouteBullet(route: state.route, size: 26)
                    Text("at \(Fmt.hhmm(state.boardTs))").font(.title3.bold())
                    Spacer()
                    Countdown(boardTs: state.boardTs).font(.system(size: 30, weight: .bold, design: .rounded))
                }
            }
            if let n = state.nextBoardTs {
                HStack(spacing: 6) {
                    if let r = state.nextRoute, r != state.route { RouteBullet(route: r, size: 14) }
                    Text("Next at \(Fmt.hhmm(n))").font(.caption).foregroundStyle(.tertiary)
                }
            }
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(aheadText(state, destName: attributes.destName)).font(.headline).lineLimit(1).minimumScaleFactor(0.8)
                Spacer()
                if state.stopsToChange != nil {
                    Text("ETA \(Fmt.hhmm(state.arriveTs))").font(.subheadline.weight(.semibold)).foregroundStyle(.secondary)
                }
                ExtraBadge(state: state)
                MarkMomentButton(marked: state.notesMarked ?? 0)
                EndRouteButton()
            }
            Text(detail).font(.caption).foregroundStyle(.secondary).lineLimit(2)
            if state.boarding {
                HStack(spacing: 8) {
                    OnTheTrainButton()
                    NotOnTrainButton()
                }
            }
            if state.riding {
                HStack(spacing: 8) {
                    if let here = state.changeHere {
                        ChangedHereButton(text: here, isPlanned: state.changeHereIsPlanned == true)
                    }
                    NotOnTrainButton()
                }
            }
        }
        .padding(14)
    }

    private var detail: String {
        var bits: [String] = []
        if isStale { bits.append("In tunnel · est.") }
        if !state.trainLabel.isEmpty { bits.append(state.trainLabel) }
        if !state.status.isEmpty { bits.append(state.status) }
        if !state.riding, let c = state.changeAt, let r = state.changeRoutes { bits.append("change to the \(r) at \(c)") }
        if state.offline && !isStale { bits.append("offline, times from saved data") }
        return bits.isEmpty ? (state.routeLabel ?? attributes.routeLabel) : bits.joined(separator: " · ")
    }
}
