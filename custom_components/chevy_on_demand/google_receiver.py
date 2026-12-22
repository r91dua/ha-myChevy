"""Enroll a receiver with Google without passing any GM account data."""

import asyncio

import aiohttp
from firebase_messaging import FcmRegisterConfig
from firebase_messaging.const import GCM_CHECKIN_URL, GCM_REGISTER_URL
from firebase_messaging.fcmregister import FcmRegister

from . import firebase_config
from .http import CloudError


def firebase_settings():
    return FcmRegisterConfig(
        firebase_config.PROJECT_ID, firebase_config.APP_ID, firebase_config.API_KEY,
        firebase_config.MESSAGING_SENDER_ID, bundle_id="ha.equinox.receiver",
    )


def registration_trace():
    """Retry only this channel's transient registration error, with the same ID."""
    trace = aiohttp.TraceConfig()
    seen = set()
    retry = 0
    allowed = {
        GCM_CHECKIN_URL, GCM_REGISTER_URL,
        f"https://firebaseinstallations.googleapis.com/v1/projects/{firebase_config.PROJECT_ID}/installations",
        f"https://fcmregistrations.googleapis.com/v1/projects/{firebase_config.PROJECT_ID}/registrations",
    }

    async def before(session, context, params):
        url = str(params.url)
        if url not in allowed or params.method != "POST":
            raise CloudError(reason="google_origin")
        if url in seen:
            if url != GCM_REGISTER_URL or not 1 <= retry <= 3:
                raise CloudError(reason="google_retry")
            await asyncio.sleep((1, 3, 7)[retry - 1])
        seen.add(url)

    async def after(session, context, params):
        nonlocal retry
        response = params.response
        if response.status != 200 or response.headers.get("Retry-After"):
            retry = 0
            raise CloudError(response.status, stage="google")
        if str(params.url) == GCM_REGISTER_URL:
            value = (await response.text()).strip()
            if value == "Error=PHONE_REGISTRATION_ERROR":
                retry += 1
            elif not value.startswith("token="):
                retry = 0
                raise CloudError(reason="google_registration")

    async def redirect(*args):
        raise CloudError(reason="redirect")

    trace.on_request_start.append(before)
    trace.on_request_end.append(after)
    trace.on_request_redirect.append(redirect)
    return trace


async def google_receiver():
    """Create one independent FCM receiver. No GM account data goes to Google."""
    async with asyncio.timeout(90), aiohttp.ClientSession(
        cookie_jar=aiohttp.DummyCookieJar(), trace_configs=[registration_trace()]
    ) as session:
        register = FcmRegister(firebase_settings(), http_client_session=session)
        register.CLIENT_TIMEOUT = aiohttp.ClientTimeout(total=15)
        channel = await register.gcm_check_in()
        gcm = await register.gcm_register(channel, retries=4) if channel else None
        if not gcm:
            raise CloudError(stage="google")
        keys = register.generate_keys()
        install = await register.fcm_install()
        result = await register.fcm_register(gcm, install, keys, retries=1) if install else None
        if not result or not isinstance(result.get("token"), str) or not result["token"]:
            raise CloudError(stage="firebase")
        # Keep only the listener material and the destination needed for GM.
        return {
            "gcm": {key: gcm[key] for key in ("android_id", "security_token", "app_id")},
            "keys": {key: keys[key] for key in ("private", "secret")},
            "token": result["token"],
        }
