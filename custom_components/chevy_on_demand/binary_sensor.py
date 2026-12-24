"""Diagnostic connection and registration status for this vehicle."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory


async def async_setup_entry(hass, entry, async_add_entities):
    for coordinator in entry.runtime_data.garage.values():
        async_add_entities([PushConnection(coordinator)])


class PushConnection(BinarySensorEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Push connection"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator):
        self._attr_unique_id = f"{coordinator.vin}_push_connection"
        self._attr_device_info = coordinator.device
        self.push = coordinator.push

    async def async_added_to_hass(self):
        self.push.entity_id = self.entity_id
        self.push.notify = self.async_write_ha_state

    async def async_will_remove_from_hass(self):
        self.push.notify = None
        self.push.entity_id = None

    @property
    def is_on(self):
        return self.push.connected

    @property
    def extra_state_attributes(self):
        return dict(self.push.attributes)
