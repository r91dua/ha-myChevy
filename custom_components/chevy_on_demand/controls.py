"""Show remote controls on the device after GM reports eligibility."""

from collections.abc import Sequence

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DOMAIN, ChevyConfigEntry


@callback
def async_add_supported_controls(
    entry: ChevyConfigEntry,
    platform: str,
    async_add_entities: AddConfigEntryEntitiesCallback,
    controls: Sequence[Entity],
) -> None:
    """Keep unsupported controls off the vehicle page and retain registry IDs."""
    coordinator = entry.runtime_data
    registry = er.async_get(coordinator.hass)
    devices = dr.async_get(coordinator.hass)
    added = set()

    @callback
    def update_controls() -> None:
        new_controls = []
        device = devices.async_get_device(identifiers=coordinator.device["identifiers"])
        for control in controls:
            unique_id = control.unique_id
            if unique_id is None:
                continue
            entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
            existing = registry.async_get(entity_id) if entity_id else None
            if existing and existing.config_entry_id == entry.entry_id:
                device_id = device.id if control.available and device else None
                if existing.device_id != device_id:
                    registry.async_update_entity(existing.entity_id, device_id=device_id)
            if control.available and unique_id not in added:
                added.add(unique_id)
                new_controls.append(control)
        if new_controls:
            async_add_entities(new_controls)

    entry.async_on_unload(coordinator.async_add_listener(update_controls))
    update_controls()
