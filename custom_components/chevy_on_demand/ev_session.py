"""GM One EV session metadata. Never save session IDs or tokens to HA storage."""

from dataclasses import dataclass, replace
import re
from secrets import token_hex
from time import monotonic, time

import jwt

from .http import CloudError

APP_VERSION = "8.24.0"
EV_VERSION = f"{APP_VERSION}.8209"

# Both the charging read and the command status are visible in HA history.
# Only report fixed labels, never GM's login fields, headers or decoder errors.
_SESSION_FAILURES = {
    "mobile_token_changed": "GM authorization changed while the EV session was opening",
    "transport": "EV session connection failed or timed out",
    "invalid_json": "EV session response was not valid JSON",
    "unexpected_payload": "Unexpected EV session response format",
    "response_too_large": "EV session response exceeded the size limit",
    "invalid_ev_session": "Expected one EV session result",
    "ev_login_failed": "GM reported an EV session error",
    "ev_success_format": "Unrecognized EV session success flag",
    "ev_missing_vehicle": "EV session did not include a vehicle ID",
    "ev_related_vehicles": "Unexpected EV session vehicle list format",
    "unexpected_vehicle": "GM EV session did not match the selected vehicle",
    "ev_missing_token": "EV session response lacked a usable login token",
    "ev_invalid_header": "EV session token header was empty, ambiguous or invalid",
    "ev_invalid_token": "Invalid EV session login token format",
    "ev_invalid_jwt": "Could not read EV session JWT metadata",
    "ev_invalid_expiry": "Unrecognized EV session expiry format",
    "ev_session_expired": "GM returned an expired or expiring EV session",
}


def error_detail(error: CloudError) -> str:
    """Describe session setup separately from the operation that needed it."""
    if error.stage != "ev_session":
        return str(error)
    return _SESSION_FAILURES.get(error.reason, f"Opening the EV session returned {error}")


def _check_section(section: object, vin: str) -> None:
    """GM can return an error instead of the expected login or metrics fields."""
    if not isinstance(section, dict):
        return
    if section.get("success") is False or section.get("error") or section.get("errors"):
        raise CloudError(stage="ev_session", reason="ev_login_failed")
    if section.get("success", True) is not True:
        raise CloudError(stage="ev_session", reason="ev_success_format")
    if any(section.get(key, vin) != vin for key in ("vehicleVIN", "vehicleVin", "vin", "VIN")):
        raise CloudError(stage="ev_session", reason="unexpected_vehicle")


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


def _expiry_seconds(value: object) -> tuple[float, str]:
    """Normalize a GM One expiry and return a fixed label safe for HA history."""
    suffix = ""
    if isinstance(value, str):
        # Accept plain decimal timestamps only. Never echo the claim in an error.
        if not re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,9})?", value):
            raise CloudError(stage="ev_session", reason="ev_invalid_expiry")
        value = float(value)
        suffix = "_string"

    # Reject booleans and ambiguous lengths. Treating old millisecond values
    # as seconds could keep an expired session cached for years.
    if type(value) in (int, float):
        if 0 < value < 10_000_000_000:
            return float(value), "seconds" + suffix
        if 1_000_000_000_000 <= value < 10_000_000_000_000:
            return value / 1000, "milliseconds" + suffix
    raise CloudError(stage="ev_session", reason="ev_invalid_expiry")


def _deadline(token: str, *, from_header: bool = False) -> tuple[float, str | None]:
    """Use exp only for cache timing. GM authorizes the request, never a local claim."""
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token) or "," in token:
        raise CloudError(stage="ev_session", reason="ev_invalid_header" if from_header else "ev_invalid_token")
    if token.count(".") == 2:
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except (jwt.PyJWTError, ValueError, TypeError, RecursionError, OverflowError):
            raise CloudError(stage="ev_session", reason="ev_invalid_jwt") from None
        if "exp" in claims:
            exp, expiry_format = _expiry_seconds(claims["exp"])
            # Avoid starting a request with a token about to expire.
            remaining = exp - time() - 30
            if remaining <= 0:
                raise CloudError(stage="ev_session", reason="ev_session_expired")
            return monotonic() + remaining, expiry_format
    return monotonic() + 1800, None


@dataclass(frozen=True, repr=False)
class EVSession:
    """Bind one authorized VIN to its GM vehicle ID and EV session."""

    token: str
    vehicle_id: str
    expires: float
    sid: str
    architecture: str
    source: str = "body"
    expiry_format: str | None = None
    rotated: bool = False
    # Only used in this session for the selected device's EV alert preferences.
    person_id: str | None = None

    def diagnostics(self) -> dict[str, str | bool]:
        """Only fixed labels and a flag may outlive session invalidation."""
        labels: dict[str, str | bool] = {
            "ev_session_source": self.source,
            "ev_session_expiry": "jwt" if self.expiry_format else "fallback",
            "ev_session_rotated": self.rotated,
        }
        if self.expiry_format:
            labels["ev_session_expiry_format"] = self.expiry_format
        return labels

    def with_header(self, token: str) -> "EVSession":
        if token == self.token:
            # Echoing the same opaque token must not extend its lifetime.
            return replace(self, source="header")
        expires, expiry_format = _deadline(token, from_header=True)
        return replace(self, token=token, expires=expires, source="header", expiry_format=expiry_format, rotated=True)

    @classmethod
    def from_response(cls, response: dict, vin: str, sid: str, header: str | None = None) -> "EVSession":
        _check_section(response, vin)
        records = response.get("results")
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
            raise CloudError(stage="ev_session", reason="invalid_ev_session")
        item = records[0]
        login = item.get("loginResponse")
        metrics = item.get("getVehicleChargingMetricsResponse")
        body_token = login.get("token") if isinstance(login, dict) else None
        token = header if header is not None else body_token
        vehicle_id = metrics.get("vehicleId") if isinstance(metrics, dict) else None
        for section in (item, login, metrics):
            _check_section(section, vin)
        if not isinstance(vehicle_id, str) or not vehicle_id.strip():
            raise CloudError(stage="ev_session", reason="ev_missing_vehicle")
        if header is None and (not isinstance(token, str) or not token.strip()):
            raise CloudError(stage="ev_session", reason="ev_missing_token")
        info = item.get("getLoginInfoResponse")
        related = info.get("relatedVehicles") if isinstance(info, dict) else None
        architecture = _architecture(related, vin, vehicle_id)
        person = info.get("personId") if isinstance(info, dict) else None
        if type(person) is int and 0 < person < 2**63:
            person = str(person)
        if not isinstance(person, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", person):
            person = None
        if person:
            try:
                _check_section(info, vin)
            except CloudError:
                # An unavailable notification identity must not disable EV telemetry.
                person = None
        expires, expiry_format = _deadline(token, from_header=header is not None)
        return cls(
            token, vehicle_id, expires, sid, architecture,
            source="header" if header is not None else "body", person_id=person,
            expiry_format=expiry_format,
            rotated=header is not None and isinstance(body_token, str) and bool(body_token) and header != body_token,
        )


def _architecture(vehicles: object, vin: str, vehicle_id: str) -> str:
    """Never take architecture from the first car in a multi-vehicle account."""
    if vehicles is None or vehicles == []:
        return "unknown"
    if not isinstance(vehicles, list):
        raise CloudError(stage="ev_session", reason="ev_related_vehicles")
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
