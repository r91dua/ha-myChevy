"""Bounded JSON requests to the known GM service origins."""

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any
from urllib.parse import urlsplit

import aiohttp

GM_HOST = "na-mobile-api.gm.com"
EV_HOST = "eve-vcn.ext.gm.com"
VIN_PATTERN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
GM_ERROR_CODE_PATTERN = re.compile(r"(?:[0-9]{1,9}|[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)*)")
OAUTH_ERRORS = {
    "invalid_grant",
    "invalid_request",
    "invalid_scope",
    "unauthorized_client",
    "unsupported_grant_type",
    "unsupported_subject_token_type",
}


@dataclass
class ResponseMetadata:
    location: str | None = None
    # This transient field must never be attached to telemetry or persisted.
    ev_token: str | None = field(default=None, repr=False)


class AuthError(Exception):
    """The user needs to sign in again."""


class CloudError(Exception):
    """GM did not return a usable response."""

    def __init__(
        self,
        status: int = 0,
        retry_after: float = 0,
        *,
        oauth_error: str = "",
        gm_error_code: str | None = None,
        stage: str = "",
        reason: str = "",
    ) -> None:
        super().__init__(f"GM HTTP {status}" if status else "GM response unavailable")
        self.status = status
        self.retry_after = retry_after
        self.invalid_grant = oauth_error == "invalid_grant"
        self.oauth_error = oauth_error
        self.gm_error_code = gm_error_code
        self.stage = stage
        self.reason = reason


def trusted_url(url: str, host: str) -> bool:
    """Pin requests to an exact HTTPS origin."""
    if any(ord(char) < 33 or char == "\\" for char in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and parts.netloc.lower() == host and not parts.fragment


def retry_delay(header: str) -> float:
    """Accept either standard Retry-After format."""
    try:
        seconds = float(header)
    except ValueError:
        try:
            when = parsedate_to_datetime(header)
            seconds = (when - datetime.now(UTC)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0
    return max(0, seconds) if isfinite(seconds) else 0


async def _read_gm_error_code(content: aiohttp.StreamReader) -> str | None:
    """Extract a short machine code from a bounded JSON error response."""
    body = bytearray()
    try:
        async with asyncio.timeout(1):
            async for chunk in content.iter_chunked(4096):
                if len(body) + len(chunk) > 4096:
                    return None
                body.extend(chunk)
        payload = json.loads(body)
    except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None

    records = [payload]
    error = payload.get("error")
    if isinstance(error, dict):
        records.append(error)
    if isinstance(errors := payload.get("errors"), list):
        records.extend(item for item in errors[:8] if isinstance(item, dict))
    candidates = [record.get(key) for record in records for key in ("errorCode", "error_code", "code")]
    candidates.append(error)
    for code in candidates:
        if type(code) is int:
            code = str(code)
        if (isinstance(code, str) and len(code) <= 32 and GM_ERROR_CODE_PATTERN.fullmatch(code)
                and not VIN_PATTERN.fullmatch(code.upper())):
            return code
    return None


async def request_json(
    session: aiohttp.ClientSession, method: str, url: str, host: str, *,
    list_key: str | None = None, allow_empty: bool = False, response_metadata: ResponseMetadata | None = None,
    timeout_seconds: float = 20, stage: str = "", read_forbidden_code: bool = False, **kwargs: Any,
) -> dict[str, Any]:
    """Request one response without logging bodies or following redirects."""
    if not trusted_url(url, host):
        raise CloudError(stage=stage, reason="invalid_origin")
    try:
        async with session.request(
            method,
            url,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            **kwargs,
        ) as response:
            status = response.status
            if not 200 <= status < 300:
                oauth_error = ""
                gm_error_code = None
                if status == 400 and kwargs.get("data"):
                    try:
                        error = json.loads(await response.content.read(4096))
                        code = error.get("error") if isinstance(error, dict) else None
                        if isinstance(code, str) and code in OAUTH_ERRORS:
                            oauth_error = code
                    except (ValueError, UnicodeError):
                        pass
                if status == 403 and read_forbidden_code:
                    gm_error_code = await _read_gm_error_code(response.content)
                raise CloudError(
                    status,
                    retry_delay(response.headers.get("Retry-After", "")),
                    oauth_error=oauth_error,
                    gm_error_code=gm_error_code,
                    stage=stage,
                )
            if host == EV_HOST and response_metadata is not None:
                # aiohttp response headers are case insensitive. Reject ambiguous updates.
                values = [value for key, value in response.headers.items() if key.lower() == "x-gm-token"]
                if values:
                    response_metadata.ev_token = values[0] if len(values) == 1 else ""
            if status == 202 and response_metadata is not None:
                response_metadata.location = response.headers.get("Location")
            body = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                body.extend(chunk)
                if len(body) > 1024 * 1024:
                    raise CloudError(status, stage=stage, reason="response_too_large")
            if allow_empty and not body:
                return {}
            try:
                result = json.loads(body)
            except (ValueError, UnicodeError):
                raise CloudError(status, stage=stage, reason="invalid_json") from None
    except (aiohttp.ClientError, TimeoutError):
        raise CloudError(stage=stage, reason="transport") from None
    if list_key and isinstance(result, list):
        return {list_key: result}
    if not isinstance(result, dict):
        raise CloudError(status, stage=stage, reason="unexpected_payload")
    return result
