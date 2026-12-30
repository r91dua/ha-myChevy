"""Readings and support from the latest vehicle snapshot."""

from datetime import UTC, datetime

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import (
    CONF_UNIT_OF_MEASUREMENT,
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfEnergyDistance,
    UnitOfLength,
    UnitOfPressure,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import (
    DOMAIN,
    EV_REFRESH_STATUS,
    MANUAL_REFRESH_STATUS,
    ChevyConfigEntry,
    OnDemandCoordinator,
)
from .ev_metrics import CHARGE_STATES, IGNITION_STATES, PLUG_STATES
from .notification_history import LIMIT
from .telemetry import Scalar, number
from .units import configured_unit

EV_DESCRIPTIONS = (
    SensorEntityDescription(key=EV_REFRESH_STATUS, name="Refresh EV telemetry status",
                            entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(
        key="battery", name="Battery", device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
    ),
    SensorEntityDescription(
        key="range_km", name="Estimated range", device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
    ),
    SensorEntityDescription(
        key="charge_state", name="Charging state", device_class=SensorDeviceClass.ENUM,
        options=sorted(set(CHARGE_STATES.values())),
    ),
    SensorEntityDescription(
        key="plug_status", name="Charge plug", device_class=SensorDeviceClass.ENUM,
        options=sorted(set(PLUG_STATES.values())),
    ),
    SensorEntityDescription(
        key="ignition", name="Ignition", device_class=SensorDeviceClass.ENUM,
        options=list(IGNITION_STATES),
    ),
    SensorEntityDescription(key="charge_limit", name="Charge limit", native_unit_of_measurement=PERCENTAGE),
    SensorEntityDescription(
        key="battery_capacity", name="Reported battery energy", device_class=SensorDeviceClass.ENERGY_STORAGE,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
    SensorEntityDescription(key="charge_mode", name="Charge mode"),
    SensorEntityDescription(key="ev_details", name="EV telemetry details", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(
        key="ev_trip_odometer", name="Distance since last charge", device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
    ),
    SensorEntityDescription(key="trip_efficiency", name="Trip energy consumption", device_class=SensorDeviceClass.ENERGY_DISTANCE,
                            native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM),
    SensorEntityDescription(key="lifetime_efficiency", name="Lifetime energy consumption", device_class=SensorDeviceClass.ENERGY_DISTANCE,
                            native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM),
    SensorEntityDescription(key="charging_meter", name="Lifetime charging meter", native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                            device_class=SensorDeviceClass.ENERGY),
    SensorEntityDescription(key="charge_voltage", name="Charge voltage", native_unit_of_measurement=UnitOfElectricPotential.VOLT,
                            device_class=SensorDeviceClass.VOLTAGE),
    SensorEntityDescription(key="lifetime_energy_used", name="Lifetime energy used", native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                            device_class=SensorDeviceClass.ENERGY),
    SensorEntityDescription(key="discharge_reserve", name="Discharge reserve", native_unit_of_measurement=PERCENTAGE),
)
EV_SENSOR_KEYS = {description.key for description in EV_DESCRIPTIONS}

HEALTH_DESCRIPTIONS = (
    SensorEntityDescription(key=MANUAL_REFRESH_STATUS, name="Read vehicle data status",
                            entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(
        key="odometer", name="Odometer", device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
    ),
    SensorEntityDescription(key="health_trip_odometer", name="Trip A odometer", device_class=SensorDeviceClass.DISTANCE,
                            native_unit_of_measurement=UnitOfLength.KILOMETERS),
    SensorEntityDescription(key="ambient_temperature", name="Ambient temperature", device_class=SensorDeviceClass.TEMPERATURE,
                            native_unit_of_measurement=UnitOfTemperature.CELSIUS),
    *(
        SensorEntityDescription(
            key=f"tire_{position.replace(' ', '_')}", name=f"{position.capitalize()} tire pressure",
            device_class=SensorDeviceClass.PRESSURE, native_unit_of_measurement=UnitOfPressure.KPA,
            suggested_unit_of_measurement=UnitOfPressure.PSI,
        )
        for position in ("left front", "right front", "left rear", "right rear", "front recommended", "rear recommended")
    ),
    SensorEntityDescription(key="diagnostics", name="Vehicle diagnostic groups", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(key="data_status", name="Vehicle data status"),
    SensorEntityDescription(key="control_support", name="Eligible Home Assistant controls", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(key="command_catalog", name="GM command catalog", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(key="command_result", name="Last remote command", entity_category=EntityCategory.DIAGNOSTIC),
)

GAS_DESCRIPTIONS = (
    SensorEntityDescription(key="fuel_level", name="Fuel level", native_unit_of_measurement=PERCENTAGE),
    SensorEntityDescription(key="fuel_range", name="Fuel range", device_class=SensorDeviceClass.DISTANCE,
                            native_unit_of_measurement=UnitOfLength.KILOMETERS),
    SensorEntityDescription(key="oil_life", name="Oil life", native_unit_of_measurement=PERCENTAGE),
)

EV_NUMERIC_SENSORS = {
    "ev_trip_odometer": "tripodo", "trip_efficiency": "tripcons", "lifetime_efficiency": "lifecons",
    "charging_meter": "meterkwh", "discharge_reserve": "disMinSoc",
}


def _preferred_ev_reading(snapshot, key: str) -> float | None:
    """Select the same source for the displayed value and its attributes."""
    if key == "odometer":
        # The HTTP reply can win the race with push and has no event label.
        return snapshot.ev_odometer()
    if not snapshot.ev_source or not snapshot.metrics:
        return None
    if (key in snapshot.polled_health and snapshot.polled_health[key] >= snapshot.fetched_at.get("charging", "")):
        return None
    if snapshot.fetched_at.get("health", "") > snapshot.fetched_at.get("charging", ""):
        return None
    if key == "lifetime_energy_used":
        return number(snapshot.metrics.extra.get("lifekwh"))
    return None

DIAGNOSTIC_GROUP_MARKER = "_diagnostic_group_"
DIAGNOSTIC_GROUP_NAMES = {
    "HIGH_VOLTAGE_BATTERY": "High-voltage battery",
    "LIFETIME_ENERGY_USED": "Lifetime energy used",
    "LV_BATTERY": "12-volt battery",
    "WASHER_FLUID_LOW": "Washer fluid",
    "TIRE_PRESSURE": "Tire pressure",
    "ODOMETER": "Odometer",
    "BRAKE_FLUID_LOW": "Brake fluid",
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ChevyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    for coordinator in entry.runtime_data.garage.values():
        _add_vehicle(hass, entry, coordinator, async_add_entities)


def _add_vehicle(hass, entry, coordinator, async_add_entities):
    async_add_entities([
        NotificationHistorySensor(coordinator), NotificationPreferencesSensor(coordinator),
        VehicleDetailsSensor(coordinator),
    ])
    descriptions = list(HEALTH_DESCRIPTIONS)
    if coordinator.is_electric is not False:
        descriptions.extend(EV_DESCRIPTIONS)
    if coordinator.is_electric is not True:
        descriptions.extend(GAS_DESCRIPTIONS)
    async_add_entities(ChevySensor(coordinator, description) for description in descriptions)

    prefix = f"{coordinator.vin}{DIAGNOSTIC_GROUP_MARKER}"
    registry = er.async_get(hass)
    added_groups = {
        entity.unique_id.removeprefix(prefix)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == SENSOR_DOMAIN and entity.platform == DOMAIN and entity.unique_id.startswith(prefix)
    }
    if added_groups:
        async_add_entities(DiagnosticGroupSensor(coordinator, group) for group in sorted(added_groups))

    def add_diagnostic_groups() -> None:
        if (snapshot := coordinator.data) is None:
            return
        new_groups = {
            name for name, details in snapshot.health.groups.items()
            if details.get("status") is not None and name not in added_groups
        }
        if new_groups:
            added_groups.update(new_groups)
            async_add_entities(DiagnosticGroupSensor(coordinator, group) for group in sorted(new_groups))

    entry.async_on_unload(coordinator.async_add_listener(add_diagnostic_groups))
    add_diagnostic_groups()


class VehicleDetailsSensor(CoordinatorEntity[OnDemandCoordinator], SensorEntity):
    """Show the supported diagnostic count and GM's capability descriptions."""

    _attr_has_entity_name = True
    _attr_name = "Vehicle details"
    _attr_icon = "mdi:car-info"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # The coordinator already persists the latest capability snapshot. Avoid
    # recording large metadata arrays on every refresh.
    _unrecorded_attributes = frozenset({
        "vehicle_commands", "features", "permissions", "supported_diagnostics", "rpo_codes",
    })

    def __init__(self, coordinator: OnDemandCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_vehicle_details"

    @property
    def native_value(self) -> int | None:
        snapshot = self.coordinator.data
        diagnostics = snapshot.capability.details.get("supported_diagnostics") if snapshot else None
        # No list from GM does not mean the vehicle supports zero diagnostics.
        return len(diagnostics) if diagnostics is not None else None

    @property
    def extra_state_attributes(self) -> dict | None:
        snapshot = self.coordinator.data
        if snapshot and snapshot.capability.details:
            return {**snapshot.capability.details, **snapshot.freshness("controls")}
        return None


class NotificationPreferencesSensor(SensorEntity):
    """Last enrollment outcome for this installation, independent of message capture."""

    _attr_has_entity_name = True
    _attr_name = "GM notification preferences"
    _attr_icon = "mdi:bell-check-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, coordinator):
        self.enrollment = coordinator.push.enrollment
        self._attr_unique_id = f"{coordinator.vin}_notification_preferences"
        self._attr_device_info = coordinator.device

    async def async_added_to_hass(self):
        self.enrollment.notify = self.async_write_ha_state

    async def async_will_remove_from_hass(self):
        self.enrollment.notify = None

    @property
    def native_value(self):
        return self.enrollment.status

    @property
    def extra_state_attributes(self):
        return self.enrollment.summary()


class NotificationHistorySensor(SensorEntity):
    """Retain the latest 50 messages even when the listener or telemetry is offline."""

    _attr_has_entity_name = True
    _attr_name = "Notification history"
    _attr_icon = "mdi:bell-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({"notifications"})

    def __init__(self, coordinator):
        self.history = coordinator.push.history
        self._attr_unique_id = f"{coordinator.vin}_notification_history"
        self._attr_device_info = coordinator.device

    async def async_added_to_hass(self):
        self.history.notify = self.async_write_ha_state

    async def async_will_remove_from_hass(self):
        self.history.notify = None

    @property
    def native_value(self):
        return len(self.history.records)

    @property
    def extra_state_attributes(self):
        records = self.history.records
        return {
            "capacity": LIMIT,
            "payload_capture_enabled": self.history.save_payloads,
            "last_received": records[0].received_at if records else None,
            "last_notification": (records[0].alert_type or records[0].kind) if records else None,
            "notifications": [row.public() for row in records],
        }


class DiagnosticGroupSensor(CoordinatorEntity[OnDemandCoordinator], SensorEntity):
    """Show a vehicle-reported diagnostic group status in the Diagnostic panel."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: OnDemandCoordinator, group: str) -> None:
        super().__init__(coordinator)
        self.group = group
        name = DIAGNOSTIC_GROUP_NAMES.get(group, group.replace("_", " ").capitalize())
        self._attr_name = f"{name} status"
        self._attr_unique_id = f"{coordinator.vin}{DIAGNOSTIC_GROUP_MARKER}{group}"
        self._attr_device_info = coordinator.device

    @property
    def available(self) -> bool:
        snapshot = self.coordinator.data
        return super().available and snapshot is not None and (
            "health" not in snapshot.errors or "health" in snapshot.cached_sources
        )

    @property
    def _details(self) -> dict[str, Scalar]:
        snapshot = self.coordinator.data
        return snapshot.health.groups.get(self.group, {}) if snapshot else {}

    @property
    def native_value(self) -> str | None:
        status = self._details.get("status")
        return str(status) if status is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Scalar]:
        snapshot = self.coordinator.data
        if snapshot is None:
            return {}
        details = self._details
        return {
            **snapshot.freshness("health"),
            **{label: details[key] for key, label in (("statusColor", "status_color"), ("cts", "reported_at")) if key in details},
        }


class ChevySensor(CoordinatorEntity[OnDemandCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: OnDemandCoordinator, description: SensorEntityDescription) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_device_info = coordinator.device
        self._attr_unique_id = f"{coordinator.vin}_{description.key}"

    def get_initial_entity_options(self) -> er.EntityOptionsType | None:
        options = super().get_initial_entity_options()
        entry = self.coordinator.config_entry
        if entry is not None and (unit := configured_unit(self.device_class, entry.options)) is not None:
            return {**(options or {}), SENSOR_DOMAIN: {CONF_UNIT_OF_MEASUREMENT: unit}}
        return options

    @property
    def available(self) -> bool:
        key = self.entity_description.key
        if key in (MANUAL_REFRESH_STATUS, EV_REFRESH_STATUS) or super().available:
            return True
        # A failed full read does not invalidate independently dated twin readings.
        if key == "data_status" and self.coordinator.twin.intervals:
            return True
        return self.coordinator.data is not None and key in self.coordinator.data.twin

    @property
    def native_value(self) -> float | str | None:
        snapshot = self.coordinator.data
        key = self.entity_description.key
        if key == "command_result":
            return self.coordinator.command_result
        if key in (MANUAL_REFRESH_STATUS, EV_REFRESH_STATUS):
            result = self.coordinator.refresh_results.get(key)
            return result.status if result is not None else "Not run"
        if snapshot is None:
            return "Unavailable" if key == "data_status" and self.coordinator.twin.intervals else None
        if key == "control_support":
            return self._eligible_count(snapshot.capability.controls)
        if key == "command_catalog":
            return self._eligible_count(snapshot.capability.advertised)
        if key == "diagnostics":
            return len(snapshot.health.groups) if "health" in snapshot.fetched_at else None
        if key == "data_status":
            if snapshot.cached_sources and snapshot.cached_sources == snapshot.fetched_at.keys():
                return "Cached"
            if not snapshot.completed_reads:
                if snapshot.twin:
                    return "Cached" if all(r.cached for r in snapshot.twin.values()) else "Partial"
                return "Unavailable"
            return "Partial" if snapshot.errors or snapshot.cached_sources else "Updated"
        if key == "ev_details":
            return len(snapshot.metrics.extra) if snapshot.metrics else None
        if key == "charge_state" and snapshot.unplug_supersedes_charge():
            return "not_connected"
        if reading := snapshot.twin.get(key):
            return reading.value
        if (ev_value := _preferred_ev_reading(snapshot, key)) is not None:
            return ev_value
        if key in snapshot.health.readings:
            return snapshot.health.readings[key]
        if snapshot.metrics and key in EV_NUMERIC_SENSORS:
            value = number(snapshot.metrics.extra.get(EV_NUMERIC_SENSORS[key]))
            if value == 0 and self.unit_of_measurement in (
                UnitOfEnergyDistance.MILES_PER_KILO_WATT_HOUR, UnitOfEnergyDistance.KM_PER_KILO_WATT_HOUR,
            ):
                return None
            return value if value is not None and value >= 0 else None
        return getattr(snapshot.metrics, key, None)

    @staticmethod
    def _eligible_count(statuses: dict) -> int | None:
        return sum(status == "eligible" for status in statuses.values()) if statuses else None

    @property
    def extra_state_attributes(self) -> dict | None:
        key = self.entity_description.key
        if result := self.coordinator.refresh_results.get(key):
            return {name: value for name, value in (
                ("started_at", result.started_at), ("finished_at", result.finished_at), ("detail", result.detail),
            ) if value is not None}
        snapshot = self.coordinator.data
        if snapshot is None:
            if key == "data_status":
                return {**self.coordinator.full.diagnostics(), **self.coordinator.twin.diagnostics()}
            return None
        if key == "command_result" and (check := self.coordinator.commands.charge_check):
            return check.attributes()
        if key == "control_support":
            return {
                **{command.value: status for command, status in snapshot.capability.controls.items()},
                **snapshot.freshness("controls"),
            }
        if key == "command_catalog":
            return {
                **snapshot.capability.advertised,
                "available_commands": snapshot.capability.available_commands(),
                "unsupported_routes": list(snapshot.capability.unsupported_routes),
                "missing_routes": list(snapshot.capability.missing_routes),
                "charge_limit_route": snapshot.capability.charge_limit_route,
                "ev_default_chrg": snapshot.capability.ev_default_chrg,
                "gm_priv_scope": self.coordinator.client.auth.gm_priv_scope,
                "gm_priv_request": self.coordinator.client.auth.priv_request,
                "charge_limit_priv": self.coordinator.client.auth.charge_limit_priv,
                "gm_scope_diagnostics": self.coordinator.client.auth.scope_diagnostics,
                **self.coordinator.client.ev_diagnostics(self.coordinator.vin),
                "legacy_actions": [command.value for command in snapshot.capability.legacy_actions],
                **snapshot.freshness("controls"),
            }
        if key == "diagnostics":
            return {"groups": snapshot.health.groups, "readings": snapshot.health.fields, **snapshot.freshness("health")}
        if key == "ev_details" and snapshot.metrics:
            return {**snapshot.metrics.extra, **snapshot.freshness("charging")}
        if key == "data_status":
            return {
                **snapshot.errors,
                **self.coordinator.full.diagnostics(),
                **self.coordinator.twin.diagnostics(),
                "last_trip_end": snapshot.last_trip.attributes()["reported_at"] if snapshot.last_trip else None,
                "fetched_at": snapshot.fetched_at,
                "cached_sources": sorted(snapshot.cached_sources),
            }
        if key == "charge_state" and snapshot.unplug_supersedes_charge():
            plug = snapshot.twin.get("plug_status")
            _, stamp = snapshot.ev_sample("plug_status")
            return {
                **(plug.attributes() if plug else snapshot.freshness("charging")),
                "reported_at": datetime.fromtimestamp(stamp, UTC).isoformat(),
                "inferred_from": "plug_status",
                "raw_charge_state": snapshot.ev_sample(key)[0],
            }
        if reading := snapshot.twin.get(key):
            return reading.attributes()
        if _preferred_ev_reading(snapshot, key) is not None:
            return snapshot.freshness("charging")
        if key in snapshot.polled_health:
            return {"source": "status_poll", "fetched_at": snapshot.polled_health[key],
                    "cached": "health" in snapshot.cached_sources}
        if key in snapshot.health.readings:
            return snapshot.freshness("health")
        if snapshot.metrics and (key in EV_SENSOR_KEYS or key == "odometer"):
            attributes = snapshot.freshness("charging")
            if key == "ignition" and (reported_at := snapshot.metrics.extra.get("ts")) is not None:
                attributes["reported_at"] = reported_at
            return attributes
        return None
