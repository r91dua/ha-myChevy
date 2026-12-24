"""Synthetic Digital Twin responses and timer tests. No GM account required."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.chevy_on_demand import CONFIG_ENTRY_MINOR_VERSION, DOMAIN, Snapshot
from custom_components.chevy_on_demand.digital_twin import parse_response
from custom_components.chevy_on_demand.ev_metrics import Metrics
from custom_components.chevy_on_demand.http import GM_HOST, CloudError
from custom_components.chevy_on_demand.status_poll import merge_status
from custom_components.chevy_on_demand.storage import account_key
from custom_components.chevy_on_demand.twin_poll import CONF_TWIN, INTERVALS
from custom_components.chevy_on_demand.vehicle import VehicleClient

VIN = "1GC00000000001234"
pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """The test config has no Bluetooth devices."""


def response(when, ignition="OFF", state="UNCONNECTED"):
    stamp = when.isoformat()
    ev = {
        key: {"value": value, "cts": stamp, "uom": unit}
        for key, value, unit in (
            ("CHARGE_STATE", "68.5", "%"), ("EV_RANGE", "245", "KM"),
            ("EV_CHARGE_STATE", state, None), ("EV_PLUG_STATE", "Disconnect", None),
            ("CHARGE_VOLTAGE", "Unavailable", "N/A"),
        )
    }
    return {"data": {"vehicle": {
        "vehicleStatus": {
            "commonElements": {"IGN_CYL": {"value": ignition, "cts": stamp}},
            "ev": ev,
            "location": {"telemetry": {
                "occurredTs": stamp, "data": {"position": {"lat": 1, "lng": 2}},
            }},
        },
        "driveSessions": {"driveSessionHistory": {"reports": [{"data": {
            "sessionEndTs": {"value": stamp}, "driveEndOdometer": {"value": 123, "uom": "km"},
        }}]}},
    }}}


async def test_one_authorized_cached_query():
    auth = SimpleNamespace(session=object(), authorized_vins=[VIN], access_token=AsyncMock(return_value="fixture"))
    client = VehicleClient(auth)
    with patch("custom_components.chevy_on_demand.vehicle.request_json", new_callable=AsyncMock) as request:
        await client.digital_twin(VIN)
        with pytest.raises(CloudError):
            await client.digital_twin("1GC00000000005678")
        request.assert_awaited_once()
        args, kwargs = request.await_args
        assert args[1:] == ("POST", f"https://{GM_HOST}/veh/datadelivery/digitaltwin/gql/v1/graphql", GM_HOST)
        assert kwargs["json"]["variables"] == {"vin": VIN, "region": "NA"}
        query = kwargs["json"]["query"]
        assert query.count("query ") == 1 and "lastNvals: 1" in query
        assert all(key not in query for key in ("mutation", "initiateDataUpdate", "liveProbe", VIN))


def test_clocks_units_validation_and_cache():
    now = dt_util.utcnow()
    instant = now.timestamp()
    body = response(now)
    status = body["data"]["vehicle"]["vehicleStatus"]
    status["ev"]["EV_RANGE"]["uom"] = "miles"
    status["ev"]["CHARGE_VOLTAGE"].update(value="240", uom="V")
    status["ev"]["EV_CHARGE_STATE"]["value"] = "unrecognized"
    body["errors"] = [{"message": "private fixture", "path": ["vehicle", "vehicleStatus", "ev", "EV_RANGE"]}]
    readings, partial = parse_response(body, VIN, instant)
    assert partial and set(readings) == {"battery", "ignition", "charge_voltage", "plug_status", "odometer", "location"}
    snap = Snapshot(metrics=Metrics.from_record({
        "soc": 51, "utc": instant - 60, "odo": 125, "gpsutc": instant + 10, "lat": 3, "lng": 4,
    }), fetched_at={"charging": now.isoformat()})
    assert snap.merge_twin(readings) == ["battery", "charge_voltage", "ignition", "plug_status"]
    assert not snap.merge_twin(readings)
    assert snap.metrics.battery == 51
    cache = snap.as_cache()
    assert "private fixture" not in str(cache)
    cache["digital_twin"]["unknown"] = cache["digital_twin"]["battery"]
    cache["digital_twin"]["ignition"]["value"] = "private fixture"
    restored = Snapshot.from_cache(cache, include_ev=True)
    assert set(restored.twin) == {"battery", "charge_voltage", "plug_status"}
    assert restored.twin["battery"].cached
    assert "private fixture" not in str(restored.as_cache())
    assert merge_status(restored, [{"soc": 52, "utc": instant + 1}], now, electric=True) == "applied"
    assert restored.metrics.battery == 52 and "battery" not in restored.twin
    assert restored.twin["plug_status"].value == "disconnected"


def test_bad_response_rejected():
    now = dt_util.utcnow()
    foreign = response(now)
    foreign["data"]["vehicle"]["vin"] = "other"
    for body in (foreign, {}, response(now + timedelta(hours=1)), {"data": {"vehicle": {"vehicleStatus": []}}}):
        with pytest.raises(CloudError):
            parse_response(body, VIN, now.timestamp())


@pytest.fixture
async def vehicle(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title="Fixture", minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": VIN, "make": "Chevrolet", "model": "EV", "device_id": "fixture", "is_electric": True},
        options={"push_enabled": False, "poll_interval_minutes": 1440},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))
    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch.object(VehicleClient, "digital_twin", new_callable=AsyncMock) as read,
        patch.object(VehicleClient, "metrics", new_callable=AsyncMock) as full,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry, read, full
        if entry.state.value == "loaded":
            await hass.config_entries.async_unload(entry.entry_id)


async def configure(hass, entry, enabled=True, **options):
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_TWIN: enabled, **options})
    await hass.async_block_till_done()


async def tick(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("capture", [False, True])
async def test_timer_entities_push_and_restart(hass, vehicle, capture):
    entry, read, full = vehicle
    coordinator = entry.runtime_data
    twin = coordinator.twin
    assert twin.status == "disabled" and not twin.next_poll
    await tick(hass, 1800)
    read.assert_not_awaited()
    await configure(hass, entry, save_notification_payloads=capture)
    assert twin.intervals == {"parked": 15, "charging": 5, "driving": 2}
    initial_timer = coordinator._unsub_refresh
    now = dt_util.utcnow()
    read.return_value = response(now - timedelta(seconds=20))
    await tick(hass, 3)
    read.assert_awaited_once_with(VIN)
    assert twin.mode == "parked" and twin.status == "checked"
    assert coordinator._unsub_refresh is initial_timer
    full.assert_not_awaited()

    def entity(key, domain="sensor"):
        return hass.states.get(er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{VIN}_{key}"))

    assert entity("battery").state == "68.5"
    assert entity("battery").attributes["source"] == "digital_twin"
    assert entity("ignition").state == "off"
    assert entity("charge_state").state == "not_connected"
    assert entity("plug_status").state == "disconnected"
    assert entity("last_reported_location", "device_tracker").attributes["latitude"] == 1
    assert entity("data_status").attributes["digital_twin_interval_minutes"] == 15
    await tick(hass, 890)
    assert read.await_count == 1
    read.return_value = response(now - timedelta(seconds=15), ignition="ON")
    await tick(hass, 901)
    assert read.await_count == 2 and twin.mode == "driving"
    assert entity("ignition").state == "on"
    await coordinator.async_apply_ev_push(
        {"soc": 71, "utc": now.timestamp() - 10, "cstate": "active", "ign": "off"}, now.isoformat(),
    )
    assert twin.mode == "charging" and entity("battery").state == "71.0"
    assert entity("range_km").attributes["source"] == "digital_twin"
    assert coordinator._unsub_refresh is initial_timer
    await tick(hass, 301)
    assert read.await_count == 3 and entity("battery").state == "71.0"
    await configure(hass, entry, False)
    await tick(hass, 1200)
    assert read.await_count == 3 and not twin.next_poll
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entity("range_km").attributes["cached"] is True
    assert entity("battery").state == "71.0"
    full.assert_not_awaited()


async def test_options_defaults_and_limits(hass, vehicle):
    entry, read, _ = vehicle
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    values = flow["data_schema"]({})
    assert values[CONF_TWIN] is False
    assert all(values[key] == default for key, default in INTERVALS.values())
    key = INTERVALS["parked"][0]
    invalid = await hass.config_entries.options.async_configure(flow["flow_id"], {key: 3.5})
    assert invalid["errors"][key] == "invalid_poll_interval"
    await hass.config_entries.options.async_configure(flow["flow_id"], {CONF_TWIN: True, key: 30})
    await hass.async_block_till_done()
    assert entry.runtime_data.twin.intervals["parked"] == 30
    assert entry.runtime_data.update_interval == timedelta(days=1)
    read.assert_not_awaited()


@pytest.mark.parametrize("graphql", [False, True])
async def test_rate_limit_and_forbidden(hass, vehicle, graphql):
    entry, read, full = vehicle
    twin = entry.runtime_data.twin
    await configure(hass, entry)
    if graphql:
        read.return_value = {"errors": [{"extensions": {"code": "FORBIDDEN"}}]}
    else:
        read.side_effect = CloudError(403)
    await tick(hass, 3)
    assert twin.status == "suspended" and twin.next_poll is None
    await tick(hass, 3600)
    assert read.await_count == 1
    await configure(hass, entry, False)
    await configure(hass, entry)
    read.side_effect = CloudError(429, retry_after=1800)
    await tick(hass, 3)
    assert entry.runtime_data.in_cooldown
    assert twin.status == "rate_limited" and twin.next_poll > dt_util.utcnow() + timedelta(minutes=29)
    await tick(hass, 1200)
    assert read.await_count == 2
    full.assert_not_awaited()


async def test_busy_and_unload_during_request(hass, vehicle):
    entry, read, _ = vehicle
    owner = entry.runtime_data
    await configure(hass, entry)
    async with owner.request_lock:
        await tick(hass, 3)
        read.assert_not_awaited()
    started = asyncio.Event()

    async def wait(vin):
        started.set()
        await asyncio.Event().wait()

    read.side_effect = wait
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await asyncio.wait_for(started.wait(), timeout=2)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not owner.request_lock.locked() and owner.twin.next_poll is None


async def test_push_during_twin_and_fresh_push_deferral(hass, vehicle):
    entry, read, full = vehicle
    owner = entry.runtime_data
    await configure(hass, entry)
    now = dt_util.utcnow()

    async def delayed(vin):
        await owner.async_apply_ev_push({"soc": 73, "utc": now.timestamp() - 5}, now.isoformat())
        return response(now - timedelta(seconds=10), ignition="ON")

    read.side_effect = delayed
    await tick(hass, 3)
    assert "battery" not in owner.data.twin
    assert owner.data.metrics.battery == 73 and owner.data.twin["ignition"].value == "on"
    assert owner.twin.mode == "driving"
    original_due = owner.twin.next_poll
    await owner.async_apply_ev_push({
        "soc": 74, "ravg": 220, "ign": "on", "cstate": "UNCONNECTED", "cplug": "Disconnect",
        "utc": now.timestamp(),
    }, now.isoformat())
    assert owner.twin.next_poll > original_due
    assert "ignition" not in owner.data.twin
    full.assert_not_awaited()


async def test_failed_query_keeps_last_snapshot_and_backs_off(hass, vehicle):
    entry, read, full = vehicle
    await configure(hass, entry)
    now = dt_util.utcnow()
    read.side_effect = [response(now, ignition="ON"), CloudError(503)]
    await tick(hass, 3)
    await tick(hass, 125)
    owner = entry.runtime_data
    assert owner.twin.status == "failed"
    assert owner.twin.next_poll >= now + timedelta(minutes=5)
    assert owner.data.twin["ignition"].value == "on"
    assert read.await_count == 2
    full.assert_not_awaited()


async def test_independent_full_refresh_and_unchanged_query(hass, vehicle):
    entry, read, full = vehicle
    owner = entry.runtime_data
    await configure(hass, entry)
    now = dt_util.utcnow()
    read.return_value = response(now)
    await tick(hass, 3)
    assert len(owner.twin.received) == 7
    await tick(hass, 910)
    assert owner.twin.received and not owner.twin.updated
    full.return_value = Metrics.from_record({"soc": 40, "utc": now.timestamp() - 120, "tcl": 85})
    with (
        patch.object(owner.client.auth, "access_token", new_callable=AsyncMock),
        patch.object(owner.client, "health", AsyncMock(return_value=owner.data.health)),
        patch.object(owner.client, "capabilities", AsyncMock(return_value=owner.data.capability)),
    ):
        await owner.async_refresh()
        assert owner.data.metrics.charge_limit == 85
        assert owner.data.twin["battery"].value == 68.5
        full.return_value = Metrics.from_record({"soc": 70, "utc": now.timestamp() + 1})
        await owner.async_refresh()
        assert "battery" not in owner.data.twin and owner.data.metrics.battery == 70
        assert owner.data.twin["ignition"].value == "off"
        assert read.await_count == 2
