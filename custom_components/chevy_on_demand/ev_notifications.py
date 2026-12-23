"""GM One push preferences for one EV and this HA installation."""

import json

from .http import CloudError, EV_HOST, ResponseMetadata, request_json
from .vehicle import EV_URL

AUTO_ALERTS = (
    "charging.started", "completed", "aborted", "discharging", "pnc.failure",
    "public.session", "general.alert", "general.info",
)
# The plug-in reminder needs a schedule. News is outside vehicle activity.
EV_ALERTS = AUTO_ALERTS + ("plugin", "general.news")
EV_STATES = ("enabled", "disabled", "not_listed", "unknown", "no_ha_contact", "ambiguous")


def _check_identity(row, identity, vin):
    person, vehicle, device = identity
    if not isinstance(row, dict):
        raise CloudError(reason="malformed_row")
    if (row.get("vehicleId", vehicle) != vehicle
            or any(row.get(key, vin) != vin for key in ("VIN", "vin", "vehicleVIN", "vehicleVin"))):
        raise CloudError(reason="vehicle_mismatch")
    if str(row.get("personId", person)) != person:
        raise CloudError(reason="person_mismatch")
    if row.get("deviceId", device) != device:
        raise CloudError(reason="device_mismatch")


def _contact_state(contacts, identity, vin, read_only):
    """A filtered GET is insufficient proof that every returned row belongs to HA."""
    if contacts is None or contacts == []:
        return "no_ha_contact"
    if not isinstance(contacts, list):
        raise CloudError(reason="invalid_contacts")
    if len(contacts) != 1:
        raise CloudError(reason="multiple_contacts")
    contact = contacts[0]
    _check_identity(contact, identity, vin)
    if str(contact.get("contactType", "push")).lower() != "push":
        raise CloudError(reason="not_push")
    device = identity[2]
    number = contact.get("contactNumber")
    value = contact.get("contactValue")
    # UUIDs are case insensitive. Keep the exact-match requirement for writes.
    if read_only:
        number = number.lower() if isinstance(number, str) else number
        value = value.lower() if isinstance(value, str) else value
    if "contactValue" in contact and value != device:
        raise CloudError(reason="contact_value_mismatch")
    # The app filters by contactValue but its update uses contactNumber.
    # A value-only match can inform diagnostics, never a subsequent update.
    if number is None:
        if not read_only or value != device:
            raise CloudError(reason="missing_contact_number")
    elif number != device:
        raise CloudError(reason="contact_number_mismatch")
    flag = contact.get("isEnabled")
    if type(flag) is not bool:
        return "unknown"
    return "enabled" if flag else "disabled"


def alert_states(response, identity, vin, *, read_only=False):
    """Extract only the known alert flags after validating the response identity."""
    rows = response.get("results")
    if response.get("success") is not True and not (read_only and "success" not in response):
        raise CloudError(reason="missing_success")
    if not isinstance(rows, list):
        raise CloudError(reason="invalid_results")
    states = dict.fromkeys(EV_ALERTS, "not_listed")
    for row in rows:
        _check_identity(row, identity, vin)
        code = row.get("notificationType")
        if code not in EV_ALERTS:
            continue
        state = _contact_state(row.get("contacts"), identity, vin, read_only)
        states[code] = state if states[code] == "not_listed" else "ambiguous"
    if all(state == "not_listed" for state in states.values()):
        raise CloudError(reason="no_known_alerts")
    return states


class EVNotifications:
    """Keep GM One identifiers transient and bind each readback to the first read."""

    def __init__(self, api, *, read_only=False):
        self.read_only = read_only
        self.stage = "identity"
        self.client = api.client
        self.vin = api.vin
        self.device = api.device
        self.identity = None
        self.states = {}

    async def lookup(self):
        self.states = {}
        await self._request()
        return dict(self.states)

    async def enable(self, code):
        if self.read_only or code not in AUTO_ALERTS or self.states.get(code) != "disabled":
            raise CloudError(reason="unverified_ev_alert")
        # Do not reuse a stale plan even if the POST times out.
        self.states = {}
        await self._request(code)

    async def _request(self, code=None):
        if code is not None and self.read_only:
            raise CloudError(reason="unverified_ev_alert")
        client = self.client
        self.stage = "mobile_token"
        mobile = await client._vehicle_token(self.vin)
        self.stage = "ev_session"
        session = await client._ev_session(mobile, self.vin)
        self.stage = "identity"
        identity = (session.person_id, session.vehicle_id, client.auth.device_id)
        if not session.person_id:
            raise CloudError(reason="missing_person_id")
        if identity[2] != self.device or (self.identity is not None and self.identity != identity):
            raise CloudError(reason="receiver_changed")
        self.identity = identity
        params = {**client._ev_params(self.vin, session.sid), "varch": session.architecture}
        target = {"personId": session.person_id, "vehicleId": session.vehicle_id}
        if code is None:
            method, action = "GET", "getVehicleNotificationSettings"
            params.update(target, contactType="push", contactValue=self.device)
            options = {}
        else:
            method, action = "POST", "setVehicleNotificationSettings"
            # GM One's form encoder serializes a nested list as a JSON string.
            contact = {"contactNumber": self.device, "notificationType": code, "contactIsEnabled": True}
            options = {"data": {**target, "contactSettings": json.dumps([contact])}, "allow_empty": True}
        self.stage = "lookup" if code is None else "update"
        metadata = ResponseMetadata()
        try:
            response = await request_json(
                client.auth.session, method, f"{EV_URL}/vehicle/{action}", EV_HOST,
                params=params, headers={"x-gm-mobiletoken": mobile, "x-gm-token": session.token},
                response_metadata=metadata, **options,
            )
        except CloudError as err:
            if err.status in (401, 403) and client._ev_sessions.get(self.vin) is session:
                client._ev_sessions.pop(self.vin, None)
            raise
        self.stage = "response"
        if response.get("success", True) is not True or response.get("error") or response.get("errors"):
            raise CloudError(reason="ev_preferences_failed")
        _check_identity(response, identity, self.vin)
        if code is None:
            self.stage = "contacts"
            self.states = alert_states(response, identity, self.vin, read_only=self.read_only)
        # Only a fully successful reply can renew the shared session.
        if self.read_only and "success" not in response:
            return
        client._accept_ev_header(self.vin, session, metadata.ev_token)
