"""Extract vehicle readings from the body of a matched command status response."""

from datetime import datetime
from typing import TYPE_CHECKING

from .ev_metrics import merge_ev_record, reported_time, validated_fields
from .telemetry import (
    HEALTH_READINGS,
    coordinates,
    diagnostic_name,
    number,
    vehicle_health,
)

if TYPE_CHECKING:
    from .charge_check import ChargeCheck
    from .snapshot import Snapshot

# Both API generations occur in OnStar responses. Only these fields are
# measurements. In particular, a successful lock command is not a lock sensor.
_EV_DIAGNOSTICS = {
    "EV_BATTERY_LEVEL": ("soc", {"%", "pct", "percent"}),
    "EV_RANGE": ("ravg", {"km"}),
    "EV_CHARGE_STATE": ("cstate", None),
    "EV_PLUG_STATE": ("cplug", None),
    "EV_TARGET_CHARGE_LEVEL": ("tcl", {"%", "pct", "percent"}),
}
_EV_VALUES = {
    "soc", "ravg", "cstate", "cplug", "tcl", "kwh", "odo", "ign", "temp", "cmode",
    "lifekwh", "meterkwh", "tripodo", "tripcons", "lifecons", "disMinSoc", "lat",
}


def status_sections(payload: dict, vin: str, vehicle_id: str | None) -> list[dict]:
    """Inspect known response paths only. Carry a parent clock into undated results."""
    parts = []
    stack = [(payload, None, 0)]
    while stack:
        part, parent_time, depth = stack.pop()
        if depth > 6 or len(parts) >= 32:
            return []
        if any(part.get(key, vin) != vin for key in ("vin", "VIN", "vehicleVIN", "vehicleVin")):
            return []
        if vehicle_id and part.get("vehicleId", vehicle_id) != vehicle_id:
            return []
        stamp = _timestamp(part)
        if stamp is None:
            stamp = parent_time
        # Do not mutate the original response or store synthesized fields in history.
        parts.append(part if stamp is None or "utc" in part or "ts" in part else {**part, "utc": stamp})
        for key in ("commandResponse", "body", "data", "telemetry", "results"):
            child = part.get(key)
            if key == "results" and isinstance(child, list) and child:
                if len(child) != 1 or not isinstance(child[0], dict):
                    return []
                child = child[0]
            if isinstance(child, dict):
                stack.append((child, stamp, depth + 1))
    return parts


def _timestamp(data: dict) -> float | None:
    for key in ("utc", "ts", "cts", "timestamp"):
        if key in data:
            value = data[key]
            # Zero marks an invalid timestamp. Only a missing one may inherit
            # a parent clock or qualify as an undated partial update.
            return reported_time({"utc": value, "ts": value}) or 0
    return None


def _diagnostics(part: dict, current: Snapshot, now: float) -> tuple[list, dict]:
    """Normalize legacy diagnosticElement/unit and modern diagnosticElements/uom."""
    groups = part.get("diagnostics", part.get("diagnosticResponse", []))
    health, ev = [], {}
    if not isinstance(groups, list):
        return health, ev
    current_ev = reported_time(current.metrics.extra) if current.metrics else None
    for group in groups[:100]:
        if not isinstance(group, dict) or not diagnostic_name(group.get("name")):
            continue
        elements = group.get("diagnosticElements", group.get("diagnosticElement"))
        if not isinstance(elements, list):
            continue
        name = group["name"]
        accepted = []
        for item in elements[:100]:
            if not isinstance(item, dict) or not diagnostic_name(item.get("name")):
                continue
            label = item["name"].replace(" ", "_").upper()
            unit = str(item.get("uom", item.get("unit", ""))).strip().lower()
            value = item.get("value")
            stamp = _timestamp(item)
            if stamp is None:
                stamp = _timestamp(group)
            if stamp is None:
                stamp = _timestamp(part)
            if stamp is not None and not 946684800 <= stamp <= now + 300:
                continue
            if label in _EV_DIAGNOSTICS:
                field, units = _EV_DIAGNOSTICS[label]
                if units is not None and unit not in units:
                    continue
                if stamp is not None and current_ev is not None and stamp <= current_ev:
                    continue
                ev[field] = value
                if stamp is not None:
                    ev["utc"] = max(ev.get("utc", 0), stamp)
                continue
            if label not in HEALTH_READINGS or unit not in HEALTH_READINGS[label][1]:
                continue
            previous = current.health.fields.get(f"{name}/{item['name']}", {})
            last = _timestamp(previous) or _timestamp(current.health.groups.get(name, {}))
            if last and stamp is not None and stamp <= last:
                continue
            numeric = number(value)
            sensor = HEALTH_READINGS[label][0]
            if numeric is None or (numeric < 0 and sensor != "ambient_temperature"):
                continue
            if sensor in ("fuel_level", "oil_life") and numeric > 100:
                continue
            accepted.append({**item, "uom": unit})
        if accepted:
            health.append({**group, "diagnosticElements": accepted})
    return health, ev


def _ev_fields(part: dict, ev: dict, now: float, old_gps: float | None) -> dict:
    """Combine diagnostic and direct readings without moving a newer GPS fix backward."""
    record = {**ev, **part}
    position = part.get("position")
    if isinstance(position, dict) and coordinates(position):
        record.update(lat=position["lat"], lng=position["lng"])
        if (fix := _timestamp(position)) is not None:
            record["gpsutc"] = fix
        velocity = part.get("velocity")
        if isinstance(velocity, dict) and number(velocity.get("spdInKph")) is not None:
            record["gpsspd"] = velocity["spdInKph"]
    values = validated_fields(record)
    fix = number(values.get("gpsutc"))
    if fix is not None and (fix > now + 300 or (old_gps is not None and fix < old_gps)):
        for key in ("lat", "lng", "gpsutc", "gpsspd", "dir"):
            values.pop(key, None)
    return values


def merge_status(
    snapshot: Snapshot, parts: list[dict], now: datetime, *, electric: bool,
    source: str = "status_poll", check: ChargeCheck | None = None,
) -> str | None:
    """Merge only supplied values. Keep the original clocks for undated partial data."""
    previous = reported_time(snapshot.metrics.extra) if snapshot.metrics else None
    old_gps = number(snapshot.metrics.extra.get("gpsutc")) if snapshot.metrics else None
    outcome = None
    fields, diagnostics = {}, []
    if any(p.get("success") is False or p.get("error") or p.get("errors") for p in parts):
        return None
    for part in parts:
        stamp = _timestamp(part)
        if stamp is not None and not 946684800 <= stamp <= now.timestamp() + 300:
            continue
        # Health elements can carry their own clocks. Check them independently
        # before ignoring an old EV sample in the same response.
        health, ev = _diagnostics(part, snapshot, now.timestamp())
        diagnostics.extend(health)
        if stamp is not None and previous is not None and stamp <= previous:
            outcome = "duplicate" if stamp == previous else "stale"
            continue
        if not electric:
            continue
        values = _ev_fields(part, ev, now.timestamp(), old_gps)
        if _EV_VALUES.intersection(values):
            # A delayed POST can arrive after newer push data. Never let
            # an undated acknowledgement overwrite a measured EV sample.
            if source == "command_response" and reported_time(values) is None:
                continue
            fields.update(values)
            if check:
                check.observe(values)

    health = vehicle_health({"diagnostics": diagnostics})
    if "temp" in fields and "ambient_temperature" not in health.readings:
        health.readings["ambient_temperature"] = number(fields["temp"])
    if not fields and not health.readings:
        return outcome
    received = now.isoformat()
    if fields:
        snapshot.note_partial_ev(fields, received)
        snapshot.metrics = merge_ev_record(snapshot.metrics, fields)
        snapshot.ev_source = source
        snapshot.fetched_at["charging"] = received
        snapshot.cached_sources.discard("charging")
    if health.readings:
        snapshot.health.readings.update(health.readings)
        snapshot.health.fields.update(health.fields)
        for name, values in health.groups.items():
            snapshot.health.groups.setdefault(name, {}).update(values)
        snapshot.polled_health.update(dict.fromkeys(health.readings, received))
        snapshot.fetched_at.setdefault("health", received)
    snapshot.merge_twin({})
    snapshot.completed_reads = max(snapshot.completed_reads, 1)
    return "applied"
