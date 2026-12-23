"""Match silent EV responses to this vehicle and separate acknowledgements from readings."""

from dataclasses import dataclass
from datetime import datetime

from .ev_metrics import reported_time, validated_fields
from .payload import decode_silent_content
from .telemetry import number


@dataclass(frozen=True, repr=False)
class EVResponse:
    ref: str | None
    success: bool
    fields: dict | None
    error_code: int | None = None


def authorization_code(value: object) -> int | None:
    """Only these two known GM codes are safe outside opt-in payload capture."""
    if type(value) in (str, int) and value in (401, 403, "401", "403"):
        return int(value)
    return None


def ev_response(payload: dict, vin: str, vehicle_id: str | None, now: datetime) -> EVResponse | None:
    """Check vehicle identity before accepting a command result or measurements."""
    data = payload.get("data")
    if (
        not isinstance(data, dict)
        or data.get("eventCode") != "EV_COMMAND_RESPONSE"
        or data.get("serviceCode") != "SILENT_PUSH"
        or data.get("vin") != vin
    ):
        return None
    content = decode_silent_content(data.get("silentContent"))
    if not isinstance(content, dict) or not isinstance(content.get("success"), bool):
        return None
    ref = content.get("ref")
    if not isinstance(ref, str) or not ref.strip() or len(ref) > 128:
        ref = None
    success = content["success"]
    error_code = authorization_code(content.get("error")) if not success else None
    results = content.get("results")
    if results is None or results == []:
        return EVResponse(ref, success, None, error_code)
    if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
        return None
    record = results[0]
    identifier = record.get("vehicleId")
    if record.get("vin", vin) != vin or (
        vehicle_id and identifier is not None and identifier != vehicle_id
    ):
        return None
    if not success or not isinstance(identifier, str) or not identifier.strip():
        return EVResponse(ref, success, None, error_code)
    return EVResponse(ref, success, _measurements(record, now))


def _measurements(record: dict, now: datetime) -> dict | None:
    # A command acknowledgement alone is not telemetry. A bad future time must
    # not prevent subsequent genuine measurements from updating the vehicle.
    stamp = reported_time(record)
    soc = number(record.get("soc"))
    if (
        stamp is None
        or not 946684800 <= stamp <= now.timestamp() + 300
        or soc is None
        or not 0 <= soc <= 100
    ):
        return None
    fields = validated_fields(record)
    return fields if "soc" in fields and reported_time(fields) is not None else None
