"""Per-vehicle display units applied with Home Assistant's sensor converters."""

from collections.abc import Mapping
from typing import Any

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN, SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_UNIT_OF_MEASUREMENT, UnitOfEnergyDistance, UnitOfLength, UnitOfPressure, UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

AUTOMATIC = "automatic"
UNIT_PREFERENCES = {
    SensorDeviceClass.DISTANCE: ("distance_unit", (
        (UnitOfLength.MILES, "Miles (mi)"),
        (UnitOfLength.KILOMETERS, "Kilometers (km)"),
    )),
    SensorDeviceClass.PRESSURE: ("pressure_unit", (
        (UnitOfPressure.PSI, "Pounds per square inch (psi)"),
        (UnitOfPressure.KPA, "Kilopascals (kPa)"),
    )),
    SensorDeviceClass.TEMPERATURE: ("temperature_unit", (
        (UnitOfTemperature.FAHRENHEIT, "Fahrenheit (°F)"),
        (UnitOfTemperature.CELSIUS, "Celsius (°C)"),
    )),
    SensorDeviceClass.ENERGY_DISTANCE: ("efficiency_unit", (
        (UnitOfEnergyDistance.MILES_PER_KILO_WATT_HOUR, "Miles per kilowatt-hour (mi/kWh)"),
        (UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM, "Kilowatt-hours per 100 km (kWh/100km)"),
        (UnitOfEnergyDistance.WATT_HOUR_PER_KM, "Watt-hours per kilometer (Wh/km)"),
    )),
}


def configured_unit(device_class: str | None, options: Mapping[str, Any]) -> str | None:
    """Return the selected unit, or let Home Assistant choose automatically."""
    preference = UNIT_PREFERENCES.get(device_class)
    if preference is None:
        return None
    key, units = preference
    selected = options.get(key)
    return selected if any(selected == unit for unit, _ in units) else None


@callback
def async_apply_unit_options(hass: HomeAssistant, entry: ConfigEntry, options: Mapping[str, Any]) -> None:
    """Update registered sensors in place, including disabled entities."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain != SENSOR_DOMAIN:
            continue
        unit = configured_unit(entity.original_device_class, options)
        previous_unit = configured_unit(entity.original_device_class, entry.options)
        if unit == previous_unit:
            continue

        sensor_options = dict(entity.options.get(SENSOR_DOMAIN, {}))
        if unit is not None:
            sensor_options[CONF_UNIT_OF_MEASUREMENT] = unit
        elif sensor_options.get(CONF_UNIT_OF_MEASUREMENT) == previous_unit:
            sensor_options.pop(CONF_UNIT_OF_MEASUREMENT, None)
        registry.async_update_entity_options(entity.entity_id, SENSOR_DOMAIN, sensor_options or None)
