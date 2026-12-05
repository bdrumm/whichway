import ActivityKit
import Foundation

/// The route in progress, on the lock screen and in the Dynamic Island. Shared by the app (which starts and
/// updates it) and the WhichWayLiveActivity extension (which draws it).
struct TripActivityAttributes: ActivityAttributes {
    struct ContentState: Codable, Hashable {
        var route: String            // the line to board now, "F"
        var trainLabel: String       // "1F 1248", empty without a train in the feeds
        var boardTs: Double          // when it boards at the origin
        var arriveTs: Double         // when it gets you there
        var nextBoardTs: Double?     // the following train on this route
        var nextRoute: String?
        var changeAt: String?        // "W 4 St-Wash Sq"
        var changeRoutes: String?    // "A/C/E"
        var extraMin: Int            // minutes behind the timetable (0 under a minute and a half)
        var level: Int               // 0 quiet, 1 yellow, 2 red
        var status: String           // "train now at 7 Av · 15 min late"
        var offline: Bool
        /// The route as it stands now ("G → C at Hoyt-Schermerhorn"): it can change under the rider, while the
        /// attributes cannot, and an activity cannot be started afresh from the background.
        var routeLabel: String? = nil
        /// On the train: `route` is the line being ridden, `offAt`/`offTs` where and when the rider leaves it (the
        /// change, or the destination), `boardTs` the connection's departure when there is one (the countdown
        /// runs to it), and `presumed` that the ride is assumed from the timetable rather than felt or confirmed.
        var riding: Bool = false
        var offAt: String? = nil
        var offTs: Double? = nil
        var presumed: Bool = false
        /// A pull-away was felt but the feed has not backed it yet: not shown as a ride ("Boarding the F?"), with "On it"
        /// and "Not on the train" to settle it by hand.
        var boarding: Bool = false
        /// Stops left before the change (the change's own stop counted), while one is ahead: the first leg's whole
        /// ride before boarding, the train's progress on it once on board, 0 as it pulls in. Nil with no change ahead,
        /// where the activity shows the estimated arrival instead.
        var stopsToChange: Int? = nil
        /// On the train: a change short of or at the route's own transfer that can be made where the train is
        /// ("A/C at Jay St-MetroTech"), offered as one tap (`ChangedTrainIntent`); the sensors cannot tell two steps
        /// across the platform (or zero steps onto a standing train) from staying on.
        var changeHere: String? = nil
        /// True when `changeHere` is the route's planned transfer ("On the <NextLine> at <Station>"); nil/false for an earlier change.
        var changeHereIsPlanned: Bool? = nil
        /// Moments marked from the activity for a note, still without words (`MarkMomentIntent`): the button says so,
        /// so the rider sees the tap was taken.
        var notesMarked: Int? = nil

        /// On the train with a change ahead: when the connecting train leaves the change (the countdown runs to it).
        /// Nil with no change ahead, or no connecting train in the feeds yet (`boardTs` is then the arrival at the change).
        var connectionTs: Double? {
            guard riding, changeAt != nil, let off = offTs, boardTs > off else { return nil }
            return boardTs
        }
        /// What the countdown runs to: the train to board, on the train the connection, else getting off.
        var countdownTs: Double { riding ? (connectionTs ?? offTs ?? boardTs) : boardTs }
    }
    var originName: String
    var destName: String
    var routeLabel: String           // "F → A/C/E at W 4 St-Wash Sq"
}
