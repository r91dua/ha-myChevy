"""GM notification preferences and registration for this HA device only."""

from dataclasses import dataclass
from uuid import UUID

from .ev_session import APP_VERSION
from .http import GM_HOST, CloudError, request_json
from .vehicle import VehicleClient

BASE = f"https://{GM_HOST}/notif/cust/preferences/v1"
NAME = "Home Assistant"


@dataclass(frozen=True)
class Preferences:
    present: bool
    charging: bool | None


def preferences(data, device):
    """A registration may appear in multiple categories. Never target another device."""
    def lowercase(record):
        return {k.lower(): v for k, v in record.items()}

    types = lowercase(data).get("notificationtypes")
    if not isinstance(types, list):
        raise CloudError(reason="missing_preferences")
    present = False
    charging = None
    for record in types:
        category = lowercase(record)
        for item in category.get("contactmechanisms") or []:
            mechanism = lowercase(item)
            if mechanism.get("category") != "MYBRAND_MOBILE_APP":
                continue
            for row in mechanism.get("contactmechanismdetails") or []:
                contact = lowercase(row)
                if str(contact.get("address")).strip().lower() != device.lower():
                    continue
                if contact.get("customerissname") != NAME:
                    raise CloudError(reason="different_device")
                present = True
                if category.get("code") == "CHARGING":
                    value = str(contact.get("receivenotfn")).lower()
                    if value in ("true", "y", "1", "false", "n", "0"):
                        charging = value in ("true", "y", "1")
    return Preferences(present, charging)


class Notifications:
    def __init__(self, client: VehicleClient, vin: str):
        self.client = client
        self.vin = vin
        self.device = client.auth.device_id
        if str(UUID(self.device)) != self.device or UUID(self.device).version != 4:
            raise CloudError(reason="invalid_device")

    async def _session(self):
        token = await self.client._vehicle_token(self.vin)
        profile, email = await self.client.auth.notification_identity(token)
        headers = {**self.client._mobile_headers(token), "GCCX-Request-Channel": "Mobile"}
        return token, profile, email, headers

    async def lookup(self):
        _, profile, _, headers = await self._session()
        result = await request_json(
            self.client.auth.session, "GET", f"{BASE}/customers/{profile}/notificationTypes",
            GM_HOST, params={"status": "ACTIVE", "VIN": self.vin}, headers=headers, list_key="notificationTypes",
        )
        return preferences(result, self.device)

    async def register(self, receiver_token):
        bearer, _, email, headers = await self._session()
        if not email:
            raise CloudError(reason="missing_email")
        await request_json(
            self.client.auth.session, "POST", f"{BASE}/register", GM_HOST, allow_empty=True,
            headers={**headers, "GCCX-Request-Context": "UserClaims " + bearer},
            json={
                "deviceId": self.device, "customerIssName": NAME,
                "appId": "com.gm.chevrolet.nomad.ownership.owner", "appVersion": APP_VERSION,
                "pushNotificationId": receiver_token, "pushNotificationProvider": "FCM", "email": email,
            },
        )

    async def unregister(self):
        if (await self.lookup()).present:
            _, _, _, headers = await self._session()
            await request_json(
                self.client.auth.session, "POST", f"{BASE}/unregister/{self.device}",
                GM_HOST, allow_empty=True, headers=headers,
            )
