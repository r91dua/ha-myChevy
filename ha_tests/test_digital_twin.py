"""Synthetic Digital Twin responses and timer tests. No GM account required."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events, async_fire_time_changed

from custom_components.chevy_on_demand import CONFIG_ENTRY_MINOR_VERSION, DOMAIN, Snapshot
from custom_components.chevy_on_demand.digital_twin import parse_response
from custom_components.chevy_on_demand.ev_metrics import Metrics
from custom_components.chevy_on_demand.http import GM_HOST, CloudError
from custom_components.chevy_on_demand.status_poll import merge_status
from custom_components.chevy_on_demand.storage import account_key, schedule_store, vehicle_key
from custom_components.chevy_on_demand.telemetry import VehicleHealth
from custom_components.chevy_on_demand.twin_poll import CONF_TWIN, INTERVALS
from custom_components.chevy_on_demand.vehicle import ControlSupport, VehicleClient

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
    store = SimpleNamespace(
        async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}),
        async_remove=AsyncMock(),
    )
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


@pytest.mark.parametrize("capture", [False, True])
async def test_http_refresh_then_duplicate_push_preserves_odometer(hass, vehicle, capture):
    """A successful HTTP refresh may arrive before the matching Firebase delivery."""
    entry, read, refresh = vehicle
    await configure(hass, entry, save_notification_payloads=capture)
    coordinator = entry.runtime_data
    now = dt_util.utcnow()
    morning = (now - timedelta(hours=4)).isoformat()
    snapshot = Snapshot(fetched_at={"health": morning})
    snapshot.health.readings["odometer"] = 110
    coordinator.async_set_updated_data(snapshot)
    read.return_value = response(now - timedelta(minutes=30))
    await tick(hass, 3)

    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_odometer")
    before = hass.states.get(entity_id)
    assert before.attributes["source"] == "digital_twin"
    record = {"utc": now.timestamp(), "odo": 123, "soc": 55}
    refresh.return_value = Metrics.from_record(record)
    await coordinator.async_refresh_ev_now()
    after = hass.states.get(entity_id)
    assert after.state == before.state
    assert after.attributes["fetched_at"] == coordinator.data.fetched_at["charging"]
    assert not after.attributes["cached"]
    assert await coordinator.async_apply_ev_push(record, now.isoformat()) == "duplicate"
    assert hass.states.get(entity_id).state == before.state
    refresh.assert_awaited_once()
    read.assert_awaited_once()

    await hass.config_entries.async_reload(entry.entry_id)
    restored = hass.states.get(entity_id)
    assert restored.state == before.state
    assert restored.attributes["fetched_at"] == after.attributes["fetched_at"]
    assert restored.attributes["cached"]


def test_higher_trip_odometer_survives_stale_direct_data_and_restart():
    now = dt_util.utcnow()
    earlier = now - timedelta(hours=1)
    readings, _ = parse_response(response(earlier), VIN, now.timestamp())
    snap = Snapshot()
    snap.merge_twin(readings)
    snap.metrics = Metrics.from_record({"odo": 120, "utc": now.timestamp()})
    snap.health.readings["odometer"] = 121
    snap.fetched_at.update(charging=now.isoformat(), health=now.isoformat())
    snap.merge_twin({})
    assert snap.twin["odometer"].value == 123
    restored = Snapshot.from_cache(snap.as_cache(), include_ev=True)
    assert restored.twin["odometer"].value == 123
    assert restored.twin["odometer"].cached
    lower_trip = response(now)
    trip = lower_trip["data"]["vehicle"]["driveSessions"]["driveSessionHistory"]["reports"][0]["data"]
    trip["driveEndOdometer"]["value"] = 122
    newer, _ = parse_response(lower_trip, VIN, now.timestamp())
    assert "odometer" not in restored.merge_twin(newer)
    assert restored.twin["odometer"].value == 123
    restored.health.readings["odometer"] = 124
    restored.merge_twin({})
    assert "odometer" not in restored.twin
    assert restored.ev_odometer() is None


def test_odometer_ties_use_field_clocks_and_preserve_zero():
    now = dt_util.utcnow()
    old = now - timedelta(hours=1)
    snap = Snapshot(metrics=Metrics.from_record({"odo": 0, "utc": old.timestamp()}))
    assert snap.ev_odometer() == 0
    snap.health.readings["odometer"] = 0
    snap.polled_health["odometer"] = now.isoformat()
    assert snap.ev_odometer() is None
    snap.health.fields["ODOMETER/ODO_READ"] = {"cts": (old - timedelta(minutes=1)).isoformat()}
    assert snap.ev_odometer() == 0
    snap.ev_times["odometer"] = (old - timedelta(minutes=2)).timestamp()
    assert snap.ev_odometer() is None
    snap.health.readings["odometer"] = 1
    snap.metrics = Metrics.from_record({"odo": 0, "utc": now.timestamp()})
    snap.ev_times.clear()
    assert snap.ev_odometer() is None


async def test_odometer_health_ahead_of_push_and_status_poll(hass, vehicle):
    entry, _, _ = vehicle
    coordinator = entry.runtime_data
    now = dt_util.utcnow()
    snapshot = Snapshot(fetched_at={"health": now.isoformat()})
    snapshot.health.readings["odometer"] = 250
    snapshot.polled_health["odometer"] = now.isoformat()
    coordinator.async_set_updated_data(snapshot)
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_odometer")
    initial = hass.states.get(entity_id)
    assert initial.attributes["source"] == "status_poll"

    later = now + timedelta(seconds=1)
    record = {"odo": 249, "utc": later.timestamp(), "soc": 45}
    assert await coordinator.async_apply_ev_push(record, later.isoformat()) == "applied"
    current = hass.states.get(entity_id)
    assert current.state == initial.state
    assert current.attributes["source"] == "status_poll"
    assert current.attributes["fetched_at"] == initial.attributes["fetched_at"]


def sensor(hass, key):
    return hass.states.get(er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_{key}"))


@pytest.mark.parametrize("capture", [False, True])
async def test_completed_trip_without_ignition_or_push(hass, vehicle, capture):
    entry, read, full = vehicle
    events = async_capture_events(hass, "chevy_trip_completed")
    await configure(hass, entry, save_notification_payloads=capture)
    now = dt_util.utcnow()

    async def end(seconds, distance):
        body = response(now + timedelta(seconds=seconds))
        trip = body["data"]["vehicle"]["driveSessions"]["driveSessionHistory"]["reports"][0]["data"]
        trip["driveEndOdometer"]["value"] = distance
        read.return_value = body
        await tick(hass, 901)

    await end(-120, 123)
    assert not events
    # A more recent direct odometer must not hide a completed drive.
    await entry.runtime_data.async_apply_ev_push({"soc": 65, "odo": 130, "utc": now.timestamp()}, now.isoformat())
    await end(-60, 129.5)
    assert [event.data for event in events] == [{
        "entity_id": sensor(hass, "data_status").entity_id,
        "config_entry_id": entry.entry_id,
        "ended_at": (now - timedelta(seconds=60)).isoformat(),
        "odometer_delta_km": 6.5,
    }]
    assert sensor(hass, "ignition").state == "off"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await end(-60, 129.5)
    await end(-70, 140)
    await end(-50, 128)
    await end(120, 145)
    await end(-40, 129.5)
    assert len(events) == 1
    await end(-30, 131)
    assert len(events) == 2 and events[-1].data["odometer_delta_km"] == 1.5
    assert sensor(hass, "data_status").attributes["last_trip_end"] == events[-1].data["ended_at"]
    full.assert_not_awaited()


@pytest.mark.parametrize("state", ["complete", "charging"])
async def test_newer_unplug_controls_display_and_mode(hass, vehicle, state):
    entry, read, _ = vehicle
    await configure(hass, entry)
    now = dt_util.utcnow()
    body = response(now - timedelta(seconds=60), state=state)
    read.return_value = body
    await tick(hass, 3)
    assert sensor(hass, "charge_state").state == state  # Equal timestamps.
    plug = body["data"]["vehicle"]["vehicleStatus"]["ev"]["EV_PLUG_STATE"]
    plug["cts"] = (now - timedelta(seconds=30)).isoformat()
    await tick(hass, 901)
    charge = sensor(hass, "charge_state")
    assert charge.state == "not_connected"
    assert charge.attributes["reported_at"] == plug["cts"]
    assert charge.attributes["raw_charge_state"] == state
    assert entry.runtime_data.twin.mode == "parked"
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert sensor(hass, "charge_state").state == "not_connected"
    await entry.runtime_data.async_apply_ev_push(
        {"cstate": "active", "utc": now.timestamp(), "soc": 70}, now.isoformat(),
    )
    assert sensor(hass, "charge_state").state == "charging"
    assert entry.runtime_data.twin.mode == "charging"


async def test_twin_success_is_independent_of_field_changes_and_failures(hass, vehicle):
    entry, read, _ = vehicle
    await configure(hass, entry)
    read.return_value = response(dt_util.utcnow())
    await tick(hass, 3)
    await tick(hass, 901)
    status = sensor(hass, "data_status").attributes
    assert status["digital_twin_success_count"] == 2 and not status["digital_twin_updated_fields"]
    success = status["digital_twin_last_success"]
    assert success and not status["full_read_last_success"]
    async with entry.runtime_data.request_lock:
        await tick(hass, 901)
    read.side_effect = CloudError(403)
    await tick(hass, 901)
    status = sensor(hass, "data_status").attributes
    assert status["digital_twin_last_success"] == success
    assert status["digital_twin_failure_count"] == 1 and status["digital_twin_success_count"] == 2


@pytest.mark.parametrize("seconds", [90, -172800])
async def test_full_deadline_reload_and_overdue(hass, vehicle, seconds):
    entry, read, full = vehicle
    store = schedule_store(hass, vehicle_key(entry, VIN))
    due = dt_util.utcnow() + timedelta(seconds=seconds)
    await store.async_save({"seconds": 86400, "due": due.isoformat()})
    assert await hass.config_entries.async_reload(entry.entry_id)
    owner = entry.runtime_data
    assert owner.full.due == due and owner.update_interval == timedelta(days=1)
    owner.client.auth.access_token = AsyncMock(return_value="fixture")
    owner.client.health = AsyncMock(return_value=VehicleHealth())
    owner.client.capabilities = AsyncMock(return_value=ControlSupport())
    full.return_value = Metrics.from_record({"soc": 65})
    if seconds > 0:
        await owner.async_read_now()
        assert owner.full.due == due
        await tick(hass, 60)
        full.assert_awaited_once()
        full.reset_mock()
    await tick(hass, 100)
    full.assert_awaited_once_with(VIN)
    assert owner.full.due > dt_util.utcnow()
    assert (await store.async_load())["due"] == owner.full.due.isoformat()
    attrs = sensor(hass, "data_status").attributes
    assert attrs["full_read_last_success"] and attrs["next_full_read"] == owner.full.due.isoformat()
    assert attrs["full_read_success_count"] == (2 if seconds > 0 else 1)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await tick(hass, 100)
    full.assert_awaited_once()
    await configure(hass, entry, False, poll_interval_minutes=0)
    assert entry.runtime_data.full.due is None
    assert await schedule_store(hass, vehicle_key(entry, VIN)).async_load() is None
    read.assert_not_awaited()


def test_odometer_without_session_end_is_not_trip_evidence():
    now = dt_util.utcnow()
    body = response(now)
    trip = body["data"]["vehicle"]["driveSessions"]["driveSessionHistory"]["reports"][0]["data"]
    del trip["sessionEndTs"]
    trip["driveEndOdometer"]["cts"] = now.isoformat()
    readings, _ = parse_response(body, VIN, now.timestamp())
    assert "odometer" not in readings


async def test_partial_push_unplug_keeps_original_state_and_clocks(hass, vehicle):
    entry, _, _ = vehicle
    owner = entry.runtime_data
    now = dt_util.utcnow()
    await owner.async_apply_ev_push(
        {"soc": 70, "cstate": "complete", "cplug": "connected", "utc": now.timestamp() - 30},
        now.isoformat(),
    )
    await owner.async_apply_ev_push(
        {"soc": 70, "cplug": "disconnected", "utc": now.timestamp()}, now.isoformat(),
    )
    assert sensor(hass, "charge_state").state == "not_connected"
    assert sensor(hass, "charge_state").attributes["inferred_from"] == "plug_status"
    assert owner.data.metrics.charge_state == "complete"
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert sensor(hass, "charge_state").state == "not_connected"


async def test_full_read_counts_partial_failure_and_removal(hass, vehicle):
    entry, _, full = vehicle
    owner = entry.runtime_data
    owner.client.auth.access_token = AsyncMock(return_value="fixture")
    owner.client.health = AsyncMock(return_value=VehicleHealth())
    owner.client.capabilities = AsyncMock(return_value=ControlSupport())
    full.side_effect = CloudError(503)
    await owner.async_refresh()
    owner.client.auth.access_token.side_effect = CloudError(503)
    await owner.async_refresh()
    assert owner.full.failure_count == owner.full.partial_count == 1
    assert owner.full.success_count == 0 and owner.full.last_success is None
    key = vehicle_key(entry, VIN)
    assert await schedule_store(hass, key).async_load()
    await hass.config_entries.async_remove(entry.entry_id)
    assert await schedule_store(hass, key).async_load() is None
