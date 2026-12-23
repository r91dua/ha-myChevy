"""Read-only comparison of GM One push contacts with this HA installation."""

from uuid import UUID

from .http import CloudError

KINDS = ("missing", "ha_device", "other_uuid", "numeric", "other")
MATCHES = ("contact_number", "contact_value", "device_id", "none")
ISSUES = (
    "multiple_contacts", "invalid_contacts", "not_push", "missing_contact_number",
    "contact_number_mismatch", "contact_value_mismatch", "device_mismatch", "duplicate_alert",
)


def _kind(value, device):
    """Describe the identifier without keeping it, its length or a fingerprint."""
    if value is None:
        return "missing"
    if type(value) is int:
        return "numeric" if 0 < value < 2**63 else "other"
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        return "numeric" if 0 < int(value) < 2**63 else "other"
    if not isinstance(value, str):
        return "other"
    # Only accept canonical UUIDs or their compact spelling, ignoring case.
    try:
        parsed = UUID(value)
    except ValueError:
        return "other"
    if value.lower() not in (str(parsed), parsed.hex):
        return "other"
    return "ha_device" if str(parsed) == device else "other_uuid"


def safe_checks(checks, codes):
    """Re-apply the fixed vocabulary on restore. No contact data leaves this module."""
    if not isinstance(checks, dict):
        return {}
    allowed = {
        "contact_number": KINDS, "contact_value": KINDS, "device_id": KINDS,
        "matched_by": MATCHES, "issue": ISSUES,
    }
    result = {}
    for code in codes:
        row = checks.get(code)
        if isinstance(row, dict):
            result[code] = {key: row[key] for key, choices in allowed.items() if row.get(key) in choices}
            if type(row.get("number_matches_charging_id")) is bool:
                result[code]["number_matches_charging_id"] = row["number_matches_charging_id"]
    return result


def review_contact(contact, device, charging_id, check):
    """Determine a display-only match. Never supply a destination for a write."""
    number = contact.get("contactNumber")
    check.update(
        contact_number=_kind(number, device),
        contact_value=_kind(contact.get("contactValue"), device),
        device_id=_kind(contact.get("deviceId"), device),
        matched_by="none",
    )
    matches_charging_id = False
    if charging_id is not None and type(number) in (str, int):
        matches_charging_id = str(number) == str(charging_id)
        check["number_matches_charging_id"] = matches_charging_id

    if "contactValue" in contact and check["contact_value"] != "ha_device":
        raise CloudError(reason="contact_value_mismatch")
    if "deviceId" in contact and check["device_id"] != "ha_device":
        raise CloudError(reason="device_mismatch")
    if check["contact_number"] == "ha_device":
        check["matched_by"] = "contact_number"
        return

    # GM can return the directory contact UUID instead of the installation
    # UUID. Require both the unique CHARGING ID from this review and the
    # installation in contactValue on this row. This only verifies a reading.
    if (check["contact_number"] == "other_uuid" and matches_charging_id
            and check["contact_value"] == "ha_device"):
        check["matched_by"] = "contact_value"
        return

    # GM filters the GET by contactValue. A numeric record number may differ
    # from a UUID. Require an independent HA UUID on this exact contact.
    if check["contact_number"] in ("numeric", "missing"):
        for key in ("contact_value", "device_id"):
            if check[key] == "ha_device":
                check["matched_by"] = key
                return
    if number is None:
        raise CloudError(reason="missing_contact_number")
    raise CloudError(reason="contact_number_mismatch")
