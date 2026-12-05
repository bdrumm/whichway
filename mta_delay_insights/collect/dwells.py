"""Dwell-time estimates from vehicle positions.

The NYCT vehicle feed reports ``STOPPED_AT`` a stop while the train is in the
station. Polling every ~30 s gives a lower bound on each dwell (first poll seen
stopped to last poll seen stopped); averaged over many trains per stop and
hour it is a usable crowding / holding signal, and the transition times are a
second, independent estimate of arrival and departure.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from ..storage.db import DWELL_COLUMNS

HOLD_SEC = 150.0                # stopped this long at a station = holding (a normal dwell is 30-60 s)
VEHICLE_TS_MAX_PAST_SEC = 1800.0
VEHICLE_TS_MAX_FUTURE_SEC = 60.0
MAX_POLL_GAP_SEC = 180.0        # split/close holds across poll gaps longer than this (e.g. Mac sleep)
MISSED_VP_GRACE = 2             # tolerate this many consecutive missed VP polls before closing a dwell
SEGMENT_MIN_RUN_SEC = 10.0
SEGMENT_MAX_RUN_SEC = 3600.0
SEGMENT_FORGET_SEC = 3600.0


@dataclass
class _Stop:
    route_id: str | None
    direction: str | None
    stop_id: str
    first_ts: float
    last_ts: float
    polls: int = 1
    missed: int = 0


@dataclass
class DwellTracker:
    """Dwells at the stops of interest, plus every *hold* (dwell >= ``hold_sec``) anywhere on the network."""

    stops_of_interest: set[str] | None = None
    hold_sec: float | None = HOLD_SEC
    missed_grace: int = MISSED_VP_GRACE
    max_gap_sec: float = MAX_POLL_GAP_SEC
    state: dict[str, _Stop] = field(default_factory=dict)
    last_poll_ts: float | None = None

    @staticmethod
    def trip_key(trip_id: str, start_date: str | None) -> str:
        return f"{start_date or ''}|{trip_id}"

    def _keep(self, out: list[dict]) -> pd.DataFrame:
        rows = [d for d in out if self.stops_of_interest is None or d["stop_id"] in self.stops_of_interest
                or (self.hold_sec is not None and d["dwell_sec"] >= self.hold_sec)]
        return pd.DataFrame(rows, columns=DWELL_COLUMNS)

    def update(self, vehicles: pd.DataFrame, snapshot_ts: float) -> pd.DataFrame:
        out: list[dict] = []
        # Close all open dwells before processing if there was a long poll gap (e.g. Mac sleep).
        if self.last_poll_ts is not None and snapshot_ts - self.last_poll_ts > self.max_gap_sec:
            for key in list(self.state):
                out.append(self._emit(key, self.state.pop(key)))
        self.last_poll_ts = snapshot_ts
        seen: set[str] = set()
        if vehicles is not None and not vehicles.empty:
            for r in vehicles.itertuples(index=False):
                key = self.trip_key(r.trip_id, None if pd.isna(r.start_date) else r.start_date)
                seen.add(key)
                stopped = (r.current_status == "STOPPED_AT") and isinstance(r.stop_id, str) and bool(r.stop_id)
                raw_ts = float(r.vehicle_ts) if r.vehicle_ts is not None and not pd.isna(r.vehicle_ts) else None
                if raw_ts is None or raw_ts < snapshot_ts - VEHICLE_TS_MAX_PAST_SEC or raw_ts > snapshot_ts + VEHICLE_TS_MAX_FUTURE_SEC:
                    ts = snapshot_ts
                else:
                    ts = min(raw_ts, snapshot_ts)
                cur = self.state.get(key)
                if stopped:
                    if cur is not None and cur.stop_id == r.stop_id and snapshot_ts - cur.last_ts <= self.max_gap_sec:
                        cur.last_ts = max(cur.last_ts, snapshot_ts)
                        cur.polls += 1
                        cur.missed = 0
                        continue
                    if cur is not None:
                        out.append(self._emit(key, cur))
                    self.state[key] = _Stop(r.route_id, r.direction, r.stop_id, ts, snapshot_ts)
                elif cur is not None:
                    out.append(self._emit(key, cur))
                    del self.state[key]
        for key in list(self.state):
            if key not in seen:
                cur = self.state[key]
                cur.missed += 1
                if cur.missed > self.missed_grace or snapshot_ts - cur.last_ts > self.max_gap_sec:
                    out.append(self._emit(key, self.state.pop(key)))
        return self._keep(out)

    def flush(self) -> pd.DataFrame:
        """Emit and clear all in-progress dwells/holds (call at the end of a bounded collection run)."""
        out = [self._emit(key, self.state.pop(key)) for key in list(self.state)]
        return self._keep(out)

    @staticmethod
    def _emit(key: str, s: _Stop) -> dict:
        return {"trip_key": key, "route_id": s.route_id, "direction": s.direction, "stop_id": s.stop_id,
                "stopped_from_ts": s.first_ts, "stopped_to_ts": s.last_ts, "dwell_sec": max(0.0, s.last_ts - s.first_ts), "polls": s.polls}


SEGMENT_RUN_COLUMNS = ["trip_key", "route_id", "direction", "from_stop", "to_stop", "depart_ts", "arrive_ts", "run_sec"]


@dataclass
class _Obs:
    status: str
    stop_id: str
    ts: float
    last_stopped: str | None = None
    seen_ts: float = 0.0


@dataclass
class SegmentTracker:
    """Realized inter-station running times from vehicle state transitions.

    The NYCT feed has no GPS or speed, but a vehicle's timestamp is the moment it entered its current state:
    ``IN_TRANSIT_TO X`` stamped at departure from the previous stop, ``STOPPED_AT X`` stamped at arrival. Seeing
    the transit state and then the stop gives the segment's run time at feed precision, not poll precision.
    When the vehicle upgrades ``IN_TRANSIT_TO X -> INCOMING_AT X -> STOPPED_AT X``, the original ``IN_TRANSIT_TO``
    departure timestamp is preserved rather than overwritten by the approach timestamp."""

    forget_sec: float | None = SEGMENT_FORGET_SEC
    state: dict[str, _Obs] = field(default_factory=dict)

    @staticmethod
    def trip_key(trip_id: str, start_date: str | None) -> str:
        return f"{start_date or ''}|{trip_id}"

    def update(self, vehicles: pd.DataFrame, snapshot_ts: float) -> pd.DataFrame:
        rows = []
        if vehicles is not None and not vehicles.empty:
            for r in vehicles.itertuples(index=False):
                stop = r.stop_id if isinstance(r.stop_id, str) else None
                ts = float(r.vehicle_ts) if r.vehicle_ts is not None and not pd.isna(r.vehicle_ts) else None
                if not stop or ts is None or ts < snapshot_ts - VEHICLE_TS_MAX_PAST_SEC or ts > snapshot_ts + VEHICLE_TS_MAX_FUTURE_SEC:
                    continue
                status = r.current_status if isinstance(r.current_status, str) else "IN_TRANSIT_TO"
                key = self.trip_key(r.trip_id, None if pd.isna(r.start_date) else r.start_date)
                prev = self.state.get(key)
                if prev is not None and status == "STOPPED_AT" and prev.status == "IN_TRANSIT_TO" \
                        and prev.stop_id == stop and prev.last_stopped and prev.last_stopped != stop:
                    run_sec = ts - prev.ts
                    if SEGMENT_MIN_RUN_SEC <= run_sec <= SEGMENT_MAX_RUN_SEC:
                        rows.append({"trip_key": key, "route_id": r.route_id, "direction": r.direction,
                                     "from_stop": prev.last_stopped, "to_stop": stop,
                                     "depart_ts": prev.ts, "arrive_ts": ts, "run_sec": run_sec})
                # Preserve the original IN_TRANSIT_TO depart_ts across repeated IN_TRANSIT_TO or INCOMING_AT polls for the same stop.
                if status in ("IN_TRANSIT_TO", "INCOMING_AT") and prev is not None and prev.status == "IN_TRANSIT_TO" and prev.stop_id == stop:
                    prev.seen_ts = snapshot_ts
                    continue
                last_stopped = prev.last_stopped if prev is not None else None
                if status == "STOPPED_AT":
                    last_stopped = stop
                elif prev is not None and prev.status == "STOPPED_AT" and prev.stop_id != stop:
                    last_stopped = prev.stop_id
                self.state[key] = _Obs(status, stop, ts, last_stopped, snapshot_ts)
        if self.forget_sec:
            for key in [k for k, obs in self.state.items() if snapshot_ts - obs.seen_ts > self.forget_sec]:
                del self.state[key]
        return pd.DataFrame(rows, columns=SEGMENT_RUN_COLUMNS)
