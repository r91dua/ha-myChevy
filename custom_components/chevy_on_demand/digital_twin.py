"""Validated readings from one read-only GM Digital Twin operation."""

from dataclasses import dataclass
from datetime import UTC, datetime

from .ev_metrics import CHARGE_STATES, IGNITION_STATES, PLUG_STATES, reported_time
from .http import CloudError
from .telemetry import coordinates, number

# Ask only for data used by existing entities. Each field has its own clock.
QUERY = """
query CachedVehicle($vin: String!, $region: Region!) {
  vehicle(auth: AUTHZ, vin: $vin, region: $region) {
    vehicleStatus {
      commonElements { IGN_CYL { value cts } }
      ev {
        CHARGE_STATE { value uom cts }
        EV_CHARGE_STATE { value cts }
        EV_RANGE { value uom cts }
        EV_PLUG_STATE { value cts }
        CHARGE_VOLTAGE { value uom cts }
      }
      location { telemetry { data { position { lat lng } } occurredTs } }
    }
    driveSessions {
      driveSessionHistory(lastNvals: 1) {
        reports { data { sessionEndTs { value } driveEndOdometer { value uom } } }
      }
    }
  }
}
"""
EV_KEYS = {
    "battery": "soc", "range_km": "ravg", "ignition": "ign",
    "charge_state": "cstate", "plug_status": "cplug", "odometer": "odo",
}
HEALTH_KEYS = {"charge_voltage": "CHARGE_VOLTAGE", "odometer": "ODO_READ"}
UNITS = {
    "battery": {"%", "percent", "pct"}, "range_km": {"km"},
    "odometer": {"km"}, "charge_voltage": {"v", "volt", "volts"},
}
STATES = {
    "ignition": {key: key for key in IGNITION_STATES},
    "charge_state": CHARGE_STATES, "plug_status": PLUG_STATES,
}


def timestamp(raw) -> float | None:
    return reported_time({"utc": raw, "ts": raw})


def _get(item, *path):
    for name in path:
        if not isinstance(item, dict):
            return None
        item = item.get(name)
    return item


@dataclass(frozen=True)
class Reading:
    value: str | float | tuple[float, float]
    reported: float
    fetched: float
    cached: bool = False

    def attributes(self) -> dict:
        return {
            "source": "digital_twin", "cached": self.cached,
            "reported_at": datetime.fromtimestamp(self.reported, UTC).isoformat(),
            "fetched_at": datetime.fromtimestamp(self.fetched, UTC).isoformat(),
        }


def _validate(key, value, reported, fetched, now, *, cached=False) -> Reading | None:
    if reported is None or fetched is None or not 946684800 <= reported <= min(fetched, now) + 300 or fetched > now + 300:
        return None
    if key in STATES and isinstance(value, str):
        state = value.strip().lower()
        value = state if state in STATES[key].values() else STATES[key].get(state)
    elif key in UNITS:
        value = number(value)
        if value is None or value < 0 or (key == "battery" and value > 100):
            return None
    elif key == "location" and isinstance(value, (tuple, list)) and len(value) == 2:
        value = coordinates({"lat": value[0], "lng": value[1]})
    else:
        return None
    return Reading(value, reported, fetched, cached) if value is not None else None


def restore_readings(records, now: float) -> dict[str, Reading]:
    """Revalidate the optional cache, including the allowlist of entity keys."""
    result = {}
    if isinstance(records, dict):
        for key, row in records.items():
            if isinstance(row, dict) and (reading := _validate(
                key, row.get("value"), number(row.get("reported")), number(row.get("fetched")), now, cached=True,
            )):
                result[key] = reading
    return result


def _check_errors(body: dict) -> bool:
    # GraphQL may signal authorization and throttling inside an HTTP 200.
    errors = body.get("errors") or body.get("error")
    if not errors:
        return False
    for error in errors if isinstance(errors, list) else [errors]:
        code = str(_get(error, "extensions", "code") or _get(error, "code") or "").upper()
        status = str(_get(error, "extensions", "http", "status") or _get(error, "status") or "")
        if isinstance(error, str):
            code = error.upper()
        if code in {"429", "TOO_MANY_REQUESTS", "RATE_LIMITED", "THROTTLED"} or status == "429":
            raise CloudError(429)
        denied = {"401", "403", "UNAUTHORIZED", "UNAUTHENTICATED", "FORBIDDEN", "ACCESS_DENIED", "NOT_AUTHORIZED"}
        if code in denied or status in {"401", "403"}:
            raise CloudError(403)
    return True


def parse_response(body: dict, vin: str, now: float) -> tuple[dict[str, Reading], bool]:
    if not isinstance(body, dict):
        raise CloudError(reason="unexpected_payload")
    partial = _check_errors(body)
    vehicle = _get(body, "data", "vehicle")
    if not isinstance(vehicle, dict) or vehicle.get("vin", vin) != vin:
        raise CloudError(reason="unexpected_payload")
    readings = {}

    def add(key, item, clock=None):
        if key in UNITS and str(_get(item, "uom")).strip().lower() not in UNITS[key]:
            return
        reported = timestamp(_get(item, "cts") if clock is None else clock)
        if reading := _validate(key, _get(item, "value"), reported, now, now):
            readings[key] = reading

    status = vehicle.get("vehicleStatus")
    add("ignition", _get(status, "commonElements", "IGN_CYL"))
    # CHARGE_STATE is the percentage. EV_CHARGE_STATE is the charging enum.
    for key, field in (
        ("battery", "CHARGE_STATE"), ("charge_state", "EV_CHARGE_STATE"),
        ("plug_status", "EV_PLUG_STATE"), ("range_km", "EV_RANGE"), ("charge_voltage", "CHARGE_VOLTAGE"),
    ):
        add(key, _get(status, "ev", field))
    telemetry = _get(status, "location", "telemetry")
    position = _get(telemetry, "data", "position")
    if isinstance(position, dict):
        add("location", {"value": coordinates(position), "cts": _get(telemetry, "occurredTs")})
    reports = _get(vehicle, "driveSessions", "driveSessionHistory", "reports")
    if isinstance(reports, list) and len(reports) == 1:
        trip = _get(reports[0], "data")
        # The odometer clock alone cannot establish that a drive ended.
        if (ended := _get(trip, "sessionEndTs", "value")) is not None:
            add("odometer", _get(trip, "driveEndOdometer"), ended)
    if not readings:
        raise CloudError(reason="unexpected_payload")
    return readings, partial
