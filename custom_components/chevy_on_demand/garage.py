"""Account membership and per-vehicle settings, independent of live sessions."""

from dataclasses import asdict

from .storage import DOMAIN, account_key
from .twin_poll import CONF_TWIN, INTERVALS
from .vehicle import CABIN_TEMPERATURE_C, Vehicle

CONF_POLL_INTERVAL = "poll_interval_minutes"
POLL_KEYS = (CONF_POLL_INTERVAL, CONF_TWIN, *(key for key, _ in INTERVALS.values()))
LOCAL_KEYS = (*POLL_KEYS, CABIN_TEMPERATURE_C)
EXTRAS = "additional_vehicles"
SETTINGS = "vehicle_settings"
ADDED = "pending_additions"
REMOVED = "pending_removals"


def vehicles(entry) -> dict[str, Vehicle]:
    """A 0.5.x entry is already a valid one-car garage."""
    data = entry.data
    first = Vehicle(data["vin"], entry.title, data["make"], data["model"], data.get("is_electric"))
    return {first.vin: first, **{row["vin"]: Vehicle(**row) for row in data.get(EXTRAS, [])}}


def registered_device(devices, entry, vin):
    """Prefer the entry-scoped lookup where HA supports it."""
    if hasattr(devices, "async_get_device_by_identifier"):
        return devices.async_get_device_by_identifier((DOMAIN, vin), entry.entry_id)
    device = devices.async_get_device(identifiers={(DOMAIN, vin)})
    return device if device and entry.entry_id in device.config_entries else None


def used_elsewhere(hass, current=None) -> set[str]:
    """Device and entity identifiers are VIN-based across all GM accounts."""
    return {
        vin for entry in hass.config_entries.async_entries(DOMAIN)
        if entry is not current for vin in vehicles(entry)
    }


def garage_data(selected: list[Vehicle]) -> dict:
    data = asdict(selected[0])
    del data["name"]
    if len(selected) > 1:
        # Distinguish cars with identical year, make and model in HA.
        data[EXTRAS] = []
        for car in selected[1:]:
            row = asdict(car)
            if any(other.name == car.name and other.vin != car.vin for other in selected):
                row["name"] = f"{car.name} · {car.vin[-6:]}"
            data[EXTRAS].append(row)
    return data


def local_options(entry, vin, options=None):
    """The first car retains the historic flat options, including cabin target."""
    source = entry.options if options is None else options
    return source if vin == entry.data["vin"] else source.get(SETTINGS, {}).get(vin, {})


def with_local_options(entry, vin, options, values):
    if vin == entry.data["vin"]:
        return {**{k: v for k, v in options.items() if k not in LOCAL_KEYS}, **values}
    return {**options, SETTINGS: {**options.get(SETTINGS, {}), vin: values}}


def change_selection(entry, selected: list[Vehicle], options):
    """Keep settings by VIN, including when a different car becomes first."""
    old = vehicles(entry)
    kept = [car.vin for car in selected]
    data = dict(entry.data)
    data.pop(EXTRAS, None)
    data.setdefault("storage_anchor", account_key(entry.data["vin"]))
    data.update(garage_data(selected))
    data[ADDED] = [vin for vin in kept if vin not in old]
    data[REMOVED] = [vin for vin in old if vin not in kept]
    per_car = {
        vin: {k: v for k, v in local_options(entry, vin, options).items() if k in LOCAL_KEYS}
        for vin in kept
    }
    updated = {k: v for k, v in options.items() if k not in LOCAL_KEYS and k != SETTINGS}
    updated.update(per_car.pop(kept[0]))
    if per_car:
        updated[SETTINGS] = per_car
    return data, updated
