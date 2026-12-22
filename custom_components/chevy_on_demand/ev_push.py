"""Validate EV measurements before using them independently of payload capture."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .payload import decode_silent_content
from .telemetry import coordinates, ev_extras, number
from .vehicle import CHARGE_STATES, IGNITION_STATES, PLUG_STATES, Metrics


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
        except (ValueError, OverflowError, OSError):
            pass
    return None


@dataclass(frozen=True, repr=False)
class EVResponse:
    ref: str | None
    success: bool
    fields: dict | None


def ev_response(payload: dict, vin: str, vehicle_id: str | None, now: datetime) -> EVResponse | None:
    """Check vehicle identity before accepting a command result or measurements."""
    data = payload.get("data")
    if (not isinstance(data, dict) or data.get("eventCode") != "EV_COMMAND_RESPONSE"
            or data.get("serviceCode") != "SILENT_PUSH" or data.get("vin") != vin):
        return None
    content = decode_silent_content(data.get("silentContent"))
    if not isinstance(content, dict) or not isinstance(content.get("success"), bool):
        return None
    ref = content.get("ref")
    if not isinstance(ref, str) or not ref.strip() or len(ref) > 128:
        ref = None
    success = content["success"]
    results = content.get("results")
    if results is None or results == []:
        return EVResponse(ref, success, None)
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        return None
    record = results[0]
    identifier = record.get("vehicleId")
    if record.get("vin", vin) != vin or (vehicle_id and identifier is not None and identifier != vehicle_id):
        return None
    if not success or not isinstance(identifier, str) or not identifier.strip():
        return EVResponse(ref, success, None)
    return EVResponse(ref, success, _measurements(record, now))


def _measurements(record: dict, now: datetime) -> dict | None:
    # A command acknowledgement alone is not telemetry. A bad future time must
    # not prevent subsequent genuine measurements from updating the vehicle.
    stamp = reported_time(record)
    soc = number(record.get("soc"))
    if stamp is None or not 946684800 <= stamp <= now.timestamp() + 300 or soc is None or not 0 <= soc <= 100:
        return None
    fields = validated_fields(record)
    return fields if "soc" in fields and reported_time(fields) is not None else None


def validated_fields(record: dict) -> dict:
    """Keep only recognized measurements, including partial status results."""
    fields: dict[str, Any] = ev_extras(record)
    for key, states in (("cstate", CHARGE_STATES), ("cplug", PLUG_STATES), ("ign", IGNITION_STATES)):
        raw = fields.get(key)
        if not isinstance(raw, str) or raw.strip().lower() not in states:
            fields.pop(key, None)
    for key in ("soc", "ravg", "tcl", "odo", "kwh", "lifekwh", "tripodo", "meterkwh", "tripcons", "lifecons", "disMinSoc"):
        value = number(fields.get(key))
        if value is None or value < 0 or (key in {"soc", "tcl", "disMinSoc"} and value > 100) or (key == "tcl" and not value):
            fields.pop(key, None)
    if "temp" in fields and number(fields["temp"]) is None:
        del fields["temp"]
    if location := coordinates(record):
        fields["lat"], fields["lng"] = location
    return fields


def merge_ev_record(current: Metrics | None, fields: dict) -> Metrics:
    """Preserve missing measurements and never roll a newer GPS fix back."""
    previous = current.extra if current else {}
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
