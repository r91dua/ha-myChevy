"""Explicit vehicle reads and remote controls."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN, ChevyConfigEntry, OnDemandCoordinator
from .controls import async_add_supported_controls
from .vehicle import CLIMATE_COMMANDS, DIRECT_COMMANDS, Command


async def async_setup_entry(
    hass: HomeAssistant, entry: ChevyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    for coordinator in entry.runtime_data.garage.values():
        _add_vehicle(hass, entry, coordinator, async_add_entities)


def _add_vehicle(hass, entry, coordinator, async_add_entities):
    registry = er.async_get(hass)
    legacy: list[ButtonEntity] = [RefreshButton(coordinator)]
    if coordinator.is_electric is not False:
        legacy.append(EVRefreshButton(coordinator))
    controls: list[CommandButton] = [StopChargingButton(coordinator)]
    for command in Command:
        if command == Command.SET_LIMIT:
            continue
        button = CommandButton(coordinator, command)
        if command in DIRECT_COMMANDS:
            controls.append(button)
        elif registry.async_get_entity_id("button", DOMAIN, button.unique_id):
            legacy.append(button)
    async_add_entities(legacy)
    async_add_supported_controls(entry, coordinator, "button", async_add_entities, controls)


class RefreshButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Read vehicle data"
    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, coordinator: OnDemandCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_manual_refresh"

    async def async_press(self) -> None:
        await self.coordinator.async_read_now()


class EVRefreshButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Refresh EV telemetry"
    _attr_icon = "mdi:car-electric"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, coordinator: OnDemandCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_refresh_ev_telemetry"

    async def async_press(self) -> None:
        await self.coordinator.async_refresh_ev_now()


class CommandButton(CoordinatorEntity[OnDemandCoordinator], ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: OnDemandCoordinator, command: Command) -> None:
        super().__init__(coordinator)
        self.command = command
        if coordinator.is_electric is False and command in (Command.START, Command.STOP):
            self._attr_name = "Remote start" if command == Command.START else "Stop remote start"
        else:
            self._attr_name = command.value
        if command in DIRECT_COMMANDS:
            self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_command_{command.name.lower()}"

    @property
    def available(self) -> bool:
        return self.coordinator.command_available(self.command)

    async def async_press(self) -> None:
        await self.coordinator.async_send(self.command)


class StopChargingButton(CommandButton):
    def __init__(self, coordinator: OnDemandCoordinator) -> None:
        super().__init__(coordinator, Command.STOP_CHARGING)
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_stop_charging"
