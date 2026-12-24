"""Group related vehicle actions without asserting physical state."""

from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.dt import utcnow
from homeassistant.util.unit_conversion import TemperatureConverter

from . import ChevyConfigEntry, OnDemandCoordinator
from .controls import async_add_supported_controls
from .garage import LOCAL_KEYS, local_options, with_local_options
from .units import configured_unit
from .vehicle import CABIN_TEMPERATURE_C, CABIN_TEMPERATURES_C, Command

CHOOSE_ACTION = "Choose action"
VEHICLE_DEFAULT = "Vehicle default"
CABIN_CELSIUS = {f"{temp} °C": temp for temp in CABIN_TEMPERATURES_C}
CABIN_FAHRENHEIT = {
    f"{round(TemperatureConverter.convert(temp, UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT))} °F": temp
    for temp in CABIN_TEMPERATURES_C
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ChevyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    for coordinator in entry.runtime_data.garage.values():
        _add_vehicle(hass, entry, coordinator, async_add_entities)


def _add_vehicle(hass, entry, coordinator, async_add_entities):
    controls: list[SelectEntity] = [
        VehicleActions(coordinator, "liftgate", "Liftgate", {"Lock": Command.LOCK_TRUNK, "Unlock": Command.UNLOCK_TRUNK}),
        VehicleActions(coordinator, "horn_and_lights", "Horn and lights", {
            "Sound horn": Command.HONK, "Flash lights": Command.FLASH, "Stop": Command.STOP_ALERT,
        }),
    ]
    if coordinator.is_electric is not False:
        controls.append(CabinTemperatureSetting(coordinator, entry))

        async def update_temperature_display(hass: HomeAssistant, entry: ChevyConfigEntry) -> None:
            coordinator.async_update_listeners()

        entry.async_on_unload(entry.add_update_listener(update_temperature_display))
    async_add_supported_controls(entry, coordinator, "select", async_add_entities, controls)


class CabinTemperatureSetting(CoordinatorEntity[OnDemandCoordinator], SelectEntity):
    """A locally saved target used by an explicit Start climate request."""

    _attr_has_entity_name = True
    _attr_name = "Start climate temperature"

    def __init__(self, coordinator: OnDemandCoordinator, entry: ChevyConfigEntry) -> None:
        super().__init__(coordinator)
        self.entry = entry
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_start_climate_temperature"

    @property
    def _temperature_choices(self) -> dict[str, int]:
        unit = configured_unit(SensorDeviceClass.TEMPERATURE, self.entry.options) or self.hass.config.units.temperature_unit
        return CABIN_FAHRENHEIT if unit == UnitOfTemperature.FAHRENHEIT else CABIN_CELSIUS

    @property
    def available(self) -> bool:
        return self.coordinator.cabin_temperature_available

    @property
    def options(self) -> list[str]:
        return [VEHICLE_DEFAULT, *self._temperature_choices]

    @property
    def current_option(self) -> str:
        current = self.coordinator.cabin_temperature_c
        return next((label for label, temp in self._temperature_choices.items() if temp == current), VEHICLE_DEFAULT)

    async def async_select_option(self, option: str) -> None:
        vin = self.coordinator.vin
        options = {k: v for k, v in local_options(self.entry, vin).items() if k in LOCAL_KEYS}
        if option == VEHICLE_DEFAULT:
            options.pop(CABIN_TEMPERATURE_C, None)
        else:
            temperature = self._temperature_choices.get(option)
            if temperature is None:
                raise HomeAssistantError("Choose a cabin temperature from the menu.")
            options[CABIN_TEMPERATURE_C] = temperature
        self.hass.config_entries.async_update_entry(
            self.entry, options=with_local_options(self.entry, vin, self.entry.options, options)
        )
        self.async_write_ha_state()


class VehicleActions(CoordinatorEntity[OnDemandCoordinator], SelectEntity):
    _attr_has_entity_name = True
    _attr_current_option = CHOOSE_ACTION

    def __init__(self, coordinator: OnDemandCoordinator, key: str, name: str, commands: dict[str, Command]) -> None:
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_actions_{key}"
        self._attr_name = name
        self.commands = commands
        self._last_action: dict[str, str] | None = None

    @property
    def options(self) -> list[str]:
        return [CHOOSE_ACTION, *(label for label, command in self.commands.items() if self.coordinator.command_available(command))]

    @property
    def available(self) -> bool:
        return any(self.coordinator.command_available(command) for command in self.commands.values())

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        return self._last_action

    async def async_select_option(self, option: str) -> None:
        if option == CHOOSE_ACTION:
            return
        if (command := self.commands.get(option)) is None:
            raise HomeAssistantError("Choose a vehicle action from the menu.")
        await self.coordinator.async_send(command)
        self._last_action = {"last_submitted_action": option, "submitted_at": utcnow().isoformat()}
        self.async_write_ha_state()
