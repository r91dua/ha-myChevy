"""Set up, migrate and tear down one Chevrolet config entry per vehicle."""

import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .coordinator import CONF_POLL_INTERVAL, EV_REFRESH_STATUS, MANUAL_REFRESH_STATUS, OnDemandCoordinator
from .gm_auth import GMAuth
from .http import AuthError
from .push import CONF_PUSH, VERIFY_PUSH, belongs_to
from .push_api import Notifications
from .snapshot import Snapshot
from .storage import DOMAIN, history_store, push_store, snapshot_store, token_store, valid_session
from .vehicle import DIRECT_COMMANDS, Command, VehicleClient

__all__ = [
    "CONFIG_ENTRY_MINOR_VERSION",
    "CONF_POLL_INTERVAL",
    "ChevyConfigEntry",
    "DOMAIN",
    "EV_REFRESH_STATUS",
    "INITIAL_READ_PENDING",
    "MANUAL_REFRESH_STATUS",
    "OnDemandCoordinator",
    "Snapshot",
    "async_migrate_entry",
    "async_remove_entry",
    "async_setup_entry",
    "async_unload_entry",
]

CONFIG_ENTRY_MINOR_VERSION = 4
INITIAL_READ_PENDING = "initial_read_pending"
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.DEVICE_TRACKER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
]
_LOGGER = logging.getLogger(__name__)


type ChevyConfigEntry = ConfigEntry[OnDemandCoordinator]


async def async_migrate_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> bool:
    if entry.version != 1:
        return False
    if entry.minor_version < CONFIG_ENTRY_MINOR_VERSION:
        registry = er.async_get(hass)
        vin = entry.data["vin"]
        for command in Command:
            if command == Command.SET_LIMIT:
                continue
            entity_id = registry.async_get_entity_id(
                "button", DOMAIN, f"{vin}_command_{command.name.lower()}"
            )
            if (
                not entity_id
                or not (entity := registry.async_get(entity_id))
                or entity.config_entry_id != entry.entry_id
            ):
                continue
            if command in DIRECT_COMMANDS:
                if entity.hidden_by == er.RegistryEntryHider.INTEGRATION:
                    registry.async_update_entity(entity_id, hidden_by=None)
            else:
                registry.async_update_entity(
                    entity_id,
                    device_id=None,
                    hidden_by=entity.hidden_by or er.RegistryEntryHider.INTEGRATION,
                )
        for platform, suffix in (("select", "actions_doors"), ("switch", "remote_climate_request")):
            entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{vin}_{suffix}")
            if (
                entity_id
                and (entity := registry.async_get(entity_id))
                and entity.config_entry_id == entry.entry_id
            ):
                registry.async_update_entity(
                    entity_id,
                    device_id=None,
                    disabled_by=entity.disabled_by or er.RegistryEntryDisabler.INTEGRATION,
                    hidden_by=entity.hidden_by or er.RegistryEntryHider.INTEGRATION,
                )
        hass.config_entries.async_update_entry(entry, minor_version=CONFIG_ENTRY_MINOR_VERSION)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> bool:
    """Restore the account and read telemetry once for a newly added vehicle."""
    if not entry.unique_id:
        raise ConfigEntryAuthFailed("Sign in to Chevrolet again.")
    store = token_store(hass, entry.unique_id)
    saved = await store.async_load()
    if not valid_session(saved, entry.unique_id):
        raise ConfigEntryAuthFailed("Sign in to Chevrolet again.")

    async def save(refresh_token: str) -> None:
        await store.async_save({"refresh_token": refresh_token, "subject": saved["subject"]})

    auth = GMAuth(
        async_get_clientsession(hass),
        entry.data["device_id"],
        saved["refresh_token"],
        subject=saved["subject"],
        save=save,
    )
    coordinator = entry.runtime_data = OnDemandCoordinator(hass, entry, VehicleClient(auth))
    await coordinator.async_restore_cache()
    await coordinator.push.async_restore_history()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    data = dict(entry.data)
    first = data.pop(INITIAL_READ_PENDING, False)
    verify = data.pop(VERIFY_PUSH, False)
    if first or verify:
        options = {CONF_PUSH: True, **entry.options}
        hass.config_entries.async_update_entry(entry, data=data, options=options)
    entry.async_on_unload(entry.add_update_listener(coordinator.async_apply_options))
    if first:
        await coordinator.async_refresh()
    await coordinator.push.configure(verify=verify)
    await coordinator.twin.configure()
    entry.async_on_unload(coordinator.async_add_listener(coordinator.twin.measurements_changed))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.twin.stop()
    entry.runtime_data.commands.cancel()
    await entry.runtime_data.push.configure(stop=True)
    await entry.runtime_data.push.history.async_close()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> None:
    coordinator = getattr(entry, "runtime_data", None)
    # Revoke only this device while the session is available. Clean up locally
    # even when the remote service is unavailable or a store is unreadable.
    receiver = push_store(hass, entry)
    if entry.unique_id:
        store = token_store(hass, entry.unique_id)
        try:
            record = await receiver.async_load()
            if belongs_to(record, entry) and record.get("registered"):
                if coordinator is not None:
                    client = coordinator.client
                else:
                    saved = await store.async_load()
                    if not valid_session(saved, entry.unique_id):
                        raise AuthError
                    client = VehicleClient(
                        GMAuth(
                            async_get_clientsession(hass),
                            entry.data["device_id"],
                            saved["refresh_token"],
                            subject=saved["subject"],
                        )
                    )
                async with asyncio.timeout(25):
                    await Notifications(client, entry.data["vin"]).unregister()
        except Exception:
            _LOGGER.warning("Could not confirm removal of the Home Assistant notification device at GM")
        if coordinator is not None:
            await coordinator.client.auth.remove(store.async_remove)
        else:
            await store.async_remove()
    await receiver.async_remove()
    await history_store(hass, entry).async_remove()
    if coordinator is not None:
        await coordinator.async_remove_cache()
    else:
        await snapshot_store(hass, entry.entry_id).async_remove()
