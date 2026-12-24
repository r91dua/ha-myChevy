"""Classify incoming messages without retaining their content."""

from hashlib import sha256
import json
import re

EV_TYPES = {
    "charging.started", "completed", "aborted", "plugin", "discharging", "pnc.failure",
    "public.session", "general.alert", "general.info", "general.news",
}

VIN = re.compile(r"(?<![A-Z0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Z0-9])")
CHARGE = re.compile(r"\b(?:charg(?:e|ed|ing)|plug(?:ged)? in|unplugged)\b", re.I)


def notification_type(payload):
    """Accept only known GM setting names in an explicit notificationType field."""
    if not isinstance(payload, dict):
        return None
    for section in (payload, payload.get("data"), payload.get("notification")):
        if isinstance(section, dict):
            value = section.get("notificationType")
            if isinstance(value, str) and value.lower() in EV_TYPES:
                return value.lower()
    return None


def digest(value):
    return sha256(value.upper().encode()).hexdigest()


def _extract(payload):
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).upper()
    return text, {v for v in VIN.findall(text) if v[-4:].isdigit()}


def delivery_vin(payload):
    """Require one unambiguous identity before dispatching a shared delivery."""
    try:
        _, vins = _extract(payload)
    except (ValueError, TypeError, RecursionError):
        return None
    if len(vins) != 1 or not isinstance(payload, dict):
        return None
    vin = vins.pop()
    for section in (payload, payload.get("data"), payload.get("notification")):
        if isinstance(section, dict) and "vin" in section and section["vin"] != vin:
            return None
    return vin


def classify(payload, vehicle):
    """Only return fixed labels. Raw notification data may be sensitive."""
    try:
        text, vins = _extract(payload)
    except (ValueError, TypeError, RecursionError):
        return "other", "unidentified"
    match = "unidentified" if not vins else (
        "matched" if len(vins) == 1 and digest(vins.pop()) == vehicle else "other"
    )
    if "EV_COMMAND_RESPONSE" in text:
        return "command_response", match
    if code := notification_type(payload):
        if code in {"charging.started", "aborted", "completed"}:
            return "charging_hint", match
        return "other", match
    if CHARGE.search(text.replace("_", " ").replace("-", " ")):
        return "charging_hint", match
    return "other", match
