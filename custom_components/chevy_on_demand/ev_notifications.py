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
    if (not isinstance(row, dict) or row.get("vehicleId", vehicle) != vehicle
            or str(row.get("personId", person)) != person or row.get("deviceId", device) != device
            or any(row.get(key, vin) != vin for key in ("VIN", "vin", "vehicleVIN", "vehicleVin"))):
        raise CloudError(reason="unexpected_ev_contact")


def alert_states(response, identity, vin):
    """Reject a mixed-device response even though the GET is device-filtered."""
    device = identity[2]
    rows = response.get("results")
    if response.get("success") is not True or not isinstance(rows, list):
        raise CloudError(reason="invalid_ev_preferences")
    states = dict.fromkeys(EV_ALERTS, "not_listed")
    for row in rows:
        _check_identity(row, identity, vin)
        code = row.get("notificationType")
        if code not in EV_ALERTS:
            continue
        if states[code] != "not_listed":
            states[code] = "ambiguous"
            continue
        contacts = row.get("contacts")
        if not contacts:
            states[code] = "no_ha_contact"
            continue
        if not isinstance(contacts, list) or len(contacts) != 1 or not isinstance(contacts[0], dict):
            raise CloudError(reason="unexpected_ev_contact")
        contact = contacts[0]
        _check_identity(contact, identity, vin)
        if (contact.get("contactNumber") != device or contact.get("contactValue", device) != device
                or str(contact.get("contactType", "push")).lower() != "push"):
            raise CloudError(reason="unexpected_ev_contact")
        value = contact.get("isEnabled")
        states[code] = ("enabled" if value else "disabled") if type(value) is bool else "unknown"
    return states


class EVNotifications:
    """Keep GM One identifiers transient and bind each readback to the first read."""

    def __init__(self, api):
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
        if code not in AUTO_ALERTS or self.states.get(code) != "disabled":
            raise CloudError(reason="unverified_ev_alert")
        # Do not reuse a stale plan even if the POST times out.
        self.states = {}
        await self._request(code)

    async def _request(self, code=None):
        client = self.client
        mobile = await client._vehicle_token(self.vin)
        session = await client._ev_session(mobile, self.vin)
        identity = (session.person_id, session.vehicle_id, client.auth.device_id)
        if (not session.person_id or identity[2] != self.device
                or (self.identity is not None and self.identity != identity)):
            raise CloudError(reason="unexpected_ev_contact")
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
        if response.get("success", True) is not True or response.get("error") or response.get("errors"):
            raise CloudError(reason="ev_preferences_failed")
        _check_identity(response, identity, self.vin)
        if code is None:
            self.states = alert_states(response, identity, self.vin)
        client._accept_ev_header(self.vin, session, metadata.ev_token)
