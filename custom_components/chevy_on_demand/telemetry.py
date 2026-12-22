"""Scalar telemetry and diagnostics from a GM vehicle snapshot."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
import re
from typing import Any

from .http import CloudError

type Scalar = float | int | str | bool

FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_ ()/-]{0,63}")
EV_FIELDS = (
    "ceta", "clocAt", "clocSet", "cmode", "cplug", "cstate", "dir", "disEnabled", "disMinSoc",
    "dop", "gpsspd", "gpsutc", "ign", "kwh", "lifecons", "lifekwh", "meterkwh", "odo",
    "origin", "ravg", "soc", "tcl", "tclRavg", "temp", "tripcons", "tripodo", "ts", "utc",
)
HEALTH_READINGS = {
    "ODO_READ": ("odometer", {"km"}),
    "TRIP_A_ODO": ("health_trip_odometer", {"km"}),
    "LEFT_FRONT_TIRE_PRESSURE": ("tire_left_front", {"kpa"}),
    "RIGHT_FRONT_TIRE_PRESSURE": ("tire_right_front", {"kpa"}),
    "LEFT_REAR_TIRE_PRESSURE": ("tire_left_rear", {"kpa"}),
    "RIGHT_REAR_TIRE_PRESSURE": ("tire_right_rear", {"kpa"}),
    "FRONT_PLACARD": ("tire_front_recommended", {"kpa"}),
    "REAR_PLACARD": ("tire_rear_recommended", {"kpa"}),
    "FUEL_LEVEL": ("fuel_level", {"%", "pct", "percent"}),
    "FUEL_RANGE": ("fuel_range", {"km"}),
    "OIL_LIFE": ("oil_life", {"%", "pct", "percent"}),
    "CHARGE_VOLTAGE": ("charge_voltage", {"v", "volt", "volts"}),
    "LIFETIME_ENERGY_USED": ("lifetime_energy_used", {"kwh"}),
    "AMBIENT_AIR_TEMPERATURE": ("ambient_temperature", {"c", "°c", "cel", "celsius"}),
}


def diagnostic_name(value: object) -> bool:
    """Filter unrecognized credential fields before caching or publishing diagnostics."""
    if not isinstance(value, str) or not FIELD_NAME.fullmatch(value):
        return False
    normalized = re.sub("[^a-z0-9]", "", value.lower())
    return not any(field in normalized for field in (
        "token", "password", "secret", "privatekey", "apikey", "authorization", "cookie",
    ))


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def scalar(value: Any) -> Scalar | None:
    if isinstance(value, str):
        result = value.strip()
        return result if 0 < len(result) <= 128 and result.isprintable() else None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not -(2**63) <= value < 2**64:
        return None
    if isinstance(value, (int, float)) and number(value) is not None:
        return value
    return None


def ev_extras(record: Mapping[str, Any]) -> dict[str, Scalar]:
    fields = {key: value for key in EV_FIELDS if (value := scalar(record.get(key))) is not None}
    # Store only named scalar metrics, whether nested in GM's delivery or
    # flattened in the local snapshot. Never copy the entire results object.
    extra = record.get("extraMetrics")
    source = extra if isinstance(extra, Mapping) else record
    for key in ("bprecond", "cmodeRate", "cschedule", "creduction"):
        if (value := scalar(source.get(key))) is not None:
            fields[key] = value
    return fields


def coordinates(record: Mapping[str, Any]) -> tuple[float, float] | None:
    lat, lon = number(record.get("lat")), number(record.get("lng"))
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None


@dataclass
class VehicleHealth:
    readings: dict[str, float] = field(default_factory=dict)
    groups: dict[str, dict[str, Scalar]] = field(default_factory=dict)
    fields: dict[str, dict[str, Scalar]] = field(default_factory=dict)


def vehicle_health(response: Mapping[str, Any]) -> VehicleHealth:
    """Preserve diagnostic values, units, statuses and the reported timestamps."""
    groups = response.get("diagnostics")
    if not isinstance(groups, list):
        raise CloudError(reason="missing_health_data")
    health = VehicleHealth()
    for group in groups[:100]:
        if not isinstance(group, dict):
            continue
        name = group.get("name")
        if not diagnostic_name(name):
            continue
        health.groups[name] = {key: value for key in ("status", "statusColor", "cts") if (value := scalar(group.get(key))) is not None}
        elements = group.get("diagnosticElements")
        if not isinstance(elements, list):
            continue
        for item in elements[:100]:
            if not isinstance(item, dict):
                continue
            label = item.get("name")
            if not diagnostic_name(label):
                continue
            data = {key: value for key in ("value", "uom", "status", "statusColor", "cts") if (value := scalar(item.get(key))) is not None}
            field_name = f"{name}/{label}"
            if data and (field_name in health.fields or len(health.fields) < 256):
                health.fields[field_name] = data
            field = HEALTH_READINGS.get(label.replace(" ", "_").upper())
            if field is None or str(item.get("uom")).strip().lower() not in field[1]:
                continue
            value = number(item.get("value"))
            if value is None or (value < 0 and field[0] != "ambient_temperature"):
                continue
            if field[0] in ("fuel_level", "oil_life") and value > 100:
                continue
            health.readings[field[0]] = value
    return health
