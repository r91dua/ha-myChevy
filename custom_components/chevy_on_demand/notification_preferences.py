"""Interpret GM notification preferences without retaining the contact directory."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import re

from .http import CloudError

NAME = "Home Assistant"
APP = "MYBRAND_MOBILE_APP"
# Only vehicle alerts from the app's notification catalog. Never accept an
# arbitrary category as a URL component or enroll in offers or location masking.
CATEGORIES = (
    "TRIP_INSIGHT_INDIV", "CHARGING", "EV", "LOCATION_ALERTS", "EMER_ALERT",
    "THEFT", "CONNECTED_CAMERA", "PROGNOSTIC_ALERT", "PROACTIVE_ALERT",
    "OVD", "SRVC_MAINTNCE", "DATA_USAGE_NOTFN", "TRIP_INSIGHT_MONTHLY",
)
TRIPS = ("TRIP_INSIGHT_INDIV", "TRIP_INSIGHT_MONTHLY")
SCOPES = ("Vehicle", "Customer")
STATES = (
    "enabled", "disabled", "not_listed", "no_ha_contact", "ambiguous", "unknown",
    "scope_unverified", "category_disabled", "category_unknown", "inactive", "outside_active_list",
)


@dataclass(frozen=True)
class Preferences:
    present: bool
    charging: bool | None
    states: dict[str, str] = field(default_factory=dict, compare=False)
    details: dict[str, dict] = field(default_factory=dict, compare=False, kw_only=True)
    contact_flags: dict[str, bool] = field(default_factory=dict, compare=False, kw_only=True)
    scopes: dict[str, str] = field(default_factory=dict, compare=False, kw_only=True)
    # These values exist only between the lookup and verification. Never include
    # them in the entity, the push store, logs or the notification journal.
    ids: dict[str, str | int] = field(default_factory=dict, repr=False, compare=False)
    others: Counter = field(default_factory=Counter, repr=False, compare=False)
    identity: tuple[str, ...] = field(default=(), repr=False, compare=False)


def _fields(row):
    if not isinstance(row, dict):
        raise CloudError(reason="invalid_preferences")
    fields = {key.lower(): value for key, value in row.items() if isinstance(key, str)}
    if len(fields) != len(row):
        raise CloudError(reason="ambiguous_preferences")
    return fields


def _rows(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise CloudError(reason="invalid_preferences")
    return [_fields(row) for row in value]


def _flag(value):
    if type(value) is bool:
        return value
    if type(value) in (str, int):
        return {"true": True, "y": True, "1": True, "false": False, "n": False, "0": False}.get(
            str(value).lower()
        )
    return None


def _identifier(value):
    if type(value) is int and 0 < value < 2**63:
        return value
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        if not value.isdigit() or not value.startswith("0"):
            return value
    return None


def _id_key(value):
    # GM can serialize the same identifier as a number or a string.
    key = str(value).strip().lower()
    return key.lstrip("0") if key.isdigit() else key


def _scope(category, vin):
    """The app supplies a VIN for Vehicle types and omits it for Customer types."""
    scope = category.get("notificationtypecategory")
    if scope == "Vehicle" and category.get("vin") in (None, "", vin):
        return scope
    if (scope == "Customer" and category.get("code") not in TRIPS
            and category.get("vin") in (None, "")):
        return scope
    return None


def _status(category):
    values = [category[key] for key in ("status", "notificationtypestatus") if key in category]
    if not values:
        return "not_reported"
    if len(values) == 2 and values[0] != values[1]:
        return "ambiguous"
    return values[0] if values[0] in ("ACTIVE", "INACTIVE") else "unknown"


def _other_app_flags(code, others):
    """A shared activation could reach other app contacts. Never identify them."""
    flags = [flag for category, channel, _, _, _, flag in others if category == code and channel == APP]
    if not flags:
        return "none_listed"
    if True in flags:
        return "some_enabled"
    return "unknown" if None in flags else "all_disabled"


def _catalog_detail(category, contacts, scope, other_ids, vin):
    """Keep the shared switch separate from HA's own flag and contact availability."""
    detail = {
        "status": _status(category), "scope": scope or "unknown",
        "category_enabled": _flag(category.get("enabled")),
        "ha_contact": "missing", "ha_contact_enabled": None, "unique_contact_id": None,
    }
    if category.get("vin") not in (None, "", vin):
        detail.update(ha_contact="unverified", category_enabled=None)
    elif len(contacts) > 1:
        detail["ha_contact"] = "ambiguous"
    elif contacts:
        ident, receive = contacts[0]
        detail.update(ha_contact="matched", ha_contact_enabled=receive,
                      unique_contact_id=ident is not None and _id_key(ident) not in other_ids)
    return detail


def _state(category, matches, scope, other_ids):
    status = _status(category)
    if status == "INACTIVE":
        return "inactive"
    if status not in ("ACTIVE", "not_reported"):
        return "ambiguous"
    if scope is None:
        return "scope_unverified"
    if not matches:
        return "no_ha_contact"
    if len(matches) != 1:
        return "ambiguous"
    enabled = _flag(category.get("enabled"))
    if enabled is not True:
        return "category_disabled" if enabled is False else "category_unknown"
    ident, receive = matches[0]
    if ident is None or _id_key(ident) in other_ids:
        return "ambiguous"
    if receive is None:
        return "unknown"
    return "enabled" if receive else "disabled"


def preferences(data, device, vin, profile):
    """Match by installation UUID and name, never by position or name alone."""
    types = _fields(data).get("notificationtypes")
    if not isinstance(types, list):
        raise CloudError(reason="missing_preferences")
    categories = defaultdict(list)
    matches = defaultdict(list)
    others = Counter()
    other_ids = set()
    for category in _rows(types):
        code = category.get("code")
        if not isinstance(code, str):
            raise CloudError(reason="invalid_preferences")
        categories[code].append(category)
        for mechanism in _rows(category.get("contactmechanisms")):
            channel = mechanism.get("category")
            for contact in _rows(mechanism.get("contactmechanismdetails")):
                address = str(contact.get("address")).strip().lower()
                name = contact.get("customerissname")
                ident = contact.get("id")
                receive = _flag(contact.get("receivenotfn"))
                if channel == APP and address == device.lower():
                    if name != NAME:
                        raise CloudError(reason="different_device")
                    matches[code].append((_identifier(ident), receive))
                else:
                    # Compare other destinations across reads, including removed
                    # rows and duplicate IDs. Never copy them into a request.
                    key = _id_key(ident)
                    other_ids.add(key)
                    others[code, str(channel), key, address, str(name), receive] += 1

    states = {}
    ids = {}
    scopes = {}
    flags = {}
    details = {}
    for code in CATEGORIES:
        rows = categories.get(code, [])
        if len(rows) != 1:
            states[code] = "ambiguous" if rows else "not_listed"
            if rows:
                details[code] = {"status": "ambiguous", "scope": "unknown", "ha_contact": "ambiguous"}
            continue
        contacts = matches.get(code, [])
        # Showing a receiver flag does not authorize a change. Some GM
        # records omit scope or a contact ID even when delivery is enabled.
        if len(contacts) == 1 and contacts[0][1] is not None and rows[0].get("vin") in (None, "", vin):
            flags[code] = contacts[0][1]
        scope = _scope(rows[0], vin)
        details[code] = _catalog_detail(rows[0], contacts, scope, other_ids, vin)
        if code in ("TRIP_INSIGHT_INDIV", "THEFT") and scope == "Vehicle":
            details[code]["other_app_contacts"] = _other_app_flags(code, others)
        if scope:
            scopes[code] = scope
        states[code] = _state(rows[0], contacts, scope, other_ids)
        if states[code] in ("enabled", "disabled"):
            ids[code] = matches[code][0][0]
    return Preferences(
        bool(matches), flags.get("CHARGING"), states, ids, others, (profile, device, vin),
        scopes=scopes, contact_flags=flags, details=details,
    )
