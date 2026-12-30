"""Fixed Firebase labels for the notification journal, independent of payload capture."""

from .notification_preferences import CATEGORIES
from .notifications import CHARGE_CODES, EV_TYPES
from .vehicle import CABIN_START_COMMAND, COMMAND_LABELS, COMMAND_NAMES

# The Android client recognizes more codes than we have seen delivered to HA.
# These are display labels only. They cannot confirm a command or trigger a read.
_EVENT_CODES = {
    *CHARGE_CODES,
    "EV_COMMAND_RESPONSE", "SUBS_NOTFN", "THEFT_ALARM", "BOUNDARY_ALERT",
    "RIB_SUCCESS_SILENT", "RIB_FAILURE_SILENT", "RIB_SUCCESS", "RIB_FAILURE",
    "UNRIB_SUCCESS_SILENT", "UNRIB_FAILURE_SILENT", "UNRIB_SUCCESS", "UNRIB_FAILURE",
    "AUTO_RETRY_INPROGRESS", "AUTO_RETRY_RIB_FAILURE", "AUTO_RETRY_UNRIB_FAILURE",
    "DKS_PAIRING_NOTFN", "DIGITAL_KEY_UPDATE_NOTFN", "REQUEST_ACCOUNT_AND_VEHICLE_DATA",
    "HEMS_ERROR_NOTIFICATIONS", "HEMS_SCHEDULE_CONFLICT", "PRODUCT_PAGE_ONLINE_UPDATE",
    "VSMS_OTA_UPDATE_SUCCESS_DOWNLOAD", "VSMS_OTA_UPDATE_PROGRESS_INSTALL",
    "VSMS_OTA_UPDATE_SCHEDULE_INSTALL", "VSMS_OTA_UPDATE_SUCCESS_INSTALL",
    "VSMS_OTA_UPDATE_SCHEDULE_CANCEL", "VSMS_OTA_UPDATE_FAILURE",
    "VSMS_OTA_UPDATE_INSTALLNOW_FAILURE", "VSMS_OTA_UPDATE_SCHEDULE_FAILURE",
    "VSMS_OTA_UPDATE_RESCHEDULE_FAILURE", "VSMS_OTA_UPDATE_SCHEDULE_CANCEL_FAILURE",
}
_ROUTES = {
    "Charge", "ChargingStationScoreReview", "Dashboard", "Default", "VehicleHealth",
    "VehicleUpdates", "OtaSoftware", "VehicleCamerasScreen", "TripHistoryDetails",
    "TripHistoryMonthly",
}
_ACTIONS = {action for aliases in COMMAND_NAMES.values() for action in aliases}
_ACTIONS.update(COMMAND_LABELS)
_ACTIONS.add(CABIN_START_COMMAND)

# A preference name is useful only when the message actually contains it.
# Never infer trip enrollment from an app destination or inspect free text.
_FIELDS = {
    "event_code": ("eventCode", _EVENT_CODES.union(CATEGORIES)),
    "service_code": ("serviceCode", {"SILENT_PUSH", "BOUNDARY_ALERT", *CHARGE_CODES, *CATEGORIES}),
    "route_to": ("routeTo", _ROUTES),
    "message_type": ("type", _ACTIONS.union(CATEGORIES, EV_TYPES)),
    "notification_type": ("notificationType", EV_TYPES.union(CATEGORIES)),
}


def _label(value: object, allowed: set[str]) -> str:
    # Even a short, code-like string could be a VIN, a token or a trip ID.
    return value if isinstance(value, str) and value in allowed else "unknown"


def firebase_details(payload: object) -> dict[str, str]:
    """Read explicit fields only, preferring the GM data envelope over outer fields."""
    if not isinstance(payload, dict):
        return {}
    sections = (payload.get("data"), payload, payload.get("notification"))
    details = {}
    for name, (key, allowed) in _FIELDS.items():
        for section in sections:
            if isinstance(section, dict) and key in section:
                details[name] = _label(section[key], allowed)
                break
    return details


def restore_details(saved: object) -> dict[str, str]:
    """Reapply the same field and value limits before exposing a stored summary."""
    if not isinstance(saved, dict):
        return {}
    return {
        name: _label(saved[name], allowed)
        for name, (_, allowed) in _FIELDS.items() if name in saved
    }
