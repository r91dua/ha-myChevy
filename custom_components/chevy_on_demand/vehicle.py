"""GM account discovery, cached vehicle readings and explicit commands."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from time import monotonic
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

from .digital_twin import QUERY
from .ev_metrics import Metrics
from .ev_session import APP_VERSION, EVSession, correlation_id, ev_params
from .gm_auth import GMAuth
from .http import (
    EV_HOST,
    GM_HOST,
    VIN_PATTERN,
    AuthError,
    CloudError,
    ResponseMetadata,
    request_json,
    trusted_url,
)
from .status_poll import status_sections
from .telemetry import (
    FIELD_NAME,
    VehicleHealth,
    vehicle_health,
)
from .vehicle_details import charging_permission, vehicle_details

GARAGE_URL = f"https://{GM_HOST}/API-10278/mbff/garage-assets/v1/assets"
DETAILS_URL = f"https://{GM_HOST}/API-10276/mbff/vehicle-details/v1"
HEALTH_URL = f"https://{GM_HOST}/api/v1/vh/vehiclehealth/v1/healthstatus"
EV_URL = f"https://{EV_HOST}/api/gmone/v1"


class CommandStatus(StrEnum):
    SUBMITTED = "submitted, vehicle execution unverified"
    IN_PROGRESS = "in progress"
    COMPLETED = "completed (GM reported)"
    PARTIAL_SUCCESS = "partially completed (GM reported)"
    CANCELED = "canceled (GM reported)"
    FAILED = "failed (GM reported)"


@dataclass(frozen=True)
class CommandPoll:
    """Keep the matched HTTP body transient and out of logs."""
    status: CommandStatus
    payload: dict[str, Any] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class CommandReceipt:
    status: CommandStatus = CommandStatus.SUBMITTED
    request_id: str | None = None
    status_url: str | None = None
    status_url_rejected: bool = False
    # Only held while accepting an immediate charging response, never persisted.
    readings: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_response(
        cls, response: dict[str, Any], *, command_url: str = f"https://{GM_HOST}/",
        location: str | None = None,
    ) -> "CommandReceipt":
        details = response.get("commandResponse", response)
        if not isinstance(details, dict):
            return cls()

        request_id = details.get("requestId")
        if not isinstance(request_id, str) or not request_id.strip():
            return cls()

        raw_status = details.get("status")
        status = raw_status.lower().replace("_", "").replace(" ", "") if isinstance(raw_status, str) else ""
        if status in {"error", "failed", "failure"}:
            return cls(CommandStatus.FAILED, request_id)
        if status in {"canceled", "cancelled"}:
            return cls(CommandStatus.CANCELED, request_id)
        if details.get("error") or details.get("errors"):
            return cls(request_id=request_id)
        if status in {"complete", "completed", "success"}:
            return cls(CommandStatus.COMPLETED, request_id)
        if status == "partialsuccess":
            return cls(CommandStatus.PARTIAL_SUCCESS, request_id)
        if status in {"inprogress", "pending"}:
            candidates = (details.get("url"), response.get("url"), location)
            for url in candidates:
                if status_url := _command_status_url(url, command_url):
                    return cls(CommandStatus.IN_PROGRESS, request_id, status_url)
            return cls(CommandStatus.IN_PROGRESS, request_id, status_url_rejected=any(candidates))
        return cls(request_id=request_id)


def _check_charging_response(response: dict, vin: str, vehicle_id: str | None, request_id: str | None) -> None:
    """Reject mismatched or ambiguous results before accepting a status or measurements."""
    parts = status_sections(response, vin, vehicle_id)
    if not parts:
        raise CloudError(stage="ev_command", reason="unexpected_command_response")
    for part in parts:
        if request_id and any(part.get(key, request_id) != request_id for key in ("ref", "clientRequestId")):
            raise CloudError(stage="ev_command", reason="unexpected_command_response")
        status = str(part.get("status", "")).strip().upper()
        if (part.get("success", True) is not True or part.get("error") or part.get("errors")
                or status in {"FAILED", "FAILURE", "ERROR", "DENIED", "REJECTED", "CANCELED", "CANCELLED"}):
            raise CloudError(stage="ev_command", reason="command_response_error")


def _ev_receipt(response: dict, reference: str, vin: str, vehicle_id: str) -> CommandReceipt:
    """A GM One receipt can be empty or contain the final EV sample."""
    _check_charging_response(response, vin, vehicle_id, reference)
    status = CommandStatus.SUBMITTED
    if response.get("success") is True and response.get("ref") == reference:
        status = CommandStatus.COMPLETED
    return CommandReceipt(status, reference, readings=response or None)


def _mobile_charging_receipt(
    receipt: CommandReceipt, response: dict, vin: str, vehicle_id: str | None,
) -> CommandReceipt:
    if receipt.status in {CommandStatus.FAILED, CommandStatus.CANCELED}:
        return receipt
    _check_charging_response(response, vin, vehicle_id, None)
    if response.get("requestId", receipt.request_id) != receipt.request_id:
        raise CloudError(stage="vehicle_command", reason="unexpected_command_response")
    if receipt.status in {CommandStatus.COMPLETED, CommandStatus.PARTIAL_SUCCESS} or response.get("success") is True:
        return replace(receipt, readings=response)
    return receipt


def _command_status_url(link: Any, command_url: str) -> str | None:
    """Resolve a status link against the submitting GM endpoint and pin its origin."""
    if not isinstance(link, str) or not link or any(ord(char) < 33 or char == "\\" for char in link):
        return None
    try:
        url = urljoin(command_url, link)
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.netloc.lower() == f"{GM_HOST}:443":
        url = urlunsplit(parts._replace(netloc=GM_HOST))
    return url if trusted_url(url, GM_HOST) else None


@dataclass(frozen=True)
class Vehicle:
    vin: str
    name: str
    make: str
    model: str
    is_electric: bool | None = None

    @classmethod
    def from_garage(cls, record: dict[str, Any]) -> "Vehicle | None":
        vin = record.get("vin")
        if not isinstance(vin, str) or not VIN_PATTERN.fullmatch(vin.upper()):
            return None

        def label(key: str) -> str:
            value = record.get(key)
            return value.strip()[:60] if isinstance(value, str) else ""

        make = label("make")
        model = label("model")
        year = record.get("year")
        year = str(year) if isinstance(year, (str, int)) and str(year).isdigit() else ""
        name = " ".join(filter(None, (year, make, model))) or label("nickName")
        electric = record.get("isElectric")
        return cls(vin.upper(), name or f"Vehicle ending {vin[-6:]}", make, model,
                   electric if isinstance(electric, bool) else None)


class Command(StrEnum):
    LOCK = "Lock doors"
    UNLOCK = "Unlock doors"
    START = "Start climate"
    STOP = "Stop climate"
    HONK = "Sound horn"
    FLASH = "Flash lights"
    STOP_ALERT = "Stop horn or lights"
    LOCK_TRUNK = "Lock trunk"
    UNLOCK_TRUNK = "Unlock trunk"
    STOP_CHARGING = "Stop charging"
    SET_LIMIT = "Set charge limit"
    CHARGE_NOW = "Charge now"


CLIMATE_COMMANDS = (Command.START, Command.STOP)
DIRECT_COMMANDS = (Command.LOCK, Command.UNLOCK, *CLIMATE_COMMANDS, Command.CHARGE_NOW)
CHARGING_CONTROLS = (Command.SET_LIMIT, Command.CHARGE_NOW, Command.STOP_CHARGING)
CABIN_TEMPERATURE_C = "cabin_temperature_c"
CABIN_TEMPERATURES_C = range(16, 31)
CABIN_START_COMMAND = "remotePreConditionEvStart"
EV_TARGET_UPDATE = "evTargetChargeLevelUpdate"
V3_TARGET = "setTargetChargeLevel"
GM_ONE_TARGET = "performSetChargingSettings"
ROUTE_NOT_IMPLEMENTED = "advertised route not implemented"


# These names come from GM's vehicle details and the OnStarJS EV API.
COMMAND_NAMES = {
    Command.LOCK: ("lock", "lockDoor"),
    Command.UNLOCK: ("unlock", "unlockDoor"),
    Command.START: ("start",),
    Command.STOP: ("cancelStart",),
    Command.HONK: ("alert",),
    Command.FLASH: ("alert",),
    Command.STOP_ALERT: ("cancelAlert",),
    Command.LOCK_TRUNK: ("lockTrunk",),
    Command.UNLOCK_TRUNK: ("unlockTrunk",),
    Command.STOP_CHARGING: ("stopCharging", "performStopCharging"),
    Command.SET_LIMIT: ("setChargeLevelTarget", GM_ONE_TARGET, EV_TARGET_UPDATE, V3_TARGET),
    Command.CHARGE_NOW: ("chargeOverride", "evChargeOverride"),
}

EV_COMMAND_ACTIONS = {Command.SET_LIMIT: GM_ONE_TARGET, Command.STOP_CHARGING: "performStopCharging"}

COMMAND_LABELS = {
    "remotePreConditionEvStart": "Start EV cabin preconditioning",
    "remotePreConditionEv": "EV cabin preconditioning",
    "diag": "Vehicle diagnostics",
    "proactiveAlert": "Proactive vehicle alerts",
    "evPreferredChargeTimesUpdate": "Set preferred charging times",
    "evChargeModeRead": "Read charging mode",
    "evChargeModeUpdate": "Set charging mode",
    "evChargePowerRead": "Read charging power setting",
    "evChargePowerUpdate": "Set charging power",
    "evFastChargeStop": "Stop DC fast charging",
    "evChargeOverride": "Override delayed charging",
    "evFastChargePrep": "Prepare the battery for DC fast charging",
    "evFastChargePrepCancel": "Cancel fast-charge preparation",
    "evHomeLocationRead": "Read home charging location",
    "evHomeLocationUpdate": "Set home charging location",
    "evHomeLocationRemove": "Clear home charging location",
    "evChargeScheduleUpdate": "Set the charging schedule",
    "evDischargeModeRead": "Read discharge mode",
    "evDischargeModeUpdate": "Set discharge mode",
    "sendNavDestination": "Send destination to navigation",
    "getVehicleLocation": "Get vehicle location",
}


@dataclass
class ControlSupport:
    controls: dict[Command, str] = field(default_factory=dict)
    advertised: dict[str, str] = field(default_factory=dict)
    unsupported_routes: tuple[str, ...] = ()
    legacy_actions: tuple[Command, ...] = ()
    details: dict = field(default_factory=dict, repr=False)
    missing_routes: tuple[str, ...] = ()
    charge_limit_route: str | None = None
    ev_default_chrg: str = "unknown"

    def available_commands(self) -> dict[str, dict[str, str | list[str]]]:
        """List every eligible GM command, even when HA has no matching action."""
        commands = {}
        for name, status in self.advertised.items():
            if status != "eligible":
                continue
            actions = [command.value for command, aliases in COMMAND_NAMES.items()
                       if name in aliases and self.controls.get(command) == "eligible"]
            commands[name] = {"label": COMMAND_LABELS.get(name, " / ".join(actions) or name),
                              "home_assistant_actions": actions}
        return commands


def _v3_target_url(vin: str) -> str:
    return f"https://{GM_HOST}/veh/ev/v3/{V3_TARGET}/{vin}"


def _command_url(command: Command, vin: str, *, legacy: bool = False) -> str:
    if command in EV_COMMAND_ACTIONS:
        return f"{EV_URL}/vehicle/{EV_COMMAND_ACTIONS[command]}"
    action = COMMAND_NAMES[command][0]
    if legacy:
        return f"https://{GM_HOST}/api/v1/account/vehicles/{vin}/commands/{action}"
    if command == Command.CHARGE_NOW:
        return f"https://{GM_HOST}/veh/ev/v3/chargeOverride/{vin}"
    return f"https://{GM_HOST}/veh/cmd/v3/{action}/{vin}"


def _matches_advertised_route(link: str, expected: str, vin: str) -> bool:
    """Compare catalog metadata with a fixed route. Requests always use the fixed route."""
    if any(ord(char) < 33 or char == "\\" for char in link):
        return False
    link = link.replace("{VIN}", vin).replace("{vin}", vin)
    expected_parts = urlsplit(expected)
    if link == expected_parts.path:
        return True
    try:
        parts = urlsplit(link)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc.lower() in {expected_parts.netloc, f"{expected_parts.netloc}:443"}
            and parts.path == expected_parts.path and not parts.query and not parts.fragment)


def command_support(response: Mapping[str, Any]) -> ControlSupport:
    """Use explicit eligibility and expose the GM command catalog separately."""
    commands = response.get("commands")
    records = commands.get("vehicleCommands") if isinstance(commands, dict) else None
    if not isinstance(records, list):
        raise CloudError(reason="missing_command_metadata")
    vin = response["vin"]
    expected_routes = {}
    for command, aliases in COMMAND_NAMES.items():
        routes = (_command_url(command, vin),)
        if command not in EV_COMMAND_ACTIONS:
            routes += (_command_url(command, vin, legacy=True),)
        expected_routes.update(dict.fromkeys(aliases, routes))
    # A matching v3 path is a capability marker only. The percentage
    # control always uses GM One, as in the app's charge target screen.
    for name in (EV_TARGET_UPDATE, V3_TARGET):
        expected_routes[name] += (_v3_target_url(vin),)
    expected_routes[CABIN_START_COMMAND] = expected_routes[COMMAND_NAMES[Command.START][0]]
    catalog = {}
    advertised_routes: dict[str, set[str]] = {}
    for item in records[:256]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not FIELD_NAME.fullmatch(name):
            continue
        status = "eligibility unknown"
        if item.get("isEligible") is False:
            status = "ineligible"
        elif str(item.get("isPrivSessionRequired", "")).lower() == "true":
            status = "requires additional authorization"
        elif item.get("isEligible") is True:
            status = "eligible"
        if catalog.get(name, "eligible") == "eligible":
            catalog[name] = status
        if name in expected_routes and isinstance(link := item.get("url"), str) and link:
            advertised_routes.setdefault(name, set()).add(link)

    matches: dict[str, set[str]] = {}
    unsupported: set[str] = set()
    target_routes: set[str] = set()
    for name, links in advertised_routes.items():
        matches[name] = set()
        for link in links:
            route = next((url for url in expected_routes[name] if _matches_advertised_route(link, url, vin)), None)
            if route:
                matches[name].add(route)
            elif name in COMMAND_NAMES[Command.SET_LIMIT]:
                # A valid duplicate must not hide a foreign charge target URL.
                unsupported.add(name)
        if not matches[name]:
            unsupported.add(name)
        if name in COMMAND_NAMES[Command.SET_LIMIT]:
            target_routes.update(matches[name])
    if len(target_routes) > 1:
        # Both transports were advertised. Do not guess which one should write.
        unsupported.update(set(COMMAND_NAMES[Command.SET_LIMIT]).intersection(advertised_routes))
    require_route = {EV_TARGET_UPDATE, V3_TARGET, *COMMAND_NAMES[Command.CHARGE_NOW]}
    missing = require_route.intersection(catalog).difference(advertised_routes)
    unsupported.update(missing)
    support = {}
    legacy_actions = []
    for command, aliases in COMMAND_NAMES.items():
        known_names = [name for name in aliases if name in catalog]
        status = next((catalog[name] for name in known_names if catalog[name] != "eligible"),
                      "eligible" if known_names else "not advertised")
        names_with_routes = [name for name in known_names if name in advertised_routes]
        conflicting = command in CHARGING_CONTROLS and unsupported.intersection(known_names)
        if status == "eligible" and (conflicting or all(name in unsupported for name in (names_with_routes or known_names))):
            status = ROUTE_NOT_IMPLEMENTED
        if status == "eligible" and command not in EV_COMMAND_ACTIONS:
            compatible = set().union(*(matches[name] for name in names_with_routes))
            if compatible == {_command_url(command, vin, legacy=True)}:
                legacy_actions.append(command)
        support[command] = status
    if CABIN_START_COMMAND in catalog:
        legacy_start = Command.START in legacy_actions
        cabin_routes = matches.get(CABIN_START_COMMAND)
        if (cabin_routes is not None or legacy_start) and _command_url(Command.START, vin, legacy=legacy_start) not in (cabin_routes or ()):
            unsupported.add(CABIN_START_COMMAND)
    permission = charging_permission(commands, vin)
    # This entitlement belongs to the v3 client. Missing data does not
    # establish a denial for GM One. Respect an explicit vehicle restriction.
    if support[Command.SET_LIMIT] == "eligible" and permission == "disabled":
        support[Command.SET_LIMIT] = "EV_DEFAULT_CHRG disabled"
    charge_limit_route = GM_ONE_TARGET if support[Command.SET_LIMIT] == "eligible" else None
    return ControlSupport(
        support, catalog, tuple(sorted(unsupported)), tuple(legacy_actions),
        details=vehicle_details(response), missing_routes=tuple(sorted(missing)),
        charge_limit_route=charge_limit_route, ev_default_chrg=permission,
    )


class VehicleClient:
    """Read and control only vehicles authorized by the current GM session."""

    def __init__(self, auth: GMAuth) -> None:
        self.auth = auth
        self._ev_sessions: dict[str, EVSession] = {}
        self._ev_generation = 0
        self._ev_pid = correlation_id()
        self._ev_diagnostics: dict[str, dict[str, str | bool]] = {}

    def ev_diagnostics(self, vin: str) -> dict[str, str | bool]:
        """Keep the last session description available even after a 403."""
        return self._ev_diagnostics.get(vin, {}).copy()

    def _store_session(self, vin: str, session: EVSession) -> None:
        self._ev_sessions[vin] = session
        self._ev_diagnostics[vin] = session.diagnostics()

    def _accept_ev_header(self, vin: str, session: EVSession, header: str | None) -> None:
        """Apply only after validating the response against the original session."""
        if header is None or self._ev_sessions.get(vin) is not session:
            return
        try:
            updated = session.with_header(header)
        except CloudError:
            # A bad renewal must not discard a valid reading or cause a replay.
            self._ev_sessions.pop(vin, None)
            self._ev_diagnostics[vin] = {**session.diagnostics(), "ev_session_source": "invalid_header"}
            return
        self._store_session(vin, updated)

    def known_ev_id(self, vin: str) -> str | None:
        """Check an incoming vehicle ID without opening a session or making a request."""
        session = self._ev_sessions.get(vin)
        return session.vehicle_id if session else None

    async def vehicles(self) -> list[Vehicle]:
        mobile_token = await self.auth.access_token()
        try:
            response = await request_json(
                self.auth.session,
                "GET",
                GARAGE_URL,
                GM_HOST,
                headers=self._mobile_headers(mobile_token),
            )
        except CloudError as err:
            err.stage = "discovery"
            raise
        records = response.get("vehicles")
        if not isinstance(records, list):
            raise CloudError(stage="discovery", reason="unexpected_payload")
        vehicles: dict[str, Vehicle] = {}
        for record in records:
            if isinstance(record, dict) and (vehicle := Vehicle.from_garage(record)):
                if vehicle.vin in self.auth.authorized_vins:
                    vehicles[vehicle.vin] = vehicle
        return list(vehicles.values())

    @staticmethod
    def _mobile_headers(token: str) -> dict[str, str]:
        return {
            "authorization": f"Bearer {token}",
            "accept": "application/json",
            "accept-language": "en-US",
            "content-type": "application/json",
            "channel": "MOBILE",
            "app": "myChevrolet",
            "app-version": APP_VERSION,
            "appversion": f"myOwner-chevrolet-android-{APP_VERSION}-0",
            "locale": "en-US",
        }

    async def _vehicle_token(self, vin: str) -> str:
        token = await self.auth.access_token()
        if not VIN_PATTERN.fullmatch(vin) or vin not in self.auth.authorized_vins:
            raise CloudError(reason="vehicle_not_authorized")
        return token

    async def _get_vehicle_data(
        self, vin: str, url: str, *, params: dict[str, str] | None = None, stage: str = "",
    ) -> dict[str, Any]:
        """Renew a rejected session once for a read-only GM request."""
        async def fetch(token: str) -> dict[str, Any]:
            return await request_json(
                self.auth.session, "GET", url, GM_HOST, headers=self._mobile_headers(token), params=params, stage=stage,
            )

        token = await self._vehicle_token(vin)
        try:
            return await fetch(token)
        except CloudError as err:
            if err.status != 401:
                raise
            await self.auth.reject_access_token(token)
            self._ev_sessions.pop(vin, None)
            if err.retry_after:
                raise

        renewed_token = await self._vehicle_token(vin)
        try:
            return await fetch(renewed_token)
        except CloudError as err:
            if err.status == 401:
                await self.auth.reject_access_token(renewed_token, reauth_required=not err.retry_after)
                if not err.retry_after:
                    raise AuthError from None
            raise

    async def capabilities(self, vin: str) -> ControlSupport:
        response = await self._get_vehicle_data(
            vin, f"{DETAILS_URL}/{vin}/details", params={"include": "metadata,commands,onstarInfo"},
            stage="command_eligibility",
        )
        if response.get("vin") != vin:
            raise CloudError(reason="unexpected_vehicle")
        return command_support(response)

    async def digital_twin(self, vin: str) -> dict:
        """One cached query. No vehicle command, fallback reads or automatic retries."""
        token = await self._vehicle_token(vin)
        return await request_json(
            self.auth.session, "POST", f"https://{GM_HOST}/veh/datadelivery/digitaltwin/gql/v1/graphql",
            GM_HOST, headers=self._mobile_headers(token), stage="digital_twin",
            json={"query": QUERY, "variables": {"vin": vin, "region": "NA"}},
        )

    async def health(self, vin: str) -> VehicleHealth:
        response = await self._get_vehicle_data(vin, f"{HEALTH_URL}/{vin}")
        if response.get("vin", vin) != vin:
            raise CloudError(reason="unexpected_vehicle")
        return vehicle_health(response)

    def _ev_params(self, vin: str, sid: str) -> dict[str, str]:
        return ev_params(vin, self.auth.device_id, sid, self._ev_pid)

    async def _ev_session(self, mobile_token: str, vin: str) -> EVSession:
        # Upgrades and ordinary renewals both change the bearer used for GM One.
        generation = self.auth.mobile_generation
        if generation != self._ev_generation:
            self._ev_sessions.clear()
            self._ev_diagnostics.clear()
            self._ev_generation = generation
        current = self._ev_sessions.get(vin)
        if current and monotonic() < current.expires:
            return current
        # Generate once per session. Reads and writes must share the same context.
        self._ev_sessions.pop(vin, None)
        self._ev_diagnostics.pop(vin, None)
        session = await self._open_ev_session(mobile_token, vin)
        if generation != self.auth.mobile_generation:
            raise CloudError(stage="ev_session", reason="mobile_token_changed")
        self._store_session(vin, session)
        return session

    async def _open_ev_session(self, mobile_token: str, vin: str) -> EVSession:
        """Open GM One for the current mobile token and selected vehicle."""
        sid = correlation_id()
        metadata = ResponseMetadata()
        response = await request_json(
            self.auth.session,
            "POST",
            f"{EV_URL}/admin/initSession",
            EV_HOST,
            params=self._ev_params(vin, sid),
            data={"token": mobile_token, "vehicleVIN": vin},
            stage="ev_session", response_metadata=metadata,
        )
        return EVSession.from_response(response, vin, sid, metadata.ev_token)

    async def metrics(self, vin: str, *, refresh: bool = False, request_id: str | None = None) -> Metrics:
        mobile_token = await self._vehicle_token(vin)
        try:
            session = await self._ev_session(mobile_token, vin)
            vehicle_id = session.vehicle_id
            method, action = "GET", "getVehicleChargingMetrics"
            request_options: dict[str, Any] = {}
            if refresh:
                method, action = "POST", "performVehicleChargingMetricsQuery"
                request_options = {
                    "data": {
                        "vehicleId": vehicle_id,
                        "refreshTrigger": "pull_to_refresh",
                        "clientRequestId": request_id or str(uuid4()),
                        "clientDeviceId": self.auth.device_id,
                    },
                    "timeout_seconds": 60,
                }
            metadata = ResponseMetadata()
            response = await request_json(
                self.auth.session,
                method,
                f"{EV_URL}/vehicle/{action}",
                EV_HOST,
                params={**self._ev_params(vin, session.sid), "vehicleId": vehicle_id, "varch": session.architecture},
                headers={"x-gm-mobiletoken": mobile_token, "x-gm-token": session.token},
                response_metadata=metadata, **request_options,
            )
        except CloudError as err:
            err.stage = err.stage or "charging"
            if err.status in (401, 403):
                self._ev_sessions.pop(vin, None)
            raise
        records = response.get("results")
        if isinstance(records, list):
            for item in records:
                if isinstance(item, dict) and item.get("vehicleId") == vehicle_id:
                    if response.get("vin", vin) != vin or item.get("vin", vin) != vin:
                        raise CloudError(stage="charging", reason="unexpected_vehicle")
                    metrics = Metrics.from_record(item)
                    if metadata.ev_token is not None:
                        _check_charging_response(response, vin, vehicle_id, request_id)
                        self._accept_ev_header(vin, session, metadata.ev_token)
                    return metrics
        raise CloudError(stage="charging", reason="unexpected_payload")

    async def send(
        self, vin: str, command: Command, level: int | None = None, *, cabin_temperature_c: int | None = None,
    ) -> CommandReceipt:
        """Submit the command once and capture any status GM reports."""
        if command == Command.SET_LIMIT and (type(level) is not int or not 1 <= level <= 100):
            raise CloudError(reason="invalid_charge_limit")
        if cabin_temperature_c is not None and (
            command != Command.START or type(cabin_temperature_c) is not int or cabin_temperature_c not in CABIN_TEMPERATURES_C
        ):
            raise CloudError(reason="invalid_cabin_temperature")
        support = await self.capabilities(vin)
        if support.controls.get(command) == ROUTE_NOT_IMPLEMENTED:
            raise CloudError(reason="command_route_not_implemented")
        if command == Command.SET_LIMIT and support.ev_default_chrg == "disabled":
            raise CloudError(reason="charging_permission_disabled")
        if support.controls.get(command) != "eligible":
            raise CloudError(reason="command_not_eligible")
        if cabin_temperature_c is not None:
            if CABIN_START_COMMAND in support.unsupported_routes:
                raise CloudError(reason="cabin_temperature_route_not_implemented")
            if support.advertised.get(CABIN_START_COMMAND) != "eligible":
                raise CloudError(reason="cabin_temperature_not_eligible")
        token = await self._vehicle_token(vin)
        legacy = command in support.legacy_actions
        command_url = _command_url(command, vin, legacy=legacy)
        uses_ev_session = command in EV_COMMAND_ACTIONS
        if uses_ev_session:
            if command == Command.SET_LIMIT:
                token = await self.auth.charge_limit_token(token, vin)
            try:
                session = await self._ev_session(token, vin)
            except CloudError as err:
                if command == Command.SET_LIMIT and err.status in (401, 403):
                    await self.auth.reject_access_token(token)
                raise
            if command == Command.SET_LIMIT:
                self.auth.check_charge_limit_token(token)
            vehicle_id = session.vehicle_id
            body = {"vehicleId": vehicle_id, "clientRequestId": str(uuid4())}
            if command == Command.SET_LIMIT:
                body.update(
                    tcl=str(level),
                    clientDeviceId=self.auth.device_id,
                    refreshTrigger="setTargetChargeLevel",
                    thunkKeySuffix=vin,
                )
            else:
                body["noMetricsRefresh"] = "true"
            metadata = ResponseMetadata()
            try:
                response = await request_json(
                    self.auth.session, "POST", command_url, EV_HOST,
                    response_metadata=metadata,
                    params={**self._ev_params(vin, session.sid), "varch": session.architecture},
                    headers={"x-gm-mobiletoken": token, "x-gm-token": session.token},
                    data=body, allow_empty=True, stage="ev_command", read_forbidden_code=command == Command.SET_LIMIT,
                    timeout_seconds=240 if command == Command.SET_LIMIT else 20,
                )
            except CloudError as err:
                if err.status in (401, 403) and self._ev_sessions.get(vin) is session:
                    self._ev_sessions.pop(vin, None)
                    if command == Command.SET_LIMIT:
                        await self.auth.reject_access_token(token)
                raise
            receipt = _ev_receipt(response, body["clientRequestId"], vin, vehicle_id)
            self._accept_ev_header(vin, session, metadata.ev_token)
        else:
            action = COMMAND_NAMES[command][0]
            body = None
            if command == Command.CHARGE_NOW:
                body = {"chargeOverrideRequest": {"mode": "CHARGE_NOW"}}
            elif command == Command.START and cabin_temperature_c is not None:
                body = {"cabinTemperature": cabin_temperature_c}
            elif command in (Command.LOCK, Command.UNLOCK):
                body = {f"{action}DoorRequest": {"delay": 0}}
            if command in (Command.LOCK_TRUNK, Command.UNLOCK_TRUNK):
                body = {f"{action}Request": {"delay": 0}}
            if command in (Command.HONK, Command.FLASH):
                body = {"action": ["Honk" if command == Command.HONK else "Flash"], "delay": 0, "duration": 1}
                if legacy:
                    body = {"alertRequest": body}
            metadata = ResponseMetadata()
            response = await request_json(
                self.auth.session, "POST", command_url, GM_HOST,
                headers={**self._mobile_headers(token), "push-request": "allow"},
                json={} if legacy and body is None else body, allow_empty=True, response_metadata=metadata,
                stage="vehicle_command",
            )
            receipt = CommandReceipt.from_response(response, command_url=command_url, location=metadata.location)
            if command == Command.CHARGE_NOW:
                receipt = _mobile_charging_receipt(receipt, response, vin, self.known_ev_id(vin))
        if receipt.status not in {CommandStatus.FAILED, CommandStatus.CANCELED} and (response.get("error") or response.get("errors")):
            raise CloudError(stage="ev_command" if uses_ev_session else "vehicle_command", reason="command_response_error")
        return receipt

    async def command_status(
        self, vin: str, receipt: CommandReceipt, *, can_check: Callable[[], bool] | None = None,
    ) -> CommandPoll:
        if not receipt.status_url or not receipt.request_id:
            return CommandPoll(CommandStatus.SUBMITTED)
        token = await self._vehicle_token(vin)
        # Token renewal may have yielded long enough for push to reconnect.
        if can_check is not None and not can_check():
            return CommandPoll(CommandStatus.IN_PROGRESS)
        response = await request_json(
            self.auth.session, "GET", receipt.status_url, GM_HOST,
            headers={**self._mobile_headers(token), "push-request": "allow"},
        )
        result = CommandReceipt.from_response(response)
        if result.request_id != receipt.request_id or response.get("requestId", receipt.request_id) != receipt.request_id:
            return CommandPoll(CommandStatus.SUBMITTED)
        if result.status not in {CommandStatus.FAILED, CommandStatus.CANCELED} and (response.get("error") or response.get("errors")):
            return CommandPoll(CommandStatus.SUBMITTED)
        return CommandPoll(result.status, response)
