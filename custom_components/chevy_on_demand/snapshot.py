"""Vehicle readings and their fetch times, with a local cache format."""

from dataclasses import asdict, dataclass, field
from typing import Any

from homeassistant.util import dt as dt_util

from .digital_twin import EV_KEYS, HEALTH_KEYS, Reading, restore_readings, timestamp
from .ev_metrics import Metrics, reported_time
from .http import CloudError
from .telemetry import (
    FIELD_NAME,
    Scalar,
    VehicleHealth,
    diagnostic_name,
    number,
    scalar,
)
from .vehicle import GM_ONE_TARGET, Command, ControlSupport
from .vehicle_details import clean_details


@dataclass
class Snapshot:
    metrics: Metrics | None = None
    health: VehicleHealth = field(default_factory=VehicleHealth)
    capability: ControlSupport = field(default_factory=ControlSupport)
    errors: dict[str, str] = field(default_factory=dict)
    completed_reads: int = 0
    fetched_at: dict[str, str] = field(default_factory=dict)
    cached_sources: set[str] = field(default_factory=set)
    ev_source: str | None = None
    polled_health: dict[str, str] = field(default_factory=dict)
    twin: dict[str, Reading] = field(default_factory=dict)
    last_trip: Reading | None = None
    ev_times: dict[str, float] = field(default_factory=dict)

    def note_partial_ev(self, fields: dict, received: str) -> None:
        """A battery-only push must not advance the ignition or range clock."""
        if self.metrics:
            previous = reported_time(self.metrics.extra) or timestamp(self.fetched_at.get("charging"))
            if previous:
                for key in EV_KEYS:
                    if getattr(self.metrics, key) is not None:
                        self.ev_times.setdefault(key, previous)
        stamp = reported_time(fields) or timestamp(received)
        if stamp:
            for key, name in EV_KEYS.items():
                if name in fields:
                    self.ev_times[key] = stamp

    def _ev_time(self, key: str) -> float:
        if not self.metrics:
            return 0
        extra = self.metrics.extra
        fallback = reported_time(extra) or timestamp(self.fetched_at.get("charging")) or 0
        if key == "location" and self.metrics.location:
            return timestamp(extra.get("gpsutc")) or fallback
        if key in EV_KEYS and getattr(self.metrics, key) is not None:
            return self.ev_times.get(key, fallback)
        return 0

    def ev_sample(self, key: str) -> tuple[Scalar, float]:
        if row := self.twin.get(key):
            return row.value, row.reported
        return getattr(self.metrics, key, None), self._ev_time(key)

    def unplug_supersedes_charge(self) -> bool:
        """Keep the raw GM state intact and resolve only a strictly newer unplug."""
        plug, unplugged_at = self.ev_sample("plug_status")
        state, reported = self.ev_sample("charge_state")
        return (
            plug == "disconnected" and state not in (None, "not_connected")
            and 0 < reported < unplugged_at <= dt_util.utcnow().timestamp() + 300
        )

    def observe_trip(self, trip: Reading | None) -> bool:
        """Track session ends separately from live odometer updates."""
        if trip is None or trip.reported > dt_util.utcnow().timestamp():
            return False
        previous = self.last_trip
        if previous and (trip.reported <= previous.reported or trip.value < previous.value):
            return False
        self.last_trip = trip
        return True

    def _health_time(self, key: str) -> float:
        if key not in HEALTH_KEYS or key not in self.health.readings:
            return 0
        clocks = [
            timestamp(row.get("cts")) or 0 for label, row in self.health.fields.items()
            if label.rsplit("/", 1)[-1].upper().replace(" ", "_") == HEALTH_KEYS[key]
        ]
        fetched = self.polled_health.get(key, self.fetched_at.get("health"))
        return max(clocks, default=0) or timestamp(fetched) or 0

    def ev_odometer(self) -> float | None:
        """Return the winning EV distance, or None to use the health sensor."""
        ev = self.metrics.odometer if self.metrics else None
        health = self.health.readings.get("odometer")
        if ev is None or health is None:
            return ev
        # Both readings are cumulative kilometres. A later fetch can still
        # contain pre-trip diagnostics, so use clocks only for equal distances.
        if (ev, self._ev_time("odometer")) > (health, self._health_time("odometer")):
            return ev
        return None

    def _merge_trip_odometer(self, new: Reading | None) -> bool:
        """Keep a higher trip-end distance until a direct reading catches up."""
        key = "odometer"
        distance = self.ev_odometer()
        if distance is None:
            distance = self.health.readings.get(key, 0)
            reported = self._health_time(key)
        else:
            reported = self._ev_time(key)

        previous = self.twin.get(key)
        if previous and (previous.value, previous.reported) <= (distance, reported):
            del self.twin[key]
        if not new or new.reported <= reported or new.value < distance:
            return False
        if previous and (new.reported <= previous.reported or new.value < previous.value):
            return False
        self.twin[key] = new
        return True

    def merge_twin(self, readings: dict[str, Reading]) -> list[str]:
        """Keep only winning samples. Prefer the direct source on equal clocks."""
        updated = []
        for key in self.twin.keys() | readings.keys():
            if key == "odometer":
                if self._merge_trip_odometer(readings.get(key)):
                    updated.append(key)
                continue
            base_time = max(self._ev_time(key), self._health_time(key))
            previous = self.twin.get(key)
            if previous and previous.reported <= base_time:
                del self.twin[key]
            if (new := readings.get(key)) is None or new.reported <= base_time:
                continue
            if previous and new.reported <= previous.reported:
                continue
            self.twin[key] = new
            updated.append(key)
        return sorted(updated)

    def freshness(self, source: str) -> dict[str, Scalar]:
        if source not in self.fetched_at:
            return {}
        attributes = {"fetched_at": self.fetched_at[source], "cached": source in self.cached_sources}
        if source == "charging" and self.ev_source:
            attributes["source"] = self.ev_source
        return attributes

    def as_cache(self) -> dict[str, Any]:
        data: dict[str, Any] = {"fetched_at": self.fetched_at}
        if self.twin:
            data["digital_twin"] = {key: asdict(row) for key, row in self.twin.items()}
        if self.last_trip:
            data["last_trip"] = asdict(self.last_trip)
        if self.ev_times:
            data["ev_times"] = self.ev_times
        if self.metrics is not None:
            record = dict(self.metrics.extra)
            if self.metrics.location is not None:
                record["lat"], record["lng"] = self.metrics.location
            data["charging"] = record
            if self.ev_source:
                data["ev_source"] = self.ev_source
        if "health" in self.fetched_at:
            data["health"] = asdict(self.health)
            if self.polled_health:
                data["polled_health"] = self.polled_health
        if "controls" in self.fetched_at:
            data["controls"] = asdict(self.capability)
        return data

    @classmethod
    def from_cache(cls, data: Any, *, include_ev: bool) -> "Snapshot | None":
        if not isinstance(data, dict) or not isinstance(timestamps := data.get("fetched_at"), dict):
            return None

        snapshot = cls()
        for source in ("charging", "health", "controls"):
            if source == "charging" and not include_ev:
                continue
            record, stamp = data.get(source), timestamps.get(source)
            if not isinstance(record, dict) or not isinstance(stamp, str):
                continue
            try:
                timestamp = dt_util.parse_datetime(stamp)
                if timestamp is None or timestamp.tzinfo is None:
                    continue
                if source == "charging":
                    snapshot.metrics = Metrics.from_record(record)
                    origin = data.get("ev_source", "push" if data.get("ev_from_push") is True else None)
                    if origin in ("push", "status_poll", "command_response"):
                        snapshot.ev_source = origin
                elif source == "health":
                    if not all(isinstance(record.get(key), dict) for key in ("readings", "groups", "fields")):
                        continue
                    snapshot.health = VehicleHealth(
                        {key: value for key, raw in record["readings"].items() if (value := number(raw)) is not None},
                        _cached_diagnostics(record["groups"]),
                        _cached_diagnostics(record["fields"]),
                    )
                    if isinstance(polled := data.get("polled_health"), dict):
                        snapshot.polled_health = {
                            key: time for key, time in polled.items()
                            if key in snapshot.health.readings and isinstance(time, str)
                            and (parsed := dt_util.parse_datetime(time)) and parsed.tzinfo
                        }
                else:
                    controls, advertised = record.get("controls"), record.get("advertised")
                    if not isinstance(controls, dict) or not isinstance(advertised, dict):
                        continue
                    unsupported = record.get("unsupported_routes", [])
                    legacy = record.get("legacy_actions", [])
                    missing = record.get("missing_routes", [])
                    permission = record.get("ev_default_chrg")
                    snapshot.capability = ControlSupport(
                        {command: status for command in Command if isinstance(status := controls.get(command.value), str)},
                        {name: status for name, status in advertised.items() if FIELD_NAME.fullmatch(name) and isinstance(status, str)},
                        tuple(name for name in unsupported if isinstance(name, str) and FIELD_NAME.fullmatch(name))
                        if isinstance(unsupported, (list, tuple)) else (),
                        tuple(command for command in Command if command.value in legacy)
                        if isinstance(legacy, (list, tuple)) else (),
                        details=clean_details(record.get("details")),
                        # A cached 0.5.14 route must never suggest a future v3 write.
                        charge_limit_route=GM_ONE_TARGET if controls.get(Command.SET_LIMIT.value) == "eligible" else None,
                        ev_default_chrg=permission if permission in ("enabled", "disabled") else "unknown",
                        missing_routes=tuple(name for name in missing if isinstance(name, str) and name in advertised
                                             and FIELD_NAME.fullmatch(name)) if isinstance(missing, (list, tuple)) else (),
                    )
            except (ValueError, CloudError):
                continue
            snapshot.fetched_at[source] = timestamp.isoformat()
        snapshot.cached_sources = set(snapshot.fetched_at)
        if include_ev:
            now = dt_util.utcnow().timestamp()
            if isinstance(times := data.get("ev_times"), dict):
                snapshot.ev_times = {
                    key: stamp for key, raw in times.items() if key in EV_KEYS
                    and (stamp := number(raw)) is not None and 946684800 <= stamp <= now + 300
                }
            snapshot.twin = restore_readings(data.get("digital_twin"), now)
            saved_trip = restore_readings({"odometer": data.get("last_trip")}, now)
            snapshot.observe_trip(saved_trip.get("odometer"))
            snapshot.merge_twin({})
        return snapshot if snapshot.cached_sources or snapshot.twin or snapshot.last_trip else None


def _cached_diagnostics(records: dict[str, Any]) -> dict[str, dict[str, Scalar]]:
    return {
        name: {
            key: value for key in ("value", "uom", "status", "statusColor", "cts")
            if (value := scalar(row.get(key))) is not None
        }
        for name, row in records.items()
        if isinstance(row, dict) and isinstance(name, str)
        and all(diagnostic_name(part) for part in name.split("/"))
    }
