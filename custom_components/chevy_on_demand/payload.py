"""Bounded, redacted copies of decoded push data for opt-in troubleshooting."""

import json
import re

from .notifications import EV_TYPES
from .vehicle import CHARGE_STATES, COMMAND_LABELS, COMMAND_NAMES, PLUG_STATES

CONF_SAVE_PAYLOADS = "save_notification_payloads"
REDACTED = "[redacted]"
TRUNCATED = "[truncated]"
MAX_BYTES = 2048

# Preserve the field layout, but only retain values from known diagnostic
# vocabularies. New GM fields can contain arbitrary personal or account data.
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
    "priority", "data", "eventCode", "serviceCode", "moreInfo", "silentContent",
    "success", "error", "command", "status", "results", "soc", "cstate", "cplug",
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


def _silent_content(value: object):
    """Decode at most two JSON layers, including an escaped JSON object."""
    for _ in range(2):
        if not isinstance(value, str):
            break
        if len(value) > 8192:
            return TRUNCATED
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return REDACTED
    # A third layer or a scalar is not an EV response. Never retain raw text.
    return value if isinstance(value, dict) else REDACTED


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
    return result | marker


def redacted_payload(payload: object) -> dict | None:
    """Copy only safe JSON data. Never mutate the original or return it on error."""
    if not isinstance(payload, dict):
        return None
    remaining = 64

    def visit(value, name, depth):
        nonlocal remaining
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
            value = _silent_content(value)
            if not isinstance(value, dict):
                return value
        elif isinstance(value, str) and len(value) <= 8192 and value.lstrip().startswith(("{", "[")):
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
        return _bounded(visit(payload, "", 0))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
