"""EV measurements shared by stored reads, push, command status and cache restore."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .http import CloudError
from .telemetry import Scalar, coordinates, ev_extras, number

CHARGE_STATES = {
    "active": "charging",
    "charging": "charging",
    "unconnected": "not_connected",
    "disconnected": "not_connected",
    "not_charging": "not_charging",
    "paused": "paused",
    "complete": "complete",
    "completed": "complete",
    "charge_complete": "complete",
}
IGNITION_STATES = ("off", "on")


PLUG_STATES = {
    "connected": "connected",
    "connect": "connected",
    "plugged": "connected",
    "disconnected": "disconnected",
    "disconnect": "disconnected",
    "unconnected": "disconnected",
    "unplugged": "disconnected",
}


def nonnegative(value: Any) -> float | None:
    numeric = number(value)
    return numeric if numeric is not None and numeric >= 0 else None


@dataclass(frozen=True)
class Metrics:
    battery: float | None
    range_km: float | None
    charge_state: str | None
    plug_status: str | None = None
    charge_limit: float | None = None
    battery_capacity: float | None = None
    charge_mode: str | None = None
    odometer: float | None = None
    extra: dict[str, Scalar] = field(default_factory=dict)
    location: tuple[float, float] | None = None

    @property
    def ignition(self) -> str | None:
        value = self.extra.get("ign")
        if isinstance(value, str) and (state := value.strip().lower()) in IGNITION_STATES:
            return state
        return None

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "Metrics":
        battery = nonnegative(record.get("soc"))
        if battery is not None and battery > 100:
            battery = None
        range_km = nonnegative(record.get("ravg"))
        state = record.get("cstate")
        charge_state = CHARGE_STATES.get(state.strip().lower()) if isinstance(state, str) else None
        plug = record.get("cplug")
        plug_status = PLUG_STATES.get(plug.strip().lower()) if isinstance(plug, str) else None
        limit = nonnegative(record.get("tcl"))
        mode = record.get("cmode")
        extra = ev_extras(record)
        location = coordinates(record)
        if not any(
            value is not None for value in (battery, range_km, charge_state, plug_status, limit)
        ) and not (extra or location):
            raise CloudError(stage="charging", reason="missing_metrics")
        return cls(
            battery,
            range_km,
            charge_state,
            plug_status,
            limit if limit is not None and 0 < limit <= 100 else None,
            nonnegative(record.get("kwh")),
            mode.strip() if isinstance(mode, str) and 0 < len(mode.strip()) <= 50 else None,
            nonnegative(record.get("odo")),
            extra,
            location,
        )


def reported_time(fields: dict) -> float | None:
    """Compare GM measurement times, never the time a notification was delivered."""
    epoch = number(fields.get("utc"))
    if epoch is not None and epoch > 0:
        return epoch / 1000 if epoch >= 100_000_000_000 else epoch
    stamp = fields.get("ts")
    if isinstance(stamp, str):
        try:
            parsed = datetime.fromisoformat(stamp)
            if parsed.tzinfo is not None:
                return parsed.timestamp()
        except ValueError, OverflowError, OSError:
            pass
    return None


def validated_fields(record: dict) -> dict:
    """Keep only recognized measurements, including partial status results."""
    fields: dict[str, Any] = ev_extras(record)
    for key, states in (("cstate", CHARGE_STATES), ("cplug", PLUG_STATES), ("ign", IGNITION_STATES)):
        raw = fields.get(key)
        if not isinstance(raw, str) or raw.strip().lower() not in states:
            fields.pop(key, None)
    for key in (
        "soc",
        "ravg",
        "tcl",
        "odo",
        "kwh",
        "lifekwh",
        "tripodo",
        "meterkwh",
        "tripcons",
        "lifecons",
        "disMinSoc",
    ):
        value = number(fields.get(key))
        if (
            value is None
            or value < 0
            or (key in {"soc", "tcl", "disMinSoc"} and value > 100)
            or (key == "tcl" and not value)
        ):
            fields.pop(key, None)
    if "temp" in fields and number(fields["temp"]) is None:
        del fields["temp"]
    if location := coordinates(record):
        fields["lat"], fields["lng"] = location
    return fields


def merge_ev_record(current: Metrics | None, fields: dict) -> Metrics:
    """Preserve missing measurements and never roll a newer GPS fix back."""
    previous = current.extra if current else {}
    # utc and ts describe the same sample. Leaving an old utc in place
    # would hide a newer ts because reported_time prefers the numeric clock.
    replaced = {"utc", "ts"} if reported_time(fields) is not None else set()
    merged = {key: value for key, value in previous.items() if key not in replaced}
    merged.update(fields)
    old_fix, new_fix = number(previous.get("gpsutc")), number(fields.get("gpsutc"))
    older_fix = old_fix is not None and new_fix is not None and new_fix < old_fix
    if current and current.location and ("lat" not in fields or older_fix):
        merged["lat"], merged["lng"] = current.location
        for key in ("gpsutc", "gpsspd"):
            merged.pop(key, None)
            if key in previous:
                merged[key] = previous[key]
    return Metrics.from_record(merged)
