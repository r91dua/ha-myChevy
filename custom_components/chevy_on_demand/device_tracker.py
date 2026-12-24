"""Last vehicle position from a stored GM snapshot."""

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import ChevyConfigEntry, OnDemandCoordinator
from .telemetry import Scalar


async def async_setup_entry(
    hass: HomeAssistant, entry: ChevyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    for coordinator in entry.runtime_data.garage.values():
        if coordinator.is_electric is not False:
            async_add_entities([VehicleTracker(coordinator)])


class VehicleTracker(CoordinatorEntity[OnDemandCoordinator], TrackerEntity):
    _attr_name = "Last reported location"
    _attr_has_entity_name = True
    _attr_source_type = SourceType.GPS

    def __init__(self, coordinator: OnDemandCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.vin}_last_reported_location"
        self._attr_device_info = coordinator.device

    @property
    def available(self) -> bool:
        snapshot = self.coordinator.data
        return super().available or (snapshot is not None and "location" in snapshot.twin)

    @property
    def _coordinates(self) -> tuple[float, float] | None:
        snapshot = self.coordinator.data
        if snapshot and (reading := snapshot.twin.get("location")):
            return reading.value
        return snapshot.metrics.location if snapshot and snapshot.metrics else None

    @property
    def latitude(self) -> float | None:
        location = self._coordinates
        return location[0] if location else None

    @property
    def longitude(self) -> float | None:
        location = self._coordinates
        return location[1] if location else None

    @property
    def extra_state_attributes(self) -> dict[str, Scalar] | None:
        snapshot = self.coordinator.data
        if snapshot and (reading := snapshot.twin.get("location")):
            return reading.attributes()
        return snapshot.freshness("charging") if snapshot and snapshot.metrics else None
