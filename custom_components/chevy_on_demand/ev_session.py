"""GM One EV session metadata. Never save session IDs or tokens to HA storage."""

from dataclasses import dataclass
import re
from secrets import token_hex
from time import monotonic, time

from .http import CloudError

APP_VERSION = "8.24.0"
EV_VERSION = f"{APP_VERSION}.8209"


def correlation_id() -> str:
    """Generate a short opaque correlation label independent of account credentials."""
    return token_hex(4).upper()


def ev_params(vin: str, device_id: str, sid: str, pid: str) -> dict[str, str]:
    """Use the same field spelling and client metadata for setup and later requests."""
    return {
        "vehicleVIN": vin,
        "clientVersion": EV_VERSION,
        "clientType": "bev-myowner",
        "buildType": "r",
        "clientLocale": "en-US",
        "deviceId": device_id,
        "os": "a",
        "ts": str(int(time() * 1000)),
        "sid": sid,
        "pid": pid,
    }


@dataclass(frozen=True, repr=False)
class EVSession:
    """Bind one authorized VIN to its GM vehicle ID and EV session."""

    token: str
    vehicle_id: str
    expires: float
    sid: str
    architecture: str

    @classmethod
    def from_response(cls, response: dict, vin: str, sid: str) -> "EVSession":
        records = response.get("results")
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
            raise CloudError(stage="ev_session", reason="invalid_ev_session")
        item = records[0]
        login = item.get("loginResponse")
        metrics = item.get("getVehicleChargingMetricsResponse")
        token = login.get("token") if isinstance(login, dict) else None
        vehicle_id = metrics.get("vehicleId") if isinstance(metrics, dict) else None
        if not isinstance(token, str) or not token.strip() or not isinstance(vehicle_id, str) or not vehicle_id.strip():
            raise CloudError(stage="ev_session", reason="invalid_ev_session")
        if any(metrics.get(key, vin) != vin for key in ("vehicleVIN", "vehicleVin", "vin", "VIN")):
            raise CloudError(stage="ev_session", reason="unexpected_vehicle")
        info = item.get("getLoginInfoResponse")
        related = info.get("relatedVehicles") if isinstance(info, dict) else None
        architecture = _architecture(related, vin, vehicle_id)
        return cls(token, vehicle_id, monotonic() + 1800, sid, architecture)


def _architecture(vehicles: object, vin: str, vehicle_id: str) -> str:
    """Never take architecture from the first car in a multi-vehicle account."""
    if vehicles is None or vehicles == []:
        return "unknown"
    if not isinstance(vehicles, list):
        raise CloudError(stage="ev_session", reason="invalid_ev_session")
    selected = []
    for car in vehicles:
        if not isinstance(car, dict):
            continue
        same_id = car.get("vehicleId") == vehicle_id
        vins = [car[key] for key in ("vehicleVIN", "vehicleVin", "vin", "VIN") if car.get(key)]
        if not same_id and vin not in vins:
            continue
        if not same_id or any(value != vin for value in vins):
            raise CloudError(stage="ev_session", reason="unexpected_vehicle")
        selected.append(car)
    if len(selected) != 1:
        raise CloudError(stage="ev_session", reason="unexpected_vehicle")
    value = selected[0].get("architecture")
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value):
        return value
    return "unknown"
