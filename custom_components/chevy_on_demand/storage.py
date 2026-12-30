"""Private HA stores. Keep the on-disk names stable across upgrades."""

from hashlib import sha256
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

DOMAIN = "chevy_on_demand"


def account_key(subject: str) -> str:
    """Use the verified login subject to bind an entry to its stored session."""
    return sha256(subject.encode()).hexdigest()


def valid_session(saved: object, account: str) -> bool:
    """Reject malformed or accidentally swapped stores before using any token."""
    if not isinstance(saved, dict):
        return False
    token, subject = saved.get("refresh_token"), saved.get("subject")
    return (
        isinstance(token, str) and bool(token.strip())
        and isinstance(subject, str) and bool(subject.strip())
        and account_key(subject) == account
    )


def _private_store(hass: HomeAssistant, namespace: str, identifier: str) -> Store:
    # Never let a restored entry select a path outside its own store.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identifier):
        raise ValueError("Invalid Chevrolet storage identifier")
    return Store(hass, 1, f"{DOMAIN}.{namespace}{identifier}", private=True, atomic_writes=True)


def token_store(hass: HomeAssistant, account: str) -> Store[dict[str, str]]:
    """Only the GM subject and rotating refresh token belong here."""
    return _private_store(hass, "", account)


def snapshot_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return _private_store(hass, "snapshot.", entry_id)


def schedule_store(hass: HomeAssistant, identifier: str) -> Store:
    return _private_store(hass, "schedule.", identifier)


def push_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return _private_store(hass, "push.", entry.entry_id)


def vehicle_key(entry: ConfigEntry, vin: str) -> str:
    """Reserve the original paths forever, even after removing the first car."""
    vehicle = account_key(vin)
    if vehicle == entry.data.get("storage_anchor", account_key(entry.data["vin"])):
        return entry.entry_id
    return f"{entry.entry_id}_{vehicle}"


def enrollment_store(hass: HomeAssistant, entry: ConfigEntry, vin: str) -> Store:
    return _private_store(hass, "alerts.", vehicle_key(entry, vin))


def history_store(hass: HomeAssistant, entry: ConfigEntry, vin: str | None = None) -> Store:
    key = entry.entry_id if vin is None else vehicle_key(entry, vin)
    return _private_store(hass, "notifications.", key)
