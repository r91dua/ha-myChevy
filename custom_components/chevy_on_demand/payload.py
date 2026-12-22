"""Keep Firebase diagnostic copies separate from filtered HTTP and legacy payloads."""

import json
import re

import orjson

from .ev_metrics import CHARGE_STATES, PLUG_STATES
from .notifications import EV_TYPES
from .vehicle import COMMAND_LABELS, COMMAND_NAMES

CONF_SAVE_PAYLOADS = "save_notification_payloads"
REDACTED = "[redacted]"
TRUNCATED = "[truncated]"
MAX_FIREBASE_BYTES = 32 * 1024
MAX_BYTES = 2048
MAX_RESULTS_BYTES = 16 * 1024
MAX_ENCODED_CHARS = 2 * MAX_RESULTS_BYTES

# Outside results, retain values only from known diagnostic vocabularies.
_FIELD = re.compile(r"[a-zA-Z_][a-zA-Z_.-]{0,47}")
_PRIVATE = re.compile(
    r"vin|account|address|auth|cookie|credential|customer|device|email|identity|private|"
    r"latitude|longitude|location|password|phone|profile|secret|signature|token|"
    r"user|(?:id|key|pin|url|uri)$|^(?:lat|lng|lon|gps|coordinates|from|ref|message)$"
)
_PERCENT = {
    "soc", "stateofcharge", "battery", "batterylevel", "batterypercent",
    "batterypercentage", "chargelimit", "chargelevel", "targetchargelevel", "tcl",
}
_NUMBER = {"voltage", "chargevoltage", "power", "kw", "kwh", "range", "ravg", "tclravg", "minutesremaining"}
_CODES = {"code", "error", "statuscode", "errorcode", "resultcode", "responsecode", "httpstatus"}
_NUMERIC = _PERCENT | _NUMBER | _CODES
# Visit the envelope and useful EV fields before optional data can exhaust the
# capture budget. Preserve the order of results, especially the first record.
_ORDER = {name: i for i, name in enumerate((
    "results", "priority", "data", "eventCode", "serviceCode", "moreInfo", "silentContent",
    "success", "error", "command", "status", "soc", "cstate", "cplug",
    "tcl", "ravg", "kwh", "cmode", "ign",
))}


def _normalized(value: str) -> str:
    return re.sub(r"[ _.-]", "", value.lower())


# Accept known labels wherever GM puts them, including nested data envelopes.
_LABELS = set("""
    evcommandresponse commandresponse evtelemetry refresh refreshvehicledata
    refreshevtelemetry getvehiclechargingmetrics requestvehiclechargingmetrics
    getvehiclechargingmetricsrequest getvehiclechargingmetricsresponse
    getvehicledata getvehiclelocation getvehiclestatus vehicledata vehiclestatus
    lock unlock lockdoor unlockdoor lockdoors unlockdoors doorlock doorunlock
    remotestart remotestop cancelremotestart start stop startcharging stopcharging
    setchargelimit settargetchargelevel startclimate stopclimate horn lights
    chargingstarted chargingcompleted chargingstopped chargingaborted charginginterrupted
    pluggedin notconnected immediate delayed
    success successful succeeded ok pending submitted inprogress accepted received
    partialsuccess completed failed failure denied error cancelled canceled timeout
    expired rejected aborted started stopped locked unlocked on off true false
""".split())


# Reuse only the fixed catalog in the package, never names from a live account.
for _catalog in (EV_TYPES, COMMAND_LABELS, CHARGE_STATES, PLUG_STATES):
    _LABELS.update(_normalized(label) for label in _catalog)
_LABELS.update(_normalized(label) for aliases in COMMAND_NAMES.values() for label in aliases)


def _scalar(name: str, value: object):
    if value is None or isinstance(value, bool):
        return value
    if name == "priority" and str(value).lower() in {"high", "normal", "0", "1", "2", "5", "10"}:
        return value
    if name == "servicecode" and value == "SILENT_PUSH":
        return value
    if isinstance(value, str) and len(value) <= 64:
        if value.isascii() and _normalized(value) in _LABELS:
            return value
    if name in _NUMERIC:
        token = str(value)
        if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", token):
            if name in _PERCENT and float(token) > 100:
                return REDACTED
            return value
    return REDACTED


def decode_silent_content(value: object):
    """Decode at most two JSON layers, including an escaped JSON object."""
    for _ in range(2):
        if not isinstance(value, str):
            break
        if len(value) > MAX_ENCODED_CHARS:
            return TRUNCATED
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return REDACTED
    # A third layer or a scalar cannot be used as an EV measurement.
    return value if isinstance(value, dict) else REDACTED


def firebase_payload(payload: object, *, restore: bool = False) -> dict | None:
    """Copy all fields of the decoded delivery, without receiver or session context.

    No command or event allowlist applies here. Even a message we cannot
    classify may contain the exact fields needed to understand a new GM event.
    """
    if not isinstance(payload, dict):
        return None
    truncated = {"_truncated": TRUNCATED}
    try:
        encoded = orjson.dumps(payload)
        if len(encoded) > MAX_FIREBASE_BYTES:
            return truncated
        result = orjson.loads(encoded)
        if not restore:
            # Preserve the readable JSON objects shown by previous versions.
            # Malformed or non-object content is useful too, so keep it verbatim.
            for section in (result, result.get("data")):
                if not isinstance(section, dict):
                    continue
                content = decode_silent_content(section.get("silentContent"))
                try:
                    if isinstance(content, dict):
                        # Verify the parsed copy is safe for HA serialization.
                        orjson.dumps(content)
                        section["silentContent"] = content
                    if isinstance(section.get("results"), str):
                        section["results"] = orjson.loads(_encode_results(section["results"]))
                except (ValueError, TypeError, RecursionError):
                    # Keep the original string if expansion cannot be represented.
                    continue
        # Deeply nested JSON can break HA's state and history serialization.
        # Check the expanded copy, including JSON that arrived inside strings.
        if len(orjson.dumps(result)) > MAX_FIREBASE_BYTES or _too_deep(result):
            return truncated
        return result
    except (ValueError, TypeError, OverflowError, RecursionError):
        return truncated


def _too_deep(value: object, depth: int = 0) -> bool:
    if depth > 32:
        return True
    if isinstance(value, dict):
        return any(_too_deep(child, depth + 1) for child in value.values())
    if isinstance(value, list):
        return any(_too_deep(child, depth + 1) for child in value)
    return False


def _bounded(result: dict) -> dict:
    """Trim low-priority trailing fields before dropping an entire response."""
    if len(json.dumps(result, separators=(",", ":"))) <= MAX_BYTES:
        return result
    marker = {"_truncated": TRUNCATED}
    while len(json.dumps(result | marker, separators=(",", ":"))) > MAX_BYTES:
        container = result
        key = next(reversed(result))
        while isinstance(child := container[key], (dict, list)) and child:
            container = child
            key = next(reversed(child)) if isinstance(child, dict) else -1
        container.pop(key)
    result.update(marker)
    return result


def _encode_results(value: object) -> bytes:
    """Accept JSON containers sent as FCM strings as well as native results."""
    if isinstance(value, str) and len(value) <= MAX_ENCODED_CHARS and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            # A text result is itself a valid value.
            pass
    return orjson.dumps(value)


def captured_payload(payload: object) -> dict | None:
    """Filter HTTP status and legacy history. Preserve their existing results policy."""
    if not isinstance(payload, dict):
        return None
    remaining = 64
    results_budget = MAX_RESULTS_BYTES
    # Keep results out of the envelope's node, depth and byte limits. Each
    # reserved slot is replaced with a detached copy only if it fits in full.
    slots: list[tuple[dict, str, bytes]] = []

    def visit(value, name, depth):
        nonlocal remaining, results_budget
        remaining -= 1
        if depth > 6 or value == TRUNCATED:
            return TRUNCATED
        if _PRIVATE.search(name):
            return REDACTED
        # FCM data values can themselves be JSON strings. Apply the same rules
        # to their contents instead of exposing the original serialized string.
        if isinstance(value, str) and value == REDACTED:
            return REDACTED
        if name == "silentcontent":
            value = decode_silent_content(value)
            if not isinstance(value, dict):
                return value
        elif isinstance(value, str) and len(value) <= MAX_ENCODED_CHARS and value.lstrip().startswith(("{", "[")):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                return REDACTED
        if isinstance(value, dict):
            result = {}
            for key in sorted(value, key=lambda k: _ORDER.get(k, len(_ORDER))):
                if remaining <= 0:
                    result["_truncated"] = TRUNCATED
                    break
                if not isinstance(key, str) or not _FIELD.fullmatch(key):
                    result["_redacted"] = REDACTED
                    continue
                # Match the field itself, never lookalikes such as "requestResults".
                if key.lower() == "results":
                    remaining -= 1
                    result[key] = TRUNCATED
                    try:
                        encoded = _encode_results(value[key])
                    except (TypeError, ValueError, RecursionError):
                        continue
                    if len(encoded) <= results_budget:
                        slots.append((result, key, encoded))
                        results_budget -= len(encoded)
                    continue
                result[key] = visit(value[key], _normalized(key), depth + 1)
            return result
        if isinstance(value, list):
            items = []
            for child in value:
                if remaining <= 0:
                    items.append(TRUNCATED)
                    break
                items.append(visit(child, name, depth + 1))
            return items
        return _scalar(name, value)

    try:
        envelope = _bounded(visit(payload, "", 0))
        for parent, key, encoded in slots:
            if key in parent:
                parent[key] = orjson.loads(encoded)
        return envelope
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
