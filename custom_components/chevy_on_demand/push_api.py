"""GM notification preferences and registration for this HA device only."""

from dataclasses import replace
from uuid import UUID

from .ev_session import APP_VERSION
from .http import GM_HOST, CloudError, request_json
from .notification_preferences import CATEGORIES, NAME, SCOPES, TRIPS, Preferences, preferences
from .vehicle import VehicleClient

BASE = f"https://{GM_HOST}/notif/cust/preferences/v1"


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

    async def lookup(self, *, include_inactive=False):
        _, profile, _, headers = await self._session()
        result = await request_json(
            self.client.auth.session, "GET", f"{BASE}/customers/{profile}/notificationTypes",
            GM_HOST, params={"status": "ALL" if include_inactive else "ACTIVE", "VIN": self.vin},
            headers=headers, list_key="notificationTypes",
        )
        prefs = preferences(result, self.device, self.vin, profile)
        if include_inactive:
            # A diagnostic listing must never authorize a write.
            return replace(prefs, ids={})
        return prefs

    async def enable_contact(self, prefs: Preferences, code: str):
        """Match the native editor and the separate Trip Insights toggle."""
        scope = prefs.scopes.get(code)
        if (code not in CATEGORIES or prefs.states.get(code) != "disabled" or code not in prefs.ids
                or scope not in SCOPES or (code in TRIPS and scope != "Vehicle")):
            raise CloudError(reason="unverified_contact")
        bearer, profile, _, headers = await self._session()
        if (profile, self.device, self.vin) != prefs.identity:
            raise CloudError(reason="different_receiver")
        url = f"{BASE}/customers/{profile}/notificationTypes"
        patch = {
            "enabled": True,
            "PatchContactMechanisms": [
                {"ContactMechanismDetails": [{"id": prefs.ids[code], "receiveNotfn": True}]}
            ],
        }
        if scope == "Vehicle":
            patch["vin"] = self.vin
        if code in TRIPS:
            # The APK uses a one-element list here. Never send the onboarding
            # pair or a category-only toggle, both of which lack a destination.
            await request_json(
                self.client.auth.session, "PUT", url, GM_HOST, allow_empty=True,
                headers={**headers, "GCCX-Request-Context": "UserClaims " + bearer},
                json=[{"code": code, **patch}], list_key="notificationTypes",
            )
            return
        await request_json(
            self.client.auth.session, "POST", f"{url}/{code}", GM_HOST,
            headers=headers, allow_empty=True, json=patch,
        )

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
