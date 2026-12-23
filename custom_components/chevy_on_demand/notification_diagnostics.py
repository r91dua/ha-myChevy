"""Fixed diagnostic fields for HA. Never save GM error text or a contact directory."""

from .http import AuthError, CloudError

EV_STAGES = (
    "cooldown", "mobile_token", "ev_session", "identity", "lookup", "update",
    "response", "contacts", "readback",
)
EV_REASONS = (
    "cooldown", "authorization", "transport", "http_error", "unexpected_error",
    "vehicle_not_authorized", "invalid_json", "unexpected_payload", "response_too_large", "missing_person_id",
    "receiver_changed", "vehicle_mismatch", "person_mismatch", "device_mismatch",
    "missing_contact_number", "contact_number_mismatch", "contact_value_mismatch",
    "not_push", "multiple_contacts", "invalid_contacts", "malformed_row",
    "missing_success", "invalid_results", "no_known_alerts", "ev_preferences_failed",
    "readback_mismatch", "ev_login_failed", "ev_missing_vehicle", "ev_missing_token",
    "invalid_ev_session", "unexpected_vehicle", "ev_session_expired",
    "ev_invalid_expiry", "ev_invalid_token", "ev_invalid_header", "ev_invalid_jwt",
)


def safe_ev_error(value):
    """Use the same projection for live errors and private-store restoration."""
    if not isinstance(value, dict) or value.get("stage") not in EV_STAGES:
        return {}
    reason = value.get("reason")
    result = {"stage": value["stage"], "reason": reason if reason in EV_REASONS else "unexpected_error"}
    status = value.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    return result


def ev_failure(stage, err):
    reason, status = "unexpected_error", None
    if isinstance(err, CloudError):
        status = err.status
        if err.reason in EV_REASONS:
            reason = err.reason
        elif status:
            reason = "http_error"
    elif isinstance(err, AuthError):
        reason = "authorization"
    elif isinstance(err, TimeoutError):
        reason = "transport"
    return safe_ev_error({"stage": stage, "reason": reason, "http_status": status})


def safe_catalog_row(row):
    """Discard unknown fields even if a restored store was edited externally."""
    if not isinstance(row, dict):
        return {}
    labels = {
        "status": ("ACTIVE", "INACTIVE", "not_reported", "unknown", "ambiguous"),
        "scope": ("Vehicle", "Customer", "unknown"),
        "ha_contact": ("matched", "missing", "ambiguous", "unverified"),
    }
    result = {key: row[key] for key, allowed in labels.items() if row.get(key) in allowed}
    for key in ("category_enabled", "ha_contact_enabled", "unique_contact_id"):
        result[key] = row.get(key) if type(row.get(key)) is bool else None
    return result
