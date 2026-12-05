// mta_delay_insights/sources/gtfs_static.py: direction_from_stop_id, direction_from_trip_id; the trackers' trip key.

export function directionFromStopId(stopId) {
  if (stopId && (stopId.endsWith("N") || stopId.endsWith("S"))) return stopId[stopId.length - 1];
  return null;
}

/** MTA trip ids end in ``..N03R`` / ``..S03R``; the letter after the last ``..`` is the direction. */
export function directionFromTripId(tripId) {
  const i = (tripId || "").lastIndexOf("..");
  if (i < 0) return null;
  const tail = tripId.slice(i + 2);
  if (tail && (tail[0] === "N" || tail[0] === "S")) return tail[0];
  return null;
}

export const direction = (tripId, stopId) => directionFromStopId(stopId || "") || directionFromTripId(tripId);

/** ``f"{start_date or ''}|{trip_id}"`` */
export const tripKey = (tripId, startDate) => `${startDate || ""}|${tripId}`;
