"""An explicit adjustment of the vehicle's charge target."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import ChevyConfigEntry, OnDemandCoordinator
from .controls import async_add_supported_controls
from .vehicle import Command


async def async_setup_entry(
    hass: HomeAssistant, entry: ChevyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    for coordinator in entry.runtime_data.garage.values():
        if coordinator.is_electric is not False:
            async_add_supported_controls(entry, coordinator, "number", async_add_entities, [ChargeTarget(coordinator)])


class ChargeTarget(CoordinatorEntity[OnDemandCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Charge limit"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator: OnDemandCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_command_set_limit"

    @property
    def available(self) -> bool:
        return self.coordinator.command_available(Command.SET_LIMIT)

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is not None and self.coordinator.data.metrics is not None:
            return self.coordinator.data.metrics.charge_limit
        return None

    async def async_set_native_value(self, value: float) -> None:
        if not 1 <= value <= 100 or value % 1:
            raise HomeAssistantError("Enter a whole percentage from 1 to 100.")
        await self.coordinator.async_send(Command.SET_LIMIT, int(value))
