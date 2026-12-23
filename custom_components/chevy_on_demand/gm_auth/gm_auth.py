"""Browser PKCE and serialized GM session refresh."""

# Adapted from babgvant/hass-mychevrolet (MIT). See LICENSE.

from __future__ import annotations

import asyncio
import re
import secrets
import time
from base64 import urlsafe_b64encode
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
from math import isfinite
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
import jwt

from ..http import (
    GM_HOST,
    VIN_PATTERN,
    AuthError,
    CloudError,
    request_json,
    trusted_url,
)
from .constants import (
    AUTH_HOST,
    AUTH_REDIRECT_URI,
    CLIENT_ID,
    DISCOVERY_URL,
    GM_TOKEN_ENDPOINT,
    GM_TOKEN_SCOPE,
    OIDC_ISSUER,
    SCOPE_STRING,
)
from .scope_diagnostics import UPGRADE_SCOPE, ScopeReport, response_words, scope_report

SaveToken = Callable[[str], Awaitable[None]]


def _granted_scopes(scope: object) -> frozenset[str] | None:
    """Retain the complete grant only in memory, separate from filtered diagnostics."""
    words = response_words(scope)
    return frozenset(words) if words else None


def _priv_scope_label(scopes: frozenset[str] | None) -> str:
    """A missing or ambiguous response cannot establish a grant."""
    if scopes is None:
        return "unknown"
    return "present" if "priv" in scopes else "absent"


@dataclass
class BrowserAttempt:
    """In-memory PKCE challenge bound to one Home Assistant flow."""

    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    state: str = field(default_factory=lambda: secrets.token_urlsafe(24), repr=False)
    nonce: str = field(default_factory=lambda: secrets.token_urlsafe(24), repr=False)
    deadline: float = field(default_factory=lambda: time.monotonic() + 600)
    consumed: bool = False

    def url(self, endpoint: str) -> str:
        """Build the GM sign-in URL."""
        challenge = urlsafe_b64encode(sha256(self.verifier.encode()).digest())
        return f"{endpoint}?{
            urlencode(
                {
                    'client_id': CLIENT_ID,
                    'redirect_uri': AUTH_REDIRECT_URI,
                    'response_type': 'code',
                    'response_mode': 'query',
                    'scope': SCOPE_STRING,
                    'code_challenge': challenge.rstrip(b'=').decode(),
                    'code_challenge_method': 'S256',
                    'state': self.state,
                    'nonce': self.nonce,
                }
            )
        }"

    def code(self, redirect: str) -> str:
        """Validate redirect, CSRF token and single-use authorization code."""
        if self.consumed or time.monotonic() >= self.deadline or len(redirect) > 32768:
            raise AuthError
        try:
            target = urlsplit(redirect.strip())
            params = parse_qs(target.query, keep_blank_values=True, max_num_fields=16)
        except ValueError:
            raise AuthError from None
        expected = urlsplit(AUTH_REDIRECT_URI)
        states = params.get("state", [])
        codes = params.get("code", [])
        if (
            (target.scheme, target.netloc) != (expected.scheme, expected.netloc)
            or target.path not in (expected.path, "/")
            or target.fragment
            or {"error", "access_token", "id_token", "refresh_token"}.intersection(params)
            or len(states) != 1
            or not secrets.compare_digest(states[0].encode(), self.state.encode())
            or len(codes) != 1
            or not codes[0]
        ):
            raise AuthError
        self.consumed = True
        return codes[0]


class GMAuth:
    """One serialized token session per GM account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        device_id: str,
        refresh_token: str = "",
        *,
        subject: str | None = None,
        save: SaveToken | None = None,
    ) -> None:
        self.session = session
        self.device_id = device_id
        self.refresh_token = refresh_token
        self.subject = subject
        self.save = save
        self._lock = asyncio.Lock()
        self._gm_token = ""
        self._gm_expires = 0.0
        # EV sessions can track a bearer replacement without keeping a copy.
        self.mobile_generation = 0
        self._gm_scopes: frozenset[str] | None = None
        self._scope_reports: dict[str, ScopeReport] = {}
        self.charge_limit_priv = "not_requested"
        self.authorized_vins: list[str] = []
        self._ms_token = ""
        self._ms_expires = 0.0
        self._metadata: dict[str, Any] = {}
        self._jwks: dict[str, Any] = {}
        self._persist_pending = False
        self._blocked_until = 0.0
        self._revoked = False

    async def metadata(self) -> dict[str, Any]:
        """Use the official policy's pinned issuer and same-origin endpoints."""
        if not self._metadata:
            data = await request_json(self.session, "GET", DISCOVERY_URL, AUTH_HOST)
            if data.get("issuer") != OIDC_ISSUER or any(
                not isinstance(data.get(key), str)
                or not trusted_url(data[key], AUTH_HOST)
                for key in ("authorization_endpoint", "token_endpoint", "jwks_uri")
            ):
                raise CloudError
            self._metadata = data
        return self._metadata

    async def _verify(self, token: Any, *, nonce: str | None = None) -> dict[str, Any]:
        if not isinstance(token, str) or not token:
            raise AuthError
        metadata = await self.metadata()
        try:
            kid = jwt.get_unverified_header(token).get("kid")
            key = self._jwks.get(kid)
            if key is None:
                jwks = await request_json(
                    self.session, "GET", metadata["jwks_uri"], AUTH_HOST
                )
                self._jwks = {
                    item["kid"]: jwt.PyJWK.from_dict(item, algorithm="RS256").key
                    for item in jwks["keys"]
                    if isinstance(item, dict)
                    and item.get("kty") == "RSA"
                    and item.get("use", "sig") == "sig"
                }
                key = self._jwks[kid]
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=OIDC_ISSUER,
                audience=CLIENT_ID,
                options={"require": ["iss", "aud", "sub", "exp"]},
            )
            if nonce is not None and claims.get("nonce") != nonce:
                raise AuthError
            audience = claims["aud"]
            if (
                isinstance(audience, list)
                and len(audience) > 1
                and claims.get("azp") != CLIENT_ID
            ):
                raise AuthError
            if not isinstance(claims["sub"], str) or not claims["sub"].strip() or not isfinite(claims["exp"]):
                raise AuthError
            return claims
        except jwt.PyJWTError, KeyError, TypeError, ValueError:
            raise AuthError from None

    async def _post_ms(self, **form: str) -> dict[str, Any]:
        metadata = await self.metadata()
        try:
            return await request_json(
                self.session,
                "POST",
                metadata["token_endpoint"],
                AUTH_HOST,
                data={"client_id": CLIENT_ID, **form},
            )
        except CloudError as error:
            if not error.stage:
                error.stage = "microsoft_token"
            if error.invalid_grant or error.status in (401, 403):
                raise AuthError from None
            raise

    async def _accept(
        self, tokens: dict[str, Any], *, nonce: str | None = None
    ) -> None:
        access = tokens.get("access_token")
        refresh = tokens.get("refresh_token", self.refresh_token)
        if not isinstance(refresh, str) or not refresh:
            raise AuthError
        claims = await self._verify(access)
        if nonce is not None:
            identity = await self._verify(tokens.get("id_token"), nonce=nonce)
            if claims["sub"] != identity["sub"]:
                raise AuthError
            if "at_hash" in identity:
                digest = sha256(access.encode("ascii")).digest()
                expected = (
                    urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=").decode()
                )
                if identity["at_hash"] != expected:
                    raise AuthError
        if self.subject is not None and claims["sub"] != self.subject:
            raise AuthError
        self.subject = claims["sub"]
        self._ms_token = access
        self._ms_expires = claims["exp"]
        self._persist_pending |= self.refresh_token != refresh
        self.refresh_token = refresh
        await self._persist()

    async def _persist(self) -> None:
        if self._persist_pending and self.save:
            await self.save(self.refresh_token)
            self._persist_pending = False

    async def authorize(self, attempt: BrowserAttempt, redirect: str) -> None:
        """Exchange a validated callback for an account session."""
        code = attempt.code(redirect)
        tokens = await self._post_ms(
            grant_type="authorization_code",
            code=code,
            redirect_uri=AUTH_REDIRECT_URI,
            code_verifier=attempt.verifier,
            scope=SCOPE_STRING,
        )
        await self._accept(tokens, nonce=attempt.nonce)

    @property
    def scope_diagnostics(self) -> dict[str, ScopeReport]:
        """HA may retain previous states, so never mutate a published comparison."""
        return deepcopy(self._scope_reports)

    @property
    def gm_priv_scope(self) -> str:
        """Describe the current GM token for display only. Never authorize a request here."""
        if self._revoked or not self._gm_token or time.monotonic() >= self._gm_expires:
            return "unknown"
        return _priv_scope_label(self._gm_scopes)

    async def reject_access_token(self, token: str, *, reauth_required: bool = False) -> None:
        """Discard the bearer GM rejected while preserving a concurrent renewal."""
        async with self._lock:
            if self._gm_token == token:
                self.mobile_generation += 1
                self._gm_token = ""
                self._gm_expires = 0.0
                self._gm_scopes = None
                self.authorized_vins = []
                if reauth_required:
                    self._revoked = True

    def _check_session(self) -> float:
        """Use the same revocation and cooldown rules for both exchanges."""
        if self._revoked:
            raise AuthError
        now = time.monotonic()
        if now < self._blocked_until:
            raise CloudError(
                retry_after=self._blocked_until - now,
                stage="token_cooldown",
                reason="cooldown",
            )
        return now

    async def access_token(self) -> str:
        """Coalesce concurrent renewals and persist rotations before reuse."""
        async with self._lock:
            now = self._check_session()
            try:
                await self._persist()
                if now + 60 < self._gm_expires:
                    return self._gm_token
                # A failed renewal must not leave the previous grant on display.
                self._gm_scopes = None
                await self._ensure_account_token()
                return await self._exchange()
            except AuthError:
                self._revoked = True
                raise
            except CloudError as error:
                self._blocked_until = now + max(30, error.retry_after)
                raise
            except OSError:
                self._blocked_until = now + 30
                raise CloudError from None

    async def _ensure_account_token(self) -> None:
        """Refresh the verified account session under the token lock."""
        if time.time() + 60 >= self._ms_expires:
            if not self.refresh_token:
                raise AuthError
            result = await self._post_ms(
                grant_type="refresh_token",
                refresh_token=self.refresh_token,
            )
            await self._accept(result)

    async def _request_mobile_token(self, scope: str) -> dict[str, Any]:
        return await request_json(
            self.session,
            "POST",
            GM_TOKEN_ENDPOINT,
            GM_HOST,
            headers={"Accept": "application/json"},
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": self._ms_token,
                "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "scope": scope,
                "device_id": self.device_id,
            },
        )

    async def _exchange(self) -> str:
        # A new ordinary exchange starts a new comparison, even on failure.
        self._scope_reports = {"ordinary": scope_report(GM_TOKEN_SCOPE)}
        try:
            result = await self._request_mobile_token(GM_TOKEN_SCOPE)
        except CloudError as error:
            error.stage = "gm_token_exchange"
            if error.invalid_grant or error.status in (401, 403):
                raise AuthError from None
            raise
        return self._install_mobile_token(result)

    def _install_mobile_token(self, result: dict[str, Any], *, upgrade_vin: str | None = None) -> str:
        """Validate before replacing the one shared mobile token under the account lock."""
        token, lifetime, vins, claims = self._parse_mobile_token(result)
        scope = result.get("scope")
        granted = _granted_scopes(scope)
        if upgrade_vin is None:
            self._scope_reports["ordinary"] = scope_report(GM_TOKEN_SCOPE, scope, claims)
        else:
            if upgrade_vin not in vins:
                raise CloudError(reason="vehicle_not_authorized")
            # Capture the reason for an incomplete grant before rejecting it.
            # Never use the diagnostic lists or unverified claims to authorize.
            self._scope_reports["privileged"] = scope_report(UPGRADE_SCOPE, scope, claims)
            if granted is None or "priv" not in granted:
                self.charge_limit_priv = _priv_scope_label(granted)
                raise CloudError(reason="priv_scope_unconfirmed")
            # GM may omit a requested scope (such as msso) from both responses.
            # Every permission actually held by the current token must survive.
            if not self._gm_scopes or not self._gm_scopes.issubset(granted):
                raise CloudError(reason="incomplete_mobile_scope")
            self.charge_limit_priv = "present"

        self.mobile_generation += 1
        self.authorized_vins = vins
        self._gm_token = token
        self._gm_expires = time.monotonic() + lifetime
        self._gm_scopes = granted
        return token

    @staticmethod
    def _parse_mobile_token(result: dict[str, Any]) -> tuple[str, float, list[str], dict]:
        """Validate the mobile response before changing session state."""
        token = result.get("access_token")
        try:
            lifetime = float(result["expires_in"])
        except KeyError, ValueError, TypeError, OverflowError:
            raise CloudError(
                stage="gm_token_exchange", reason="invalid_token"
            ) from None
        if (
            not isinstance(token, str)
            or not token
            or not isfinite(lifetime)
            or lifetime <= 0
        ):
            raise CloudError(stage="gm_token_exchange", reason="invalid_token")
        # GM occasionally issues a bearer without vehicle authorization, which
        # makes discovery fail with 5xx/404. Never cache it; retry later.
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
            vehicles = claims.get("vehs")
        except jwt.PyJWTError:
            raise CloudError(stage="gm_token_exchange", reason="missing_vehicles") from None
        vins = (
            [
                item["vin"].upper()
                for item in vehicles
                if isinstance(item, dict)
                and isinstance(item.get("vin"), str)
                and VIN_PATTERN.fullmatch(item["vin"].upper())
            ]
            if isinstance(vehicles, list)
            else []
        )
        if not vins:
            raise CloudError(stage="gm_token_exchange", reason="missing_vehicles")
        # This is a service bearer received directly from GM over TLS. Its VIN
        # list only selects what to request; GM authorizes every request itself.
        return token, lifetime, list(dict.fromkeys(vins)), claims

    async def charge_limit_token(self, current: str, vin: str) -> str:
        """Upgrade only for an eligible target. Ordinary renewal requests the base scopes."""
        async with self._lock:
            self.charge_limit_priv = "failed"
            now = self._check_session()
            if current != self._gm_token or vin not in self.authorized_vins or now >= self._gm_expires:
                raise CloudError(reason="vehicle_not_authorized")
            if not self._gm_scopes:
                raise CloudError(reason="ordinary_scope_unconfirmed")
            if "priv" in self._gm_scopes:
                self.charge_limit_priv = "existing"
                return current

            try:
                await self._persist()
                await self._ensure_account_token()
                return await self._charge_limit_exchange(vin)
            except AuthError:
                self._revoked = True
                raise
            except CloudError as error:
                # A refused optional scope leaves the standard session intact.
                if error.retry_after or error.status == 429:
                    delay = max(error.retry_after, 60 if error.status == 429 else 0)
                    self._blocked_until = time.monotonic() + delay
                raise

    async def _charge_limit_exchange(self, vin: str) -> str:
        self._scope_reports["privileged"] = scope_report(UPGRADE_SCOPE)
        try:
            result = await self._request_mobile_token(UPGRADE_SCOPE)
            return self._install_mobile_token(result, upgrade_vin=vin)
        except CloudError as error:
            error.stage = "charge_limit_auth"
            if error.invalid_grant:
                raise AuthError from None
            if error.status in (401, 403) or error.oauth_error == "invalid_scope":
                self.charge_limit_priv = "denied"
            raise

    def check_charge_limit_token(self, token: str) -> None:
        """Opening GM One can outlast the grant or overlap another token exchange."""
        if (self._revoked or token != self._gm_token or not self._gm_scopes or "priv" not in self._gm_scopes
                or time.monotonic() >= self._gm_expires):
            raise CloudError(reason="priv_scope_expired")

    async def notification_identity(self, bearer: str) -> tuple[str, str]:
        """Use only the current account and the GM bearer issued for this session."""
        if not bearer or bearer != self._gm_token or not self.subject:
            raise AuthError
        identity = await self._verify(self._ms_token)
        if identity.get("sub") != self.subject:
            raise AuthError
        profile = identity.get("ProfileID")
        if not isinstance(profile, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", profile):
            raise CloudError(reason="missing_profile")
        # GM may supply the contact address in either of its two login responses.
        try:
            claims = jwt.decode(bearer, options={"verify_signature": False})
        except jwt.PyJWTError:
            claims = {}
        emails = set()
        for record in (identity, claims):
            for key in ("email", "emails", "preferred_username", "signInNames.emailAddress", "unique_name", "emailAddress"):
                value = record.get(key)
                for address in value if isinstance(value, list) else [value]:
                    if isinstance(address, str) and re.fullmatch(r"[^@\s]{1,100}@[^@\s]{3,100}", address):
                        emails.add(address.lower())
        return profile, emails.pop() if len(emails) == 1 else ""

    async def remove(self, delete: Callable[[], Awaitable[None]]) -> None:
        """Prevent an in-flight rotation from recreating an unlinked token file."""
        async with self._lock:
            self._revoked = True
            self.mobile_generation += 1
            self.refresh_token = self._ms_token = self._gm_token = ""
            self._gm_scopes = None
            self._scope_reports.clear()
            self.save = None
            await delete()
