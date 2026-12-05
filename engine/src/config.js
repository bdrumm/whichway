// The feeds and the constants the collector runs on, as mta_delay_insights/config.py and the Python collector have them.

export const RT_BASE = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds";

export const FEEDS = {
  "1234567S": "nyct%2Fgtfs",
  ace: "nyct%2Fgtfs-ace",
  bdfm: "nyct%2Fgtfs-bdfm",
  g: "nyct%2Fgtfs-g",
  jz: "nyct%2Fgtfs-jz",
  nqrw: "nyct%2Fgtfs-nqrw",
  l: "nyct%2Fgtfs-l",
  si: "nyct%2Fgtfs-si",
};
export const FEED_KEYS = Object.keys(FEEDS);
export const ALERTS_PATH = "camsys%2Fsubway-alerts.json";

export const feedUrl = (key, base = RT_BASE) => `${base}/${FEEDS[key]}`;
export const alertsUrl = (base = RT_BASE) => `${base}/${ALERTS_PATH}`;

export const POLL_SEC = 30;             // ArrivalTracker.poll_interval_sec
export const VANISH_SLACK_SEC = 120;    // ArrivalTracker.vanish_slack_sec
export const HOLD_SEC = 150;            // dwells.HOLD_SEC: stopped this long at a station = holding
export const SAMPLE_STOPS_AHEAD = [1, 2, 3, 5, 8, 12];   // arrivals.SAMPLE_STOPS_AHEAD
export const ALERTS_EVERY_N_POLLS = 4;  // the alerts JSON every 4th poll (2 min), as the Mac server
export const SEGMENT_FORGET_SEC = 3600; // a trip unseen this long leaves the segment tracker (not in the Python; emission-neutral)
export const FETCH_TIMEOUT_MS = 10000;

// The column lists of mta_delay_insights/storage/db.py and collect/dwells.py, in order: the CSV headers.
export const ARRIVAL_COLUMNS = [
  "trip_key", "trip_id", "route_id", "start_date", "direction", "stop_id", "arrival_ts",
  "departure_ts", "source", "first_seen_ts", "last_seen_ts", "first_pred_ts", "n_predictions",
  "pred_drift_sec", "confidence", "train_id", "sched_track", "actual_track",
];
export const ETA_SAMPLE_COLUMNS = ["trip_key", "route_id", "stop_id", "at_stop", "at_ts", "stops_ahead", "eta_ts"];
export const DWELL_COLUMNS = ["trip_key", "route_id", "direction", "stop_id", "stopped_from_ts", "stopped_to_ts", "dwell_sec", "polls"];
export const SEGMENT_RUN_COLUMNS = ["trip_key", "route_id", "direction", "from_stop", "to_stop", "depart_ts", "arrive_ts", "run_sec"];
export const SNAPSHOT_COLUMNS = ["feed", "fetched_at", "feed_ts", "n_trip_updates", "n_vehicles", "n_arrivals_emitted"];
export const ALERT_COLUMNS = [
  "alert_id", "alert_type", "planned", "cause_category", "created_at", "updated_at",
  "active_start", "active_end", "routes", "stops", "header", "description", "last_seen_ts",
];
// integer-valued columns, written without a decimal point (pandas reads them as int64, as the store has them)
export const INT_COLUMNS = new Set(["n_predictions", "polls", "stops_ahead", "n_trip_updates", "n_vehicles", "n_arrivals_emitted"]);
