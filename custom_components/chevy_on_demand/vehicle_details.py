"""Select vehicle capabilities for diagnostics without retaining GM account data."""

import re
from collections.abc import Mapping

from .notifications import VIN

# The same response includes account and postal data. Select sections before
# walking them, and never copy the original response or device records to HA.
_COMMAND_FIELDS = (
    "name",
    "isEligible",
    "isPrivSessionRequired",
    "inEligibleReason",
    "ineligibleReason",
    "serviceId",
    "metaData",
    "metadata",
    "supportedDiagnostics",
)
_PERMISSION_FIELDS = ("userPermissions", "accountPermissions", "devicePermissions")
_PRIVATE = re.compile(
    r"account|address|authorization|cookie|credential|customer|email|latitude|longitude|owner|postal|"
    r"password|phone|privatekey|secret|signature|token|username|(?:id|url|uri|vin|apikey)$|"
    r"^(?:lat|lng|lon|gps|pin|key|auth|user|device|serial|imei|firstName|lastName)$",
    re.I,
)
_LABEL = re.compile(r"[A-Za-z0-9_ .,:()/+%-]{1,128}")
_KEY = re.compile(r"[A-Za-z0-9_ .-]{1,80}")


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _contains_vin(text: str) -> bool:
    # A feature name can also be 17 letters long. Match the serial suffix
    # used by the push classifier so ordinary capability names survive.
    return any(match.group()[-4:].isdigit() for match in VIN.finditer(text.upper()))


def _capability(value: object, depth: int = 0):
    """Keep bounded capability labels, flags and nested command parameters."""
    if depth > 8:
        return None
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if len(result) >= 256:
                break
            if not isinstance(key, str) or not _KEY.fullmatch(key) or _contains_vin(key):
                continue
            if key != "serviceId" and _PRIVATE.search(re.sub(r"[_. -]", "", key)):
                continue
            if (clean := _capability(item, depth + 1)) is not None:
                result[key] = clean
        return result
    if isinstance(value, list):
        return [clean for item in value[:512] if (clean := _capability(item, depth + 1)) is not None]
    if isinstance(value, str):
        if (
            _LABEL.fullmatch(value)
            and not _contains_vin(value)
            and "://" not in value
            and not value.lower().startswith("bearer ")
        ):
            return value
    elif isinstance(value, bool) or (isinstance(value, (int, float)) and abs(value) <= 1_000_000_000):
        return value
    return None


def charging_permission(commands: Mapping, vin: str) -> str:
    """Check the selected vehicle before the diagnostic projection drops IDs."""
    rows = _object(commands.get("permissions")).get("devicePermissions")
    if not isinstance(rows, list):
        return "unknown"
    selected = [row for row in rows if isinstance(row, dict) and row.get("id") == vin]
    for row in selected:
        disabled = row.get("disabledPermissions", [])
        if isinstance(disabled, list) and any(
            (item.get("code") if isinstance(item, dict) else item) == "EV_DEFAULT_CHRG"
            for item in disabled
        ):
            return "disabled"
    if len(selected) == 1:
        allowed = selected[0].get("permissions")
        if isinstance(allowed, list) and "EV_DEFAULT_CHRG" in allowed:
            return "enabled"
    return "unknown"


def _permissions(permissions: dict) -> dict:
    """Device registrations can contain account-specific IDs next to permission lists."""
    selected = {}
    for key in _PERMISSION_FIELDS:
        entries = permissions.get(key)
        if key == "devicePermissions" and isinstance(entries, list):
            entries = [
                {k: row[k] for k in ("permissions", "disabledPermissions") if k in row}
                if isinstance(row, dict)
                else row
                for row in entries[:512]
            ]
        if isinstance(entries, (list, dict)):
            selected[key] = _capability(entries)
    return selected


def _diagnostics(commands: list[dict]) -> list[str] | None:
    """Derive the list from command metadata. Missing and explicitly empty differ."""
    names = {}
    supplied = False
    for command in commands:
        for section in (command, _object(command.get("metaData")), _object(command.get("metadata"))):
            entries = section.get("supportedDiagnostics")
            if not isinstance(entries, list):
                continue
            supplied = True
            for entry in entries:
                name = entry.get("name") if isinstance(entry, dict) else entry
                if isinstance(name, str) and name.strip():
                    names[name.strip()] = None
    return list(names) if supplied else None


def vehicle_details(response: Mapping) -> dict:
    """Project the verified vehicle's details from the existing eligibility GET."""
    metadata = _object(_object(response.get("metadata")).get("metadata"))
    commands = _object(response.get("commands"))
    return clean_details(
        {
            "architecture": metadata.get("primaryVehArchCd"),
            "rpo_codes": metadata.get("rpoCodes"),
            "features": metadata.get("features"),
            "permissions": commands.get("permissions"),
            "vehicle_commands": commands.get("vehicleCommands"),
        }
    )


def clean_details(data: object) -> dict:
    """Apply the same field selection to both fresh and restored details."""
    source = _object(data)
    result = {}
    if isinstance(architecture := _capability(source.get("architecture")), str):
        result["architecture"] = architecture
    if isinstance(codes := source.get("rpo_codes"), list):
        result["rpo_codes"] = [
            code
            for code in codes[:512]
            if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9]{1,8}", code)
        ]
    if isinstance(features := source.get("features"), (dict, list)):
        result["features"] = _capability(features)
    if isinstance(permissions := source.get("permissions"), dict):
        result["permissions"] = _permissions(permissions)
    if isinstance(records := source.get("vehicle_commands"), list):
        commands = []
        for record in records[:256]:
            if not isinstance(record, dict):
                continue
            command = _capability({key: record[key] for key in _COMMAND_FIELDS if key in record})
            if isinstance(command.get("name"), str):
                commands.append(command)
        result["vehicle_commands"] = commands
        if (diagnostics := _diagnostics(commands)) is not None:
            result["supported_diagnostics"] = diagnostics
    return result
