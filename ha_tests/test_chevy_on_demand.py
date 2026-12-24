"""HA configuration and telemetry checks with fixture GM responses."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from secrets import token_bytes
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, CONF_UNIT_OF_MEASUREMENT, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM
import jwt
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.chevy_on_demand import (
    CONFIG_ENTRY_MINOR_VERSION, CONF_POLL_INTERVAL, DOMAIN, EV_REFRESH_STATUS, INITIAL_READ_PENDING,
    MANUAL_REFRESH_STATUS, Snapshot, async_migrate_entry, snapshot_store,
)
from custom_components.chevy_on_demand.gm_auth import GMAuth
from custom_components.chevy_on_demand.ev_session import EVSession
from custom_components.chevy_on_demand.http import GM_HOST, AuthError, CloudError, ResponseMetadata, request_json
from custom_components.chevy_on_demand.storage import account_key
from custom_components.chevy_on_demand.telemetry import VehicleHealth
from custom_components.chevy_on_demand.vehicle import (
    ROUTE_NOT_IMPLEMENTED, Command, CommandPoll, CommandReceipt, CommandStatus, ControlSupport, Metrics, Vehicle, VehicleClient,
    command_support,
)

pytestmark = [pytest.mark.usefixtures("enable_custom_integrations"), pytest.mark.asyncio]


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """The fixture suite does not load Bluetooth or need its Linux mocks."""

TEST_VIN = "1GC00000000001234"
EQUINOX = Vehicle(TEST_VIN, "2025 Chevrolet Equinox EV", "Chevrolet", "Equinox EV")
DIAGNOSTIC_TIME = "2026-12-21T23:00:09.001Z"
DIAGNOSTIC_GROUPS = {
    name: {"status": "GOOD", "statusColor": "GREEN", "cts": DIAGNOSTIC_TIME}
    for name in ("HIGH_VOLTAGE_BATTERY", "LIFETIME_ENERGY_USED", "LV_BATTERY", "WASHER_FLUID_LOW", "TIRE_PRESSURE", "ODOMETER")
}
DIAGNOSTIC_GROUPS["BRAKE_FLUID_LOW"] = {"status": "CHECK", "statusColor": "YELLOW", "cts": DIAGNOSTIC_TIME}


@pytest.mark.parametrize("electric", [True, False])
async def test_configure_discover_and_refresh(hass: HomeAssistant, electric: bool) -> None:
    hass.config.units = METRIC_SYSTEM
    metrics = Metrics.from_record({
        "soc": 73, "ravg": 248, "cstate": "charging", "cplug": "connected", "tcl": 80, "kwh": 85,
        "cmode": "immediate", "odo": 13800, "tripcons": 20, "lifecons": 0, "ign": "OFF", "ts": DIAGNOSTIC_TIME,
    })

    async def authorize(auth, attempt, redirect):
        auth.subject = "test-only"
        auth.refresh_token = "fixture-refresh-token"

    with (
        patch.object(GMAuth, "metadata", AsyncMock(return_value={
            "authorization_endpoint": "https://example.invalid/authorize",
        })),
        patch.object(GMAuth, "authorize", authorize),
        patch.object(GMAuth, "access_token", AsyncMock(return_value="fixture-token")) as token,
        patch.object(VehicleClient, "vehicles", AsyncMock(return_value=[
            Vehicle(TEST_VIN, EQUINOX.name, EQUINOX.make, EQUINOX.model, electric),
        ])) as discover,
        patch.object(VehicleClient, "metrics", AsyncMock(side_effect=[
            metrics, replace(metrics, extra={**metrics.extra, "ign": "On"}),
        ])) as read,
        patch.object(VehicleClient, "health", AsyncMock(return_value=VehicleHealth(
            {"tire_left_front": 235, "fuel_level": 64, "oil_life": 90, "ambient_temperature": -4},
            {**DIAGNOSTIC_GROUPS, "NO_STATUS": {"cts": DIAGNOSTIC_TIME}},
            {"TIRE_PRESSURE/LEFT_FRONT_TIRE_PRESSURE": {"value": "235", "uom": "kPa"}},
        ))) as health,
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport({
            Command.LOCK: "eligible", Command.UNLOCK: "eligible", Command.SET_LIMIT: "eligible",
            Command.START: "eligible", Command.STOP: "eligible",
            Command.LOCK_TRUNK: "ineligible", Command.UNLOCK_TRUNK: "eligible",
            Command.HONK: "eligible", Command.FLASH: "eligible", Command.STOP_ALERT: "eligible",
        }, {"lockDoor": "eligible", "remotePreConditionEvStart": "eligible"}))) as capabilities,
        patch.object(VehicleClient, "send", AsyncMock(return_value=CommandReceipt())) as send,
    ):
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        assert flow["step_id"] == "user"
        flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {"redirect": "fixture-callback"})
        assert flow["step_id"] == "vehicle"
        discover.assert_awaited_once_with()
        read.assert_not_awaited()

        form = {"vin": TEST_VIN, "push_enabled": False}
        if electric:
            form.update(distance_unit="mi", pressure_unit="kPa", temperature_unit="°F", efficiency_unit="mi/kWh")
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], form)
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["title"] == EQUINOX.name
        entry = result["result"]
        assert "refresh_token" not in result["data"]
        await hass.async_block_till_done()
        assert entry.options[CONF_POLL_INTERVAL] == 0
        assert INITIAL_READ_PENDING not in entry.data
        assert read.await_count == int(electric)
        token.assert_awaited_once_with()
        health.assert_awaited_once_with(TEST_VIN)
        capabilities.assert_awaited_once_with(TEST_VIN)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1))
        await hass.async_block_till_done()
        discover.assert_awaited_once_with()
        assert read.await_count == int(electric)
        health.assert_awaited_once_with(TEST_VIN)
        capabilities.assert_awaited_once_with(TEST_VIN)

        buttons = hass.states.async_all("button")
        read_button = next(item.entity_id for item in buttons if item.entity_id.endswith("_read_vehicle_data"))
        registry = er.async_get(hass)
        assert registry.async_get(read_button).entity_category == EntityCategory.DIAGNOSTIC
        ev_refresh_button = registry.async_get_entity_id("button", DOMAIN, f"{TEST_VIN}_refresh_ev_telemetry")
        read_status = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_{MANUAL_REFRESH_STATUS}")
        ev_status = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_{EV_REFRESH_STATUS}")
        assert registry.async_get(read_status).entity_category == EntityCategory.DIAGNOSTIC
        assert hass.states.get(read_status).state == "Not run"
        coordinator = entry.runtime_data
        ignition_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_ignition")
        if electric:
            assert registry.async_get(ev_refresh_button).entity_category == EntityCategory.DIAGNOSTIC
            assert registry.async_get(ev_status).entity_category == EntityCategory.DIAGNOSTIC
            assert hass.states.get(ev_status).state == "Not run"
            ignition = hass.states.get(ignition_id)
            assert ignition.state == "off"
            assert ignition.attributes["reported_at"] == DIAGNOSTIC_TIME
            assert ignition.attributes["cached"] is False
        else:
            assert ignition_id is None
            assert ev_refresh_button is None
            assert ev_status is None
        assert not hass.states.async_all("switch")
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_diagnostic_group_TIRE_PRESSURE") is not None
        await hass.services.async_call("button", "press", {"entity_id": read_button}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get(read_status).state == "Completed"
        command_buttons = {
            command: registry.async_get_entity_id("button", DOMAIN, f"{TEST_VIN}_command_{command.name.lower()}")
            for command in (Command.LOCK, Command.UNLOCK, Command.START, Command.STOP)
        }
        liftgate = next(state.entity_id for state in hass.states.async_all("select") if state.entity_id.endswith("_liftgate"))
        assert all(registry.async_get(button).device_id for button in command_buttons.values())
        assert read.await_count == 2 * int(electric)
        assert health.await_count == capabilities.await_count == 2
        diagnostic_ids = {}
        for group, diagnostic in DIAGNOSTIC_GROUPS.items():
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_diagnostic_group_{group}")
            diagnostic_ids[group] = entity_id
            registered = registry.async_get(entity_id)
            assert registered.entity_category == EntityCategory.DIAGNOSTIC
            assert registered.device_id == registry.async_get(read_button).device_id
            state = hass.states.get(entity_id)
            assert state.state == diagnostic["status"]
            assert state.attributes["status_color"] == diagnostic["statusColor"]
            assert state.attributes["reported_at"] == diagnostic["cts"]
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_diagnostic_group_NO_STATUS") is None
        sensors = {state.entity_id: state.state for state in hass.states.async_all("sensor")}
        if electric:
            assert hass.states.get(ignition_id).state == "on"
            assert {"charging", "connected", "immediate", "Updated"} <= set(sensors.values())
            registry = er.async_get(hass)
            def sensor_id(key):
                return registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_{key}")

            def assert_unit_and_value(key, unit, value):
                state = hass.states.get(sensor_id(key))
                assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == unit
                assert float(state.state) == pytest.approx(value, abs=0.1)

            assert_unit_and_value("battery", "%", 73)
            assert_unit_and_value("charge_limit", "%", 80)
            assert_unit_and_value("battery_capacity", "kWh", 85)
            assert_unit_and_value("range_km", "mi", 154.1)
            assert_unit_and_value("tire_left_front", "kPa", 235)
            assert_unit_and_value("ambient_temperature", "°F", 24.8)
            assert_unit_and_value("trip_efficiency", "mi/kWh", 3.107)
            assert hass.states.get(sensor_id("lifetime_efficiency")).state == "unknown"
            options = await hass.config_entries.options.async_init(entry.entry_id)
            assert options["step_id"] == "init"
            await hass.config_entries.options.async_configure(options["flow_id"], {
                "distance_unit": "automatic", "pressure_unit": "psi", "temperature_unit": "°C",
                "efficiency_unit": "kWh/100km",
            })
            await hass.async_block_till_done()
            assert_unit_and_value("range_km", "km", 248)
            assert_unit_and_value("tire_left_front", "psi", 34.08)
            assert_unit_and_value("ambient_temperature", "°C", -4)
            assert_unit_and_value("trip_efficiency", "kWh/100km", 20)
            assert_unit_and_value("lifetime_efficiency", "kWh/100km", 0)

            tire_id = sensor_id("tire_left_front")
            registry.async_update_entity_options(tire_id, "sensor", {CONF_UNIT_OF_MEASUREMENT: "bar"})
            options = await hass.config_entries.options.async_init(entry.entry_id)
            await hass.config_entries.options.async_configure(options["flow_id"], {"pressure_unit": "automatic"})
            await hass.async_block_till_done()
            assert_unit_and_value("tire_left_front", "bar", 2.35)
            assert entry.runtime_data is coordinator
        else:
            assert {"64", "90", "Updated"} <= set(sensors.values())
            assert not hass.states.async_all("device_tracker")
        assert hass.states.get(liftgate).attributes["options"] == ["Choose action", "Unlock"]
        assert len(hass.states.async_all("button")) == 5 + int(electric)
        assert all(hass.states.get(button).state == "unknown" for button in command_buttons.values())
        cabin_target = registry.async_get_entity_id("select", DOMAIN, f"{TEST_VIN}_start_climate_temperature")
        if electric:
            assert hass.states.get(cabin_target).state == "Vehicle default"
            await hass.services.async_call("select", "select_option", {"entity_id": cabin_target, "option": "22 °C"}, blocking=True)
            assert entry.options["cabin_temperature_c"] == 22
            options = await hass.config_entries.options.async_init(entry.entry_id)
            await hass.config_entries.options.async_configure(options["flow_id"], {"temperature_unit": "°F"})
            await hass.async_block_till_done()
            assert hass.states.get(cabin_target).state == "72 °F"
            assert entry.options["cabin_temperature_c"] == 22
        else:
            assert cabin_target is None
        send.assert_not_awaited()
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("select", "select_option", {"entity_id": liftgate, "option": "Lock"}, blocking=True)
        for command, button in command_buttons.items():
            await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
            if command == Command.START and electric:
                send.assert_awaited_with(TEST_VIN, command, None, cabin_temperature_c=22)
            else:
                send.assert_awaited_with(TEST_VIN, command, None)
        if electric:
            await hass.services.async_call("select", "select_option", {
                "entity_id": cabin_target, "option": "Vehicle default",
            }, blocking=True)
            assert "cabin_temperature_c" not in entry.options
            target = hass.states.async_all("number")[0].entity_id
            await hass.services.async_call("number", "set_value", {"entity_id": target, "value": 85}, blocking=True)
            send.assert_awaited_with(TEST_VIN, Command.SET_LIMIT, 85)
            assert float(hass.states.get(target).state) == 80
        else:
            assert not hass.states.async_all("number")

        send.side_effect = CloudError(403)
        try:
            with pytest.raises(HomeAssistantError):
                await hass.services.async_call("button", "press", {"entity_id": command_buttons[Command.STOP]}, blocking=True)
        finally:
            send.side_effect = None
        assert coordinator.command_result == "Stop climate: GM HTTP 403"

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=2))
        await hass.async_block_till_done()
        assert read.await_count == 2 * int(electric)
        assert health.await_count == capabilities.await_count == 2
        stored_snapshot = await snapshot_store(hass, entry.entry_id).async_load()
        assert set(stored_snapshot) == (
            {"health", "controls", "fetched_at", "charging"} if electric else {"health", "controls", "fetched_at"}
        )
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert read.await_count == 2 * int(electric)
        assert send.await_count == 5 + int(electric)
        assert token.await_count == 2
        assert all(registry.async_get(button).device_id for button in command_buttons.values())
        assert all(hass.states.get(entity_id).attributes["cached"] for entity_id in diagnostic_ids.values())
        control_sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_control_support")
        assert hass.states.get(control_sensor).attributes["cached"] is True
        assert capabilities.await_count == 2
        data_status_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_data_status")
        data_status = hass.states.get(data_status_id)
        assert data_status.state == "Cached"
        assert data_status.attributes["fetched_at"] == stored_snapshot["fetched_at"]
        assert entry.runtime_data.update_interval is None
        if electric:
            ignition = hass.states.get(ignition_id)
            assert ignition.state == "on"
            assert ignition.attributes["cached"] is True
            assert ignition.attributes["fetched_at"] == stored_snapshot["fetched_at"]["charging"]
            assert ignition.attributes["reported_at"] == DIAGNOSTIC_TIME
        else:
            fuel_sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_fuel_level")
            assert float(hass.states.get(fuel_sensor).state) == 64
        assert health.await_count == 2

        send.side_effect = CloudError(reason="command_not_eligible")
        with pytest.raises(HomeAssistantError, match="GM no longer reports eligibility"):
            await hass.services.async_call("button", "press", {"entity_id": command_buttons[Command.LOCK]}, blocking=True)
        send.side_effect = None
        send.assert_awaited_with(TEST_VIN, Command.LOCK, None)
        assert registry.async_get(command_buttons[Command.LOCK]).device_id is None
        assert not entry.runtime_data.command_available(Command.LOCK)
        updated_cache = await snapshot_store(hass, entry.entry_id).async_load()
        assert updated_cache["controls"]["controls"][Command.LOCK.value] == "eligibility changed"

        if electric:
            read.side_effect = [metrics]
            await hass.services.async_call("button", "press", {"entity_id": ev_refresh_button}, blocking=True)
            read.assert_awaited_with(TEST_VIN, refresh=True, request_id=read.await_args.kwargs["request_id"])
            assert read.await_args.kwargs["request_id"]
            assert hass.states.get(ev_status).state == "Completed"
            assert health.await_count == capabilities.await_count == 2
            ignition = hass.states.get(ignition_id)
            assert ignition.state == "off"
            assert ignition.attributes["cached"] is False
            assert ignition.attributes["fetched_at"] != stored_snapshot["fetched_at"]["charging"]
            assert hass.states.get(data_status_id).state == "Partial"
            assert hass.states.get(control_sensor).attributes["cached"] is True
            assert hass.states.get(diagnostic_ids["TIRE_PRESSURE"]).attributes["cached"] is True
            assert entry.runtime_data.update_interval is None
            read.side_effect = [metrics]
            health.side_effect = CloudError(503)
            await hass.services.async_call("button", "press", {"entity_id": read_button}, blocking=True)
            assert hass.states.get(data_status_id).state == "Partial"
            assert hass.states.get(ignition_id).state == "off"
            assert hass.states.get(ignition_id).attributes["cached"] is False
            assert hass.states.get(diagnostic_ids["TIRE_PRESSURE"]).state == "GOOD"
            assert hass.states.get(diagnostic_ids["TIRE_PRESSURE"]).attributes["cached"] is True
            new_snapshot = await snapshot_store(hass, entry.entry_id).async_load()
            assert new_snapshot["fetched_at"]["health"] == stored_snapshot["fetched_at"]["health"]
        await hass.config_entries.async_remove(entry.entry_id)
        assert await snapshot_store(hass, entry.entry_id).async_load() is None


@pytest.mark.parametrize(("refresh_ev", "partial"), [(False, False), (False, True), (True, False)])
async def test_manual_refresh_status_reports_running_and_errors(hass: HomeAssistant, refresh_ev: bool, partial: bool) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))
    started, finish = asyncio.Event(), asyncio.Event()

    async def unavailable(*_args, **_kwargs):
        started.set()
        await finish.wait()
        raise CloudError(503)

    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch.object(GMAuth, "access_token", AsyncMock(side_effect=unavailable if not refresh_ev and not partial else None,
                                                      return_value="fixture-token")),
        patch.object(VehicleClient, "metrics", AsyncMock(side_effect=unavailable if refresh_ev else None,
                                                        return_value=Metrics.from_record({"soc": 73}))),
        patch.object(VehicleClient, "health", AsyncMock(side_effect=unavailable if partial else None)),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport())),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        button_key = "refresh_ev_telemetry" if refresh_ev else "manual_refresh"
        status_key = EV_REFRESH_STATUS if refresh_ev else MANUAL_REFRESH_STATUS
        other_key = MANUAL_REFRESH_STATUS if refresh_ev else EV_REFRESH_STATUS
        button_id = registry.async_get_entity_id("button", DOMAIN, f"{TEST_VIN}_{button_key}")
        status_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_{status_key}")
        other_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_{other_key}")
        task = hass.async_create_task(hass.services.async_call("button", "press", {"entity_id": button_id}, blocking=True))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            state = hass.states.get(status_id)
            assert state.state == "In progress"
            assert "started_at" in state.attributes
            assert "finished_at" not in state.attributes
            with pytest.raises(HomeAssistantError, match="already in progress"):
                await hass.services.async_call("button", "press", {"entity_id": button_id}, blocking=True)
            assert hass.states.get(status_id) == state
        finally:
            finish.set()
            if partial:
                await task
            else:
                with pytest.raises(HomeAssistantError):
                    await task

        result = hass.states.get(status_id)
        assert result.state == ("Partial" if partial else "Failed")
        assert "GM HTTP 503" in result.attributes["detail"]
        assert result.attributes["started_at"] <= result.attributes["finished_at"]
        assert hass.states.get(other_id).state == "Not run"
        assert entry.runtime_data.update_interval is None


def install_mobile_grant(auth: GMAuth, *, privileged=True):
    """Model a current mobile grant in transport tests that skip login."""
    auth._gm_token = "fixture-mobile-token"
    auth._gm_expires = monotonic() + 3600
    auth._gm_scopes = frozenset({"onstar", "gmoc", "user", "msso"})
    if privileged:
        auth._gm_scopes |= {"priv"}
    auth.authorized_vins = [TEST_VIN]
    auth._ms_expires = time() + 3600


@pytest.mark.parametrize(("problem", "expected"), [
    ("transport", "EV session connection failed or timed out"),
    ("header", "EV session token header was empty, ambiguous or invalid"),
    ("denial", "GM reported an EV session error"),
    ("http", "Opening the EV session returned GM HTTP 403"),
])
async def test_session_failure_on_read_and_limit_stops_before_write(
    hass: HomeAssistant, problem: str, expected: str,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))

    async def respond(_session, method, url, _host, *, response_metadata, stage, **kwargs):
        assert stage == "ev_session" and method == "POST" and url.endswith("/initSession")
        if problem == "transport":
            raise CloudError(stage=stage, reason="transport")
        if problem == "http":
            raise CloudError(403, stage=stage)
        if problem == "denial":
            return {"success": False, "error": "private fixture message"}
        response_metadata.ev_token = ""
        return {"results": [{"loginResponse": {"token": "private fixture token"},
                              "getVehicleChargingMetricsResponse": {"vehicleId": "fixture-car"}}]}

    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch.object(VehicleClient, "health", AsyncMock(return_value=VehicleHealth())),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport({Command.SET_LIMIT: "eligible"}))),
        patch("custom_components.chevy_on_demand.vehicle.request_json", side_effect=respond) as request,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        install_mobile_grant(coordinator.client.auth)
        coordinator.async_set_updated_data(Snapshot(
            metrics=Metrics.from_record({"soc": 73, "tcl": 80}), fetched_at={"charging": DIAGNOSTIC_TIME},
        ))
        assert await coordinator.async_read_now() == "Partial"
        assert coordinator.data.cached_sources == {"charging"}
        assert coordinator.data.fetched_at["charging"] == DIAGNOSTIC_TIME
        assert coordinator.data.metrics.battery == 73
        assert coordinator.data.errors == {"charging": expected}
        registry = er.async_get(hass)
        read_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_{MANUAL_REFRESH_STATUS}")
        assert hass.states.get(read_id).attributes["detail"] == f"Charging ({expected})"
        with pytest.raises(HomeAssistantError):
            await coordinator.async_send(Command.SET_LIMIT, 85)
        command_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_result")
        assert hass.states.get(command_id).state == f"Set charge limit: {expected}"
        assert request.await_count == 2
        assert coordinator.client.known_ev_id(TEST_VIN) is None
        assert "private fixture" not in repr(coordinator.data.as_cache())


def mobile_exchange(scope, vin=TEST_VIN):
    # The token itself always mentions priv. Only the response scope should count.
    token = jwt.encode({"vehs": [{"vin": vin}], "scope": "priv"}, token_bytes(32), algorithm="HS256")
    response = {"access_token": token, "expires_in": 3600}
    if scope is not None:
        response["scope"] = scope
    return response


@pytest.mark.parametrize("command", [Command.FLASH, Command.UNLOCK, Command.START])
@pytest.mark.parametrize("granted", [True, False])
async def test_login_and_renewal_share_one_token_without_replaying_a_command(command, granted):
    """All three reported 403 paths must use the chosen token on their first POST."""
    auth = GMAuth(object(), "fixture", save=AsyncMock())
    auth._ms_expires = time() + 3600
    client = VehicleClient(auth)
    base = "onstar gmoc user"
    first, second = mobile_exchange(base), mobile_exchange(base)
    initial = mobile_exchange(base + " priv")
    renewed = mobile_exchange(base + " priv")
    # Exercise loss and recovery of the optional grant across a renewal.
    exchanges = [first, CloudError(403), second, renewed] if granted else [first, initial, second, CloudError(403)]
    discovery = first if granted else initial
    selected = renewed if granted else second
    with (
        patch.object(auth, "_request_mobile_token", side_effect=exchanges) as exchange,
        patch.object(client, "capabilities", return_value=ControlSupport({command: "eligible"})),
        patch("custom_components.chevy_on_demand.vehicle.request_json",
              side_effect=[{"vehicles": []}, CloudError(403, stage="vehicle_command"), {}]) as request,
    ):
        await client.vehicles()
        assert request.await_args.kwargs["headers"]["authorization"] == "Bearer " + discovery["access_token"]
        assert auth.mobile_generation == 1
        auth._gm_expires = monotonic() + 30
        with pytest.raises(CloudError) as rejected:
            await client.send(TEST_VIN, command)
        assert rejected.value.status == 403
        assert request.await_count == 2
        assert request.await_args.args[1] == "POST"
        assert auth.priv_request == ("granted" if granted else "denied")
        assert auth.gm_priv_scope == ("present" if granted else "absent")
        await client.digital_twin(TEST_VIN)
        assert request.await_count == 3
        for call in request.await_args_list[1:]:
            assert call.kwargs["headers"]["authorization"] == "Bearer " + selected["access_token"]
        assert [call.args[0] for call in exchange.await_args_list] == [
            "onstar gmoc user msso", "onstar gmoc user msso priv",
        ] * 2
        assert auth.mobile_generation == 2
        auth.save.assert_not_awaited()


async def test_concurrent_renewal_never_publishes_an_intermediate_token():
    auth = GMAuth(object(), "fixture")
    auth._ms_expires = time() + 3600
    ordinary = mobile_exchange("onstar gmoc user")
    upgrade = mobile_exchange("onstar gmoc user priv")
    negotiating, finish = asyncio.Event(), asyncio.Event()

    async def exchange(scope):
        if scope.endswith(" priv"):
            negotiating.set()
            await finish.wait()
            return upgrade
        return ordinary

    with patch.object(auth, "_request_mobile_token", side_effect=exchange) as request:
        first = asyncio.create_task(auth.access_token())
        await asyncio.wait_for(negotiating.wait(), timeout=2)
        second = asyncio.create_task(auth.access_token())
        await asyncio.sleep(0)
        assert not second.done() and not auth._gm_token
        finish.set()
        assert await asyncio.gather(first, second) == [upgrade["access_token"]] * 2
        assert request.await_count == 2 and auth.mobile_generation == 1


@pytest.mark.parametrize(("replacement", "label"), [
    (mobile_exchange("onstar gmoc user priv", "1GC00000000009999"), "vehicle_mismatch"),
    (mobile_exchange("onstar gmoc user"), "absent"),
    (mobile_exchange(None), "unknown"),
    (mobile_exchange("onstar gmoc priv"), "incomplete"),
    ({**mobile_exchange("onstar gmoc user priv"), "expires_in": 30}, "short_lived"),
    ({"scope": "priv"}, "failed"),
    (CloudError(503), "failed"),
    (CloudError(400, oauth_error="invalid_scope"), "denied"),
], ids=["foreign", "omitted", "unknown", "incomplete", "short", "malformed", "outage", "denied"])
async def test_automatic_upgrade_preserves_ordinary_session_on_fallback(replacement, label):
    auth = GMAuth(object(), "fixture")
    auth._ms_expires = time() + 3600
    ordinary = mobile_exchange("onstar gmoc user")
    with patch.object(auth, "_request_mobile_token", side_effect=[ordinary, replacement]) as request:
        token = await auth.access_token()
        assert auth.priv_request == label
        assert auth.charge_limit_priv == "not_requested"
        assert auth.authorized_vins == [TEST_VIN]
        assert auth.gm_priv_scope == "absent"
        assert await auth.access_token() == token == ordinary["access_token"]
        with pytest.raises(CloudError):
            await auth.charge_limit_token(token, TEST_VIN)
        assert request.await_count == 2


async def test_command_catalog_reports_only_current_exchange_scope(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))

    first = mobile_exchange("fixture-private-scope priv")
    second = mobile_exchange("fixture-private-scope")
    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch("custom_components.chevy_on_demand.gm_auth.gm_auth.request_json",
              side_effect=[first, second, CloudError(403), mobile_exchange(None), first, CloudError(503)]) as request,
        patch.object(VehicleClient, "health", AsyncMock(return_value=VehicleHealth())),
        patch.object(VehicleClient, "metrics", AsyncMock(return_value=Metrics.from_record({"soc": 73}))),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport())),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        auth = coordinator.client.auth
        auth._ms_expires = time() + 3600
        registry = er.async_get(hass)
        catalog_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_catalog")

        def check_catalog(expected):
            attrs = hass.states.get(catalog_id).attributes
            assert attrs["gm_priv_scope"] == expected
            assert attrs["charge_limit_priv"] == "not_requested"
            assert "fixture-private-scope" not in repr(attrs)
            assert first["access_token"] not in repr(attrs)
            assert "gm_priv_scope" not in repr(coordinator.data.as_cache())
            assert "fixture-private-scope" not in repr(coordinator.data.as_cache())

        assert auth.gm_priv_scope == "unknown"
        assert await coordinator.async_read_now() == "Completed"
        check_catalog("present")
        assert await coordinator.async_read_now() == "Completed"
        request.assert_awaited_once()
        assert request.await_args.kwargs["data"]["scope"] == "onstar gmoc user msso"

        auth._gm_expires = monotonic() - 1
        assert auth.gm_priv_scope == "unknown"
        await coordinator.async_read_now()
        await auth.reject_access_token(first["access_token"])
        check_catalog("absent")
        assert auth.gm_priv_scope == "absent"
        await auth.reject_access_token(second["access_token"])
        assert auth.gm_priv_scope == "unknown"
        await coordinator.async_read_now()
        check_catalog("unknown")
        auth._gm_expires = monotonic() + 30
        await coordinator.async_read_now()
        check_catalog("present")
        auth._gm_expires = monotonic() + 30
        with pytest.raises(CloudError):
            await auth.access_token()
        assert auth.gm_priv_scope == "unknown"
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        check_catalog("unknown")
        assert hass.states.get(catalog_id).attributes["gm_scope_diagnostics"] == {}
        assert request.await_count == 6


async def test_catalog_compares_ordinary_and_rejected_upgrade_without_exposing_claims(hass, caplog):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}),
                            async_save=AsyncMock())
    ordinary = mobile_exchange("onstar gmoc user msso")
    upgrade = mobile_exchange("onstar gmoc user priv fixture-secret")
    # Even a complete JWT list cannot replace a permission missing from the response.
    upgrade["access_token"] = jwt.encode({
        "vehs": [{"vin": TEST_VIN}], "scope": "onstar gmoc user msso priv",
        "scp": ["priv", "fixture-secret"], "email": "private@example.invalid",
    }, token_bytes(32), algorithm="HS256")
    support = ControlSupport({Command.SET_LIMIT: "eligible"})
    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=support)),
        patch("custom_components.chevy_on_demand.gm_auth.gm_auth.request_json",
              side_effect=[ordinary, upgrade, ordinary, CloudError(403), mobile_exchange(None)]) as exchange,
        patch("custom_components.chevy_on_demand.vehicle.request_json") as send,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        owner = entry.runtime_data
        auth = owner.client.auth
        auth._ms_expires = time() + 3600
        owner.async_set_updated_data(Snapshot(capability=support))
        with pytest.raises(HomeAssistantError, match="lacks ordinary GM permissions"):
            await owner.async_send(Command.SET_LIMIT, 85)
        assert await auth.access_token() == ordinary["access_token"]
        assert exchange.await_count == 2
        send.assert_not_awaited()
        catalog = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_catalog")
        attrs = hass.states.get(catalog).attributes
        reports = attrs["gm_scope_diagnostics"]
        base = ["onstar", "gmoc", "user", "msso"]
        assert reports["ordinary"] == {
            "requested": base, "returned": base, "missing": [], "jwt_scope": ["priv"], "jwt_scp": None,
        }
        assert reports["privileged"] == {
            "requested": base + ["priv"], "returned": ["onstar", "gmoc", "user", "priv"],
            "missing": ["msso"], "jwt_scope": base + ["priv"], "jwt_scp": ["priv"],
        }
        assert attrs["gm_priv_scope"] == "absent" and attrs["charge_limit_priv"] == "failed"
        assert "gm_scope_diagnostics" not in repr(owner.data.as_cache())
        for private in ("fixture-secret", "private@example.invalid", ordinary["access_token"], upgrade["access_token"]):
            assert private not in repr((attrs, owner.data.as_cache(), entry.data, caplog.text))
        store.async_save.assert_not_awaited()

        # A refused later exchange must not display an earlier response as its own.
        assert attrs["gm_priv_request"] == "incomplete"
        auth._gm_expires = monotonic() - 1
        assert await auth.access_token() == ordinary["access_token"]
        assert auth.priv_request == "denied"
        refused = auth.scope_diagnostics["privileged"]
        assert refused["requested"] == base + ["priv"]
        assert all(refused[key] is None for key in ("returned", "missing", "jwt_scope", "jwt_scp"))
        assert reports["privileged"]["missing"] == ["msso"]
        auth._gm_expires = monotonic() - 1
        await auth.access_token()
        assert list(auth.scope_diagnostics) == ["ordinary"]
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(("result", "label"), [
    (mobile_exchange("priv msso user gmoc onstar"), "present"),
    (mobile_exchange("onstar gmoc user priv"), "failed"),
    (mobile_exchange("onstar privileged"), "absent"),
    (mobile_exchange(None), "unknown"),
    (mobile_exchange("priv", "1GC00000000009999"), "failed"),
    (CloudError(403), "denied"),
    (CloudError(400, oauth_error="invalid_scope"), "denied"),
    (CloudError(503), "failed"),
], ids=["granted", "incomplete", "omitted", "missing", "foreign", "forbidden", "invalid-scope", "outage"])
async def test_charge_limit_uses_automatic_upgrade_only_on_full_grant(hass, result, label):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))
    support = ControlSupport({Command.SET_LIMIT: "eligible"})
    ordinary = mobile_exchange("onstar gmoc user msso")

    async def respond(_session, method, url, _host, **kwargs):
        assert method == "POST" and label == "present"
        if url.endswith("/initSession"):
            assert kwargs["data"]["token"] == result["access_token"]
            return {"results": [{"loginResponse": {"token": "write-session"},
                                 "getVehicleChargingMetricsResponse": {"vehicleId": "fixture-car"}}]}
        assert url.endswith("/performSetChargingSettings")
        assert kwargs["headers"] == {"x-gm-mobiletoken": result["access_token"], "x-gm-token": "write-session"}
        assert kwargs["data"]["tcl"] == "85"
        return {"success": True, "ref": kwargs["data"]["clientRequestId"]}

    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=support)),
        patch("custom_components.chevy_on_demand.gm_auth.gm_auth.request_json", side_effect=[ordinary, result]) as exchange,
        patch("custom_components.chevy_on_demand.vehicle.request_json", side_effect=respond) as request,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        owner = entry.runtime_data
        auth = owner.client.auth
        auth._ms_expires = time() + 3600
        await auth.access_token()
        assert auth.charge_limit_priv == "not_requested"
        owner.async_set_updated_data(Snapshot(capability=support))
        if label == "present":
            await owner.async_send(Command.SET_LIMIT, 85)
            assert request.await_count == 2
            assert await auth.access_token() == result["access_token"]
            assert owner.client._ev_sessions[TEST_VIN].token == "write-session"
        else:
            with pytest.raises(HomeAssistantError):
                await owner.async_send(Command.SET_LIMIT, 85)
            request.assert_not_awaited()
            assert await auth.access_token() == ordinary["access_token"]
            assert TEST_VIN not in owner.client._ev_sessions
        assert exchange.await_count == 2
        assert exchange.await_args.kwargs["data"]["scope"] == "onstar gmoc user msso priv"
        catalog = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_catalog")
        attrs = hass.states.get(catalog).attributes
        assert attrs["charge_limit_priv"] == ("existing" if label == "present" else label)
        if label == "present":
            assert attrs["gm_scope_diagnostics"]["privileged"]["missing"] == []
        if isinstance(result, dict) and result.get("scope") == "priv":
            # The synthetic grant here is for a different vehicle.
            assert attrs["gm_scope_diagnostics"]["privileged"]["returned"] is None
        assert attrs["gm_priv_scope"] == ("present" if label == "present" else "absent")
        assert "charge_limit_priv" not in repr(owner.data.as_cache())
        if isinstance(result, dict):
            assert result["access_token"] not in repr((attrs, owner.data.as_cache(), entry.data))
            if label != "present":
                assert result["access_token"] not in repr(vars(auth))
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("base", ["onstar gmoc user msso", "onstar gmoc user"])
async def test_shared_grant_serves_reads_and_next_target_across_renewal(base):
    auth = GMAuth(object(), "fixture", save=AsyncMock())
    auth._ms_expires = time() + 3600
    client = VehicleClient(auth)
    ordinary = mobile_exchange(base)
    upgrade, renewed = mobile_exchange(f"{base} priv"), mobile_exchange(f"{base} priv")
    token = upgrade["access_token"]
    login = {"results": [{"loginResponse": {"token": "ev-session"},
                          "getVehicleChargingMetricsResponse": {"vehicleId": "car"}}]}
    reading = {"results": [{"vehicleId": "car", "soc": 70}]}
    support = ControlSupport({Command.SET_LIMIT: "eligible"})
    with (
        patch.object(auth, "_request_mobile_token", side_effect=[ordinary, upgrade, mobile_exchange(base), renewed]) as exchange,
        patch.object(client, "capabilities", return_value=support),
        patch("custom_components.chevy_on_demand.vehicle.request_json",
              side_effect=[login, {}, reading, {"vehicles": []}, {}, login, reading]) as request,
    ):
        await client.send(TEST_VIN, Command.SET_LIMIT, 85)
        assert auth.gm_priv_scope == "present" and auth.charge_limit_priv == "existing"
        reports = auth.scope_diagnostics
        expected_missing = [] if "msso" in base else ["msso"]
        assert reports["ordinary"]["missing"] == reports["privileged"]["missing"] == expected_missing
        # A late refusal from a read using the previous bearer cannot evict this one.
        await auth.reject_access_token(ordinary["access_token"])
        await client.metrics(TEST_VIN)
        await client.vehicles()
        await client.send(TEST_VIN, Command.SET_LIMIT, 80)
        assert auth.charge_limit_priv == "existing"
        assert [call.args[0] for call in exchange.await_args_list] == [
            "onstar gmoc user msso", "onstar gmoc user msso priv",
        ]
        init, first, read, garage, second = request.await_args_list
        assert init.kwargs["data"]["token"] == token
        assert garage.kwargs["headers"]["authorization"] == f"Bearer {token}"
        for call in (first, read, second):
            assert call.kwargs["headers"] == {"x-gm-mobiletoken": token, "x-gm-token": "ev-session"}

        auth._gm_expires = monotonic() + 30
        await client.metrics(TEST_VIN)
        assert exchange.await_count == 4 and exchange.await_args.args == ("onstar gmoc user msso priv",)
        assert auth.gm_priv_scope == "present" and auth.priv_request == "granted"
        assert request.await_args_list[5].kwargs["data"]["token"] == renewed["access_token"]
        assert request.await_args.kwargs["headers"]["x-gm-mobiletoken"] == renewed["access_token"]
        auth.save.assert_not_awaited()


@pytest.mark.parametrize("missing", ["onstar", "gmoc", "user", "msso", "fixture-unlisted"])
async def test_upgrade_must_preserve_every_grant_even_if_hidden_from_catalog(missing):
    auth = GMAuth(object(), "fixture")
    auth._ms_expires = time() + 3600
    base = ["onstar", "gmoc", "user", "msso", "fixture-unlisted"]
    ordinary = mobile_exchange(" ".join(base))
    reduced = mobile_exchange("priv " + " ".join(word for word in base if word != missing))
    complete = mobile_exchange("priv user msso fixture-unlisted gmoc onstar user")
    with patch.object(auth, "_request_mobile_token", side_effect=[ordinary, reduced, ordinary, complete]):
        token = await auth.access_token()
        generation = auth.mobile_generation
        with pytest.raises(CloudError) as exc:
            await auth.charge_limit_token(token, TEST_VIN)
        assert exc.value.reason == "incomplete_mobile_scope"
        assert await auth.access_token() == token and auth.mobile_generation == generation
        assert auth.gm_priv_scope == "absent"
        assert "fixture-unlisted" not in repr(auth.scope_diagnostics)
        auth._gm_expires = monotonic() - 1
        token = await auth.access_token()
        assert await auth.charge_limit_token(token, TEST_VIN) == complete["access_token"]
        assert "fixture-unlisted" not in repr(auth.scope_diagnostics)


@pytest.mark.parametrize("scope", [None, "", "onstar,user", ["onstar", "user"]])
async def test_unreadable_ordinary_grant_cannot_authorize_a_replacement(scope):
    auth = GMAuth(object(), "fixture")
    auth._ms_expires = time() + 3600
    with patch.object(auth, "_request_mobile_token", return_value=mobile_exchange(scope)) as exchange:
        token = await auth.access_token()
        with pytest.raises(CloudError) as exc:
            await auth.charge_limit_token(token, TEST_VIN)
        assert exc.value.reason == "ordinary_scope_unconfirmed"
        assert await auth.access_token() == token
        assert auth.gm_priv_scope == "unknown"
        exchange.assert_awaited_once_with("onstar gmoc user msso")


async def test_mobile_replacement_during_ev_login_discards_late_session():
    auth = GMAuth(object(), "fixture")
    install_mobile_grant(auth)
    client = VehicleClient(auth)

    async def reject_during_login(token, vin):
        await auth.reject_access_token(token)
        return EVSession("late", "car", monotonic() + 600, "sid", "globalb")

    with (
        patch.object(client, "capabilities", return_value=ControlSupport({Command.SET_LIMIT: "eligible"})),
        patch.object(client, "_open_ev_session", side_effect=reject_during_login),
        patch("custom_components.chevy_on_demand.vehicle.request_json") as request,
        pytest.raises(CloudError) as exc,
    ):
        await client.send(TEST_VIN, Command.SET_LIMIT, 85)
    assert exc.value.reason == "mobile_token_changed"
    assert not client._ev_sessions
    request.assert_not_awaited()


@pytest.mark.parametrize("failure", [CloudError(429, retry_after=90), CloudError(400, oauth_error="invalid_grant")])
async def test_priv_exchange_honors_throttling_and_revocation(failure):
    auth = GMAuth(object(), "fixture")
    auth._ms_expires = time() + 3600
    expected = AuthError if failure.invalid_grant else CloudError
    with patch.object(auth, "_request_mobile_token", side_effect=[mobile_exchange("onstar"), failure]) as exchange:
        with pytest.raises(expected):
            await auth.access_token()
        with pytest.raises(expected):
            await auth.access_token()
        assert exchange.await_count == 2
        assert auth.gm_priv_scope == "unknown" and not auth._gm_token


@pytest.mark.parametrize("command", [Command.SET_LIMIT, Command.CHARGE_NOW, Command.STOP_CHARGING, Command.LOCK])
async def test_no_priv_exchange_for_blocked_target_or_other_commands(command):
    auth = GMAuth(object(), "fixture")
    install_mobile_grant(auth, privileged=False)
    client = VehicleClient(auth)
    client._store_session(TEST_VIN, EVSession("ev", "car", monotonic() + 600, "sid", "globalb"))
    status = "requires additional authorization" if command == Command.SET_LIMIT else "eligible"
    with (
        patch.object(client, "capabilities", AsyncMock(return_value=ControlSupport({command: status}))),
        patch("custom_components.chevy_on_demand.gm_auth.gm_auth.request_json") as exchange,
        patch("custom_components.chevy_on_demand.vehicle.request_json", return_value={}) as request,
    ):
        if command == Command.SET_LIMIT:
            with pytest.raises(CloudError, match="GM response unavailable"):
                await client.send(TEST_VIN, command, 80)
            request.assert_not_awaited()
        else:
            await client.send(TEST_VIN, command)
            request.assert_awaited_once()
        exchange.assert_not_awaited()
        assert auth.charge_limit_priv == "not_requested"


async def test_grant_expiring_during_ev_login_stops_before_target_write():
    auth = GMAuth(object(), "fixture")
    install_mobile_grant(auth)
    client = VehicleClient(auth)
    support = ControlSupport({Command.SET_LIMIT: "eligible"})
    session = EVSession("temporary", "car", monotonic() + 600, "sid", "globalb")

    async def expire_grant(*args):
        auth._gm_expires = monotonic() - 1
        return session

    with (
        patch.object(client, "capabilities", AsyncMock(return_value=support)),
        patch.object(client, "_open_ev_session", side_effect=expire_grant),
        patch("custom_components.chevy_on_demand.vehicle.request_json") as request,
        pytest.raises(CloudError) as exc,
    ):
        await client.send(TEST_VIN, Command.SET_LIMIT, 85)
    assert exc.value.reason == "priv_scope_expired"
    request.assert_not_awaited()


async def test_millisecond_string_session_refreshes_cached_charging_in_ha(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))
    expiry = str(int(time() + 600) * 1000)
    token = jwt.encode({"exp": expiry}, token_bytes(32), algorithm="HS256")

    async def respond(_session, method, url, _host, *, response_metadata, **kwargs):
        if url.endswith("/initSession"):
            response_metadata.ev_token = token
            return {"results": [{"getVehicleChargingMetricsResponse": {"vehicleId": "fixture-car"}}]}
        assert method == "GET" and url.endswith("/getVehicleChargingMetrics")
        assert kwargs["headers"]["x-gm-token"] == token
        return {"results": [{"vehicleId": "fixture-car", "soc": 74, "tcl": 80}]}

    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch.object(GMAuth, "access_token", AsyncMock(return_value="fixture")),
        patch.object(VehicleClient, "health", AsyncMock(return_value=VehicleHealth())),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport())),
        patch("custom_components.chevy_on_demand.vehicle.request_json", side_effect=respond) as request,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        coordinator.client.auth.authorized_vins = [TEST_VIN]
        coordinator.async_set_updated_data(Snapshot(
            metrics=Metrics.from_record({"soc": 73}), fetched_at={"charging": DIAGNOSTIC_TIME},
        ))
        assert await coordinator.async_read_now() == "Completed"
        assert request.await_count == 2
        assert coordinator.data.metrics.battery == 74
        assert "charging" not in coordinator.data.cached_sources
        registry = er.async_get(hass)
        catalog_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_catalog")
        attributes = hass.states.get(catalog_id).attributes
        assert attributes["ev_session_expiry"] == "jwt"
        assert attributes["ev_session_expiry_format"] == "milliseconds_string"
        for data in (attributes, coordinator.data.as_cache()):
            assert token not in repr(data) and expiry not in repr(data)


async def test_polling_interval_changes_and_respects_gm_cooldown(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": False},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))

    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch("custom_components.chevy_on_demand.coordinator.monotonic", return_value=10000) as clock,
        patch.object(GMAuth, "access_token", AsyncMock(return_value="fixture-token")) as token,
        patch.object(VehicleClient, "health", AsyncMock(side_effect=[
            CloudError(429, retry_after=14400), VehicleHealth(),
        ])) as health,
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport())) as capabilities,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator.update_interval is None
        token.assert_not_awaited()
        with pytest.raises(HomeAssistantError):
            await coordinator.async_send(Command.LOCK)

        form = await hass.config_entries.options.async_init(entry.entry_id)
        invalid = await hass.config_entries.options.async_configure(form["flow_id"], {CONF_POLL_INTERVAL: 0.5})
        assert invalid["errors"] == {CONF_POLL_INTERVAL: "invalid_poll_interval"}
        await hass.config_entries.options.async_configure(form["flow_id"], {CONF_POLL_INTERVAL: 30})
        await hass.async_block_till_done()
        assert coordinator is entry.runtime_data
        assert coordinator.update_interval == timedelta(minutes=30)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=29))
        await hass.async_block_till_done(wait_background_tasks=True)
        token.assert_not_awaited()

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=31))
        await hass.async_block_till_done(wait_background_tasks=True)
        health.assert_awaited_once_with(TEST_VIN)
        capabilities.assert_not_awaited()
        with pytest.raises(HomeAssistantError, match="cooldown"):
            await coordinator.async_read_now()

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=31))
        await hass.async_block_till_done(wait_background_tasks=True)
        token.assert_awaited_once_with()
        health.assert_awaited_once_with(TEST_VIN)

        clock.return_value += 14400
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=31))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert health.await_count == 2
        capabilities.assert_awaited_once_with(TEST_VIN)

        form = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(form["flow_id"], {CONF_POLL_INTERVAL: 0})
        await hass.async_block_till_done()
        assert coordinator.update_interval is None
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert token.await_count == health.await_count == 2


async def test_migration_restores_action_buttons_and_detaches_retired_controls(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"vin": TEST_VIN}, minor_version=3)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, TEST_VIN)})
    restored = registry.async_get_or_create("button", DOMAIN, f"{TEST_VIN}_command_lock", config_entry=entry)
    registry.async_update_entity(restored.entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION)
    kept_hidden = registry.async_get_or_create("button", DOMAIN, f"{TEST_VIN}_command_honk", config_entry=entry, device_id=device.id)
    retired = [registry.async_get_or_create(platform, DOMAIN, f"{TEST_VIN}_{key}", config_entry=entry, device_id=device.id)
               for platform, key in (("select", "actions_doors"), ("switch", "remote_climate_request"))]

    assert await async_migrate_entry(hass, entry)
    assert entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
    assert registry.async_get(restored.entity_id).hidden_by is None
    assert registry.async_get(restored.entity_id).disabled_by is None
    assert registry.async_get(kept_hidden.entity_id).device_id is None
    assert registry.async_get(kept_hidden.entity_id).disabled_by is None
    for entity in retired:
        entry_in_registry = registry.async_get(entity.entity_id)
        assert entry_in_registry.device_id is None
        assert entry_in_registry.disabled_by == er.RegistryEntryDisabler.INTEGRATION


async def test_client_requests_only_garage_and_ev_snapshot() -> None:
    auth = SimpleNamespace(
        mobile_generation=0,
        access_token=AsyncMock(return_value="fixture-mobile-token"),
        device_id="fixture-device",
        authorized_vins=[TEST_VIN],
        session=object(),
    )
    response = AsyncMock(side_effect=[
        {"vehicles": [{"vin": TEST_VIN, "year": "2025", "make": "Chevrolet", "model": "Equinox EV"}]},
        {"results": [{"loginResponse": {"token": "test-ev"}, "getVehicleChargingMetricsResponse": {"vehicleId": "test-car"}}]},
        {"results": [{"vehicleId": "test-car", "soc": "0", "ravg": 0, "cstate": "UNCONNECTED"}]},
        {"results": [{"vehicleId": "test-car", "soc": 80, "cstate": "ACTIVE"}]},
    ])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", response):
        client = VehicleClient(auth)
        assert await client.vehicles() == [EQUINOX]
        assert await client.metrics(TEST_VIN) == Metrics(0, 0, "not_connected", extra={"soc": "0", "ravg": 0, "cstate": "UNCONNECTED"})
        metrics = await client.metrics(TEST_VIN, refresh=True)
        assert metrics.battery == 80
        assert metrics.charge_state == "charging"
    assert [call.args[1] for call in response.await_args_list] == ["GET", "POST", "GET", "POST"]
    assert [call.args[2].rsplit("/", 1)[1] for call in response.await_args_list] == [
        "assets", "initSession", "getVehicleChargingMetrics", "performVehicleChargingMetricsQuery",
    ]
    form = response.await_args.kwargs["data"]
    assert form["vehicleId"] == "test-car"
    assert form["clientDeviceId"] == auth.device_id
    assert form["refreshTrigger"] == "pull_to_refresh"
    assert form["clientRequestId"]


async def test_start_climate_sends_temperature_only_when_eligible() -> None:
    auth = SimpleNamespace(
        access_token=AsyncMock(return_value="fixture-mobile-token"),
        authorized_vins=[TEST_VIN], session=object(),
    )
    support = ControlSupport({Command.START: "eligible"}, {"remotePreConditionEvStart": "eligible"})
    response = AsyncMock(return_value={})
    client = VehicleClient(auth)
    with (
        patch.object(client, "capabilities", AsyncMock(return_value=support)),
        patch("custom_components.chevy_on_demand.vehicle.request_json", response),
    ):
        await client.send(TEST_VIN, Command.START, cabin_temperature_c=22)
        assert response.await_args.args[1:3] == ("POST", f"https://na-mobile-api.gm.com/veh/cmd/v3/start/{TEST_VIN}")
        assert response.await_args.kwargs["json"] == {"cabinTemperature": 22}
        await client.send(TEST_VIN, Command.START)
        assert response.await_args.kwargs["json"] is None
        support.advertised["remotePreConditionEvStart"] = "ineligible"
        with pytest.raises(CloudError) as error:
            await client.send(TEST_VIN, Command.START, cabin_temperature_c=22)
        assert error.value.reason == "cabin_temperature_not_eligible"
    assert response.await_count == 2


@pytest.mark.parametrize(("command", "action", "body"), [
    (Command.LOCK, "lock", {"lockDoorRequest": {"delay": 0}}),
    (Command.UNLOCK, "unlock", {"unlockDoorRequest": {"delay": 0}}),
    (Command.START, "start", None),
    (Command.STOP, "cancelStart", None),
    (Command.LOCK_TRUNK, "lockTrunk", {"lockTrunkRequest": {"delay": 0}}),
    (Command.UNLOCK_TRUNK, "unlockTrunk", {"unlockTrunkRequest": {"delay": 0}}),
    (Command.HONK, "alert", {"action": ["Honk"], "delay": 0, "duration": 1}),
    (Command.FLASH, "alert", {"action": ["Flash"], "delay": 0, "duration": 1}),
    (Command.STOP_ALERT, "cancelAlert", None),
])
async def test_v3_controls_use_expected_command_and_payload(command: Command, action: str, body: dict | None) -> None:
    auth = SimpleNamespace(
        access_token=AsyncMock(return_value="fixture-mobile-token"), authorized_vins=[TEST_VIN], session=object(),
    )
    client = VehicleClient(auth)
    with (
        patch.object(client, "capabilities", AsyncMock(return_value=ControlSupport({command: "eligible"}))) as eligibility,
        patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value={})) as request,
    ):
        receipt = await client.send(TEST_VIN, command)

    eligibility.assert_awaited_once_with(TEST_VIN)
    request.assert_awaited_once()
    assert request.await_args.args[1:] == ("POST", f"https://{GM_HOST}/veh/cmd/v3/{action}/{TEST_VIN}", GM_HOST)
    assert request.await_args.kwargs["json"] == body
    assert receipt.status == CommandStatus.SUBMITTED


@pytest.mark.parametrize(("command", "alias", "action", "body"), [
    (Command.LOCK, "lockDoor", "lock", {"lockDoorRequest": {"delay": 0}}),
    (Command.UNLOCK, "unlockDoor", "unlock", {"unlockDoorRequest": {"delay": 0}}),
    (Command.START, "start", "start", {}),
    (Command.STOP, "cancelStart", "cancelStart", {}),
    (Command.LOCK_TRUNK, "lockTrunk", "lockTrunk", {"lockTrunkRequest": {"delay": 0}}),
    (Command.UNLOCK_TRUNK, "unlockTrunk", "unlockTrunk", {"unlockTrunkRequest": {"delay": 0}}),
    (Command.HONK, "alert", "alert", {"alertRequest": {"action": ["Honk"], "delay": 0, "duration": 1}}),
    (Command.FLASH, "alert", "alert", {"alertRequest": {"action": ["Flash"], "delay": 0, "duration": 1}}),
    (Command.STOP_ALERT, "cancelAlert", "cancelAlert", {}),
])
async def test_catalog_selects_v1_command_and_payload(command: Command, alias: str, action: str, body: dict) -> None:
    auth = SimpleNamespace(
        access_token=AsyncMock(return_value="fixture-mobile-token"), authorized_vins=[TEST_VIN], session=object(),
    )
    path = f"/api/v1/account/vehicles/{{VIN}}/commands/{action}"
    details = {"vin": TEST_VIN, "commands": {"vehicleCommands": [{"name": alias, "isEligible": True, "url": path}]}}
    client = VehicleClient(auth)
    with patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(side_effect=[details, {}])) as request:
        receipt = await client.send(TEST_VIN, command)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST"]
    assert request.await_args.args[2:] == (f"https://{GM_HOST}{path.replace('{VIN}', TEST_VIN)}", GM_HOST)
    assert request.await_args.kwargs["json"] == body
    assert receipt.status == CommandStatus.SUBMITTED


async def test_catalog_prefers_v3_and_does_not_resubmit_on_rejection() -> None:
    auth = SimpleNamespace(
        access_token=AsyncMock(return_value="fixture-mobile-token"), authorized_vins=[TEST_VIN], session=object(),
    )
    details = {"vin": TEST_VIN, "commands": {"vehicleCommands": [
        {"name": "unlockDoor", "isEligible": True, "url": "/api/v1/account/vehicles/{VIN}/commands/unlock"},
        {"name": "unlockDoor", "isEligible": True, "url": "/veh/cmd/v3/unlock/{VIN}"},
    ]}}
    client = VehicleClient(auth)
    response = AsyncMock(side_effect=[details, CloudError(403)])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", response), pytest.raises(CloudError) as refused:
        await client.send(TEST_VIN, Command.UNLOCK)
    assert refused.value.status == 403
    assert [call.args[1] for call in response.await_args_list] == ["GET", "POST"]
    assert response.await_args.args[2] == f"https://{GM_HOST}/veh/cmd/v3/unlock/{TEST_VIN}"


@pytest.mark.parametrize(("command", "level", "action"), [
    (Command.SET_LIMIT, 81, "performSetChargingSettings"),
    (Command.STOP_CHARGING, None, "performStopCharging"),
])
async def test_ev_controls_discard_a_refused_session_without_resending(command: Command, level: int | None, action: str) -> None:
    auth = GMAuth(object(), "fixture-device")
    install_mobile_grant(auth)
    client = VehicleClient(auth)
    response = AsyncMock(side_effect=[
        {"results": [{"loginResponse": {"token": "fixture-ev"}, "getVehicleChargingMetricsResponse": {"vehicleId": "fixture-car"}}]},
        CloudError(403, stage="ev_command"),
    ])
    with (
        patch.object(client, "capabilities", AsyncMock(return_value=ControlSupport({command: "eligible"}))) as eligibility,
        patch("custom_components.chevy_on_demand.vehicle.request_json", response),
        pytest.raises(CloudError) as result,
    ):
        await client.send(TEST_VIN, command, level)

    eligibility.assert_awaited_once_with(TEST_VIN)
    assert result.value.status == 403
    assert result.value.stage == "ev_command"
    assert [call.args[2].rsplit("/", 1)[1] for call in response.await_args_list] == ["initSession", action]
    assert response.await_args.kwargs["read_forbidden_code"] == (command == Command.SET_LIMIT)
    headers = response.await_args.kwargs["headers"]
    assert headers == {"x-gm-mobiletoken": "fixture-mobile-token", "x-gm-token": "fixture-ev"}
    form = response.await_args.kwargs["data"]
    assert form["vehicleId"] == "fixture-car"
    assert form.get("tcl") == (str(level) if level is not None else None)
    if command == Command.SET_LIMIT:
        assert form["clientDeviceId"] == auth.device_id
        assert form["refreshTrigger"] == "setTargetChargeLevel"
    else:
        assert "refreshTrigger" not in form
    assert TEST_VIN not in client._ev_sessions


@pytest.mark.parametrize(("error_body", "gm_code"), [
    (b'{"error":{"code":"EV_WRITE_FORBIDDEN","message":"private response details"}}', "EV_WRITE_FORBIDDEN"),
    (b'{"errors":[{"errorCode":403007}]}', "403007"),
    (b'{"error":"access_denied"}', "access_denied"),
    (b'{"code":"eyJ.example.signature","message":"private response details"}', None),
    (json.dumps({"code": TEST_VIN}).encode(), None),
    (b'<html>Forbidden</html>', None),
    (b'{"code":"EV_WRITE_FORBIDDEN","message":"' + b'x' * 4096 + b'"}', None),
])
@pytest.mark.parametrize("v3", [False, True])
async def test_charge_limit_403_shows_only_safe_gm_error_code(
    hass: HomeAssistant, error_body: bytes, gm_code: str | None, v3: bool,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))
    route = "performSetChargingSettings"
    details = {"vin": TEST_VIN, "commands": {"vehicleCommands": [{
        "name": "evTargetChargeLevelUpdate" if v3 else route, "isEligible": True,
        "url": f"/veh/ev/v3/setTargetChargeLevel/{TEST_VIN}" if v3 else f"/api/gmone/v1/vehicle/{route}",
    }]}}
    responses = {
        "details": (200, json.dumps(details).encode()),
        "initSession": (200, b'{"results":[{"loginResponse":{"token":"fixture-ev"},'
                             b'"getVehicleChargingMetricsResponse":{"vehicleId":"fixture-car"}}]}'),
        route: (403, error_body),
    }
    requests = []

    @asynccontextmanager
    async def response(method, url, **_kwargs):
        action = url.rsplit("/", 1)[1]
        if action == route:
            assert _kwargs["headers"]["x-gm-token"] == "updated-session"
            assert _kwargs["data"]["tcl"] == "85"
        requests.append((method, action))
        status, body = responses[action]

        async def chunks(size):
            for index in range(0, len(body), size):
                yield body[index:index + size]

        headers = {"X-GM-Token": "updated-session"} if action == "initSession" else {}
        yield SimpleNamespace(status=status, headers=headers, content=SimpleNamespace(iter_chunked=chunks))

    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        install_mobile_grant(coordinator.client.auth)
        coordinator.async_set_updated_data(Snapshot(capability=command_support(details)))
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        catalog_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_catalog")
        assert hass.states.get(catalog_id).attributes["charge_limit_route"] == route
        number_id = registry.async_get_entity_id("number", DOMAIN, f"{TEST_VIN}_command_set_limit")
        status_id = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_result")
        with patch.object(coordinator.client.auth.session, "request", side_effect=response):
            with pytest.raises(HomeAssistantError) as error:
                await hass.services.async_call("number", "set_value", {"entity_id": number_id, "value": 85}, blocking=True)
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1))
            await hass.async_block_till_done(wait_background_tasks=True)

        expected = "Submitting the EV command returned GM HTTP 403"
        if gm_code:
            expected = f"{expected} (GM code {gm_code})"
        assert str(error.value) == f"{expected}. Vehicle execution was not verified."
        assert hass.states.get(status_id).state == f"Set charge limit: {expected}"
        assert requests == [("GET", "details"), ("POST", "initSession"), ("POST", route)]
        attributes = hass.states.get(catalog_id).attributes
        assert attributes["charge_limit_priv"] == "existing"
        assert attributes["ev_session_source"] == "header"
        assert attributes["ev_session_rotated"] is True
        assert attributes["ev_session_expiry"] == "fallback"
        assert attributes["ev_default_chrg"] == "unknown"
        assert "updated-session" not in repr(attributes)
        assert "updated-session" not in repr(coordinator.data.as_cache())
        assert coordinator.update_interval is None
        assert TEST_VIN not in coordinator.client._ev_sessions


@pytest.mark.parametrize("renewed_token_rejected", [False, True])
async def test_command_eligibility_renews_rejected_token_before_sending(renewed_token_rejected: bool) -> None:
    auth = GMAuth(object(), "fixture-device")
    auth._gm_token = "original-token"
    auth._gm_expires = monotonic() + 3600
    auth._ms_expires = time() + 3600
    auth.authorized_vins = [TEST_VIN]
    client = VehicleClient(auth)
    client._ev_sessions[TEST_VIN] = EVSession("old-ev-token", "fixture-car", monotonic() + 300, "test-sid", "globalb")
    eligibility = {"vin": TEST_VIN, "commands": {"vehicleCommands": [{"name": "lockDoor", "isEligible": True}]}}

    async def exchange():
        assert auth._gm_token == ""
        auth._gm_token = "renewed-token"
        auth._gm_expires = monotonic() + 3600
        auth.authorized_vins = [TEST_VIN]
        return auth._gm_token

    responses = [CloudError(401), CloudError(401)] if renewed_token_rejected else [CloudError(401), eligibility, {}]
    with (
        patch.object(auth, "_exchange", AsyncMock(side_effect=exchange)) as renew,
        patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(side_effect=responses)) as request,
    ):
        if renewed_token_rejected:
            with pytest.raises(AuthError):
                await client.send(TEST_VIN, Command.LOCK)
            with pytest.raises(AuthError):
                await auth.access_token()
        else:
            assert (await client.send(TEST_VIN, Command.LOCK)).status == CommandStatus.SUBMITTED

    renew.assert_awaited_once()
    assert TEST_VIN not in client._ev_sessions
    expected_methods = ["GET", "GET"] if renewed_token_rejected else ["GET", "GET", "POST"]
    assert [call.args[1] for call in request.await_args_list] == expected_methods
    assert request.await_args_list[0].kwargs["headers"]["authorization"] == "Bearer original-token"
    assert request.await_args_list[1].kwargs["headers"]["authorization"] == "Bearer renewed-token"


async def test_vehicle_capabilities_health_and_single_command() -> None:
    auth = SimpleNamespace(
        access_token=AsyncMock(return_value="fixture-mobile-token"),
        authorized_vins=[TEST_VIN], session=object(),
    )
    details = {"vin": TEST_VIN, "commands": {"vehicleCommands": [
        {"name": "lockDoor", "isEligible": True, "url": "/veh/cmd/v3/lock/{VIN}"},
        {"name": "unlock", "isEligible": False},
        {"name": "start", "isEligible": True, "isPrivSessionRequired": True},
        {"name": "cancelStart", "isEligible": "true"},
        {"name": "evChargeModeRead", "isEligible": True},
        {"name": "alert", "isEligible": True},
        {"name": "connect", "isEligible": True},
    ]}}
    response = AsyncMock(side_effect=[
        {"diagnostics": [{"name": "TIRE_PRESSURE", "status": "GREEN", "diagnosticElements": [
            {"name": "LEFT_FRONT_TIRE_PRESSURE", "uom": "kPa", "value": "235"},
            {"name": "RIGHT_REAR_TIRE_PRESSURE", "uom": "PSI", "value": "35"},
        ]}]},
        details, details, details, {},
    ])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", response):
        client = VehicleClient(auth)
        health = await client.health(TEST_VIN)
        assert health.readings == {"tire_left_front": 235}
        assert health.groups == {"TIRE_PRESSURE": {"status": "GREEN"}}
        assert health.fields["TIRE_PRESSURE/RIGHT_REAR_TIRE_PRESSURE"] == {"value": "35", "uom": "PSI"}
        details_support = await client.capabilities(TEST_VIN)
        assert details_support.advertised["lockDoor"] == "eligible"
        assert details_support.available_commands() == {
            "lockDoor": {"label": "Lock doors", "home_assistant_actions": ["Lock doors"]},
            "evChargeModeRead": {"label": "Read charging mode", "home_assistant_actions": []},
            "alert": {"label": "Sound horn / Flash lights", "home_assistant_actions": ["Sound horn", "Flash lights"]},
            "connect": {"label": "connect", "home_assistant_actions": []},
        }
        support = details_support.controls
        assert support[Command.LOCK] == "eligible"
        assert support[Command.UNLOCK] == "ineligible"
        assert support[Command.START] == "requires additional authorization"
        assert support[Command.STOP] == "eligibility unknown"
        assert support[Command.STOP_CHARGING] == "not advertised"
        with pytest.raises(CloudError, match="GM response unavailable"):
            await client.send(TEST_VIN, Command.UNLOCK)
        receipt = await client.send(TEST_VIN, Command.LOCK)
        assert receipt.status == CommandStatus.SUBMITTED
    assert [call.args[1] for call in response.await_args_list] == ["GET"] * 4 + ["POST"]
    assert response.await_args.args[2] == f"https://na-mobile-api.gm.com/veh/cmd/v3/lock/{TEST_VIN}"
    assert response.await_args.kwargs["json"] == {"lockDoorRequest": {"delay": 0}}
    assert response.await_args.kwargs["headers"]["push-request"] == "allow"


@pytest.mark.parametrize(("command", "name", "link", "level", "temperature", "reason"), [
    (Command.LOCK, "lockDoor", "https://example.invalid/veh/cmd/v3/lock/{VIN}", None, None, "command_route_not_implemented"),
    (Command.LOCK, "lockDoor", "/veh/cmd/v1/lock/{VIN}", None, None, "command_route_not_implemented"),
    (Command.UNLOCK, "unlockDoor", "/veh/cmd/v3/unlock/1GC00000000009999", None, None, "command_route_not_implemented"),
    (Command.SET_LIMIT, "evTargetChargeLevelUpdate", "/veh/ev/v3/setTargetChargeLevel/1GC00000000009999", 85, None,
     "command_route_not_implemented"),
    (Command.SET_LIMIT, "evTargetChargeLevelUpdate", None, 85, None, "command_route_not_implemented"),
    (Command.STOP_CHARGING, "evFastChargeStop", "/veh/ev/v3/stopFastCharge/{VIN}", None, None, "command_not_eligible"),
    (Command.START, "remotePreConditionEvStart", "/veh/cmd/v1/start/{VIN}", None, 22,
     "cabin_temperature_route_not_implemented"),
])
async def test_command_blocks_unimplemented_catalog_routes(command, name, link, level, temperature, reason) -> None:
    auth = SimpleNamespace(access_token=AsyncMock(return_value="fixture-mobile-token"), authorized_vins=[TEST_VIN], session=object())
    client = VehicleClient(auth)
    records = [{"name": name, "url": link, "isEligible": True}]
    if temperature is not None:
        records.append({"name": "start", "url": "/veh/cmd/v3/start/{VIN}", "isEligible": True})
    details = {"vin": TEST_VIN, "commands": {"vehicleCommands": records}}
    with patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value=details)) as request:
        support = await client.capabilities(TEST_VIN)
        assert support.advertised[name] == "eligible"
        if reason == "command_route_not_implemented":
            assert support.controls[command] == ROUTE_NOT_IMPLEMENTED
            assert name in support.unsupported_routes
        with pytest.raises(CloudError) as error:
            await client.send(TEST_VIN, command, level, cabin_temperature_c=temperature)
        assert error.value.reason == reason
    assert [call.args[1] for call in request.await_args_list] == ["GET", "GET"]


@pytest.mark.parametrize(("final_status", "expected"), [
    ("COMPLETED", "completed (GM reported)"),
    ("FAILED", "failed (GM reported)"),
    ("CANCELLED", "canceled (GM reported)"),
    ("PARTIAL_SUCCESS", "partially completed (GM reported)"),
    (CloudError(429, retry_after=120), "status unavailable (GM HTTP 429)"),
    (None, "timed out, completion unconfirmed"),
])
async def test_disconnected_push_uses_bounded_command_fallback(hass: HomeAssistant, final_status, expected: str) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title=EQUINOX.name, minor_version=CONFIG_ENTRY_MINOR_VERSION,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model, "device_id": "fixture", "is_electric": True},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    existing_status = registry.async_get_or_create(
        "sensor", DOMAIN, f"{TEST_VIN}_command_result", config_entry=entry,
        suggested_object_id="existing_last_remote_command",
    )
    assert existing_status.entity_category is None
    store = SimpleNamespace(async_load=AsyncMock(return_value={"refresh_token": "fixture", "subject": "fixture"}))
    status_url = f"https://{GM_HOST}/veh/cmd/v3/status/fixture-request"
    pending = {"status": "PENDING", "requestId": "fixture-request", "url": status_url}
    requested_status = asyncio.Event()
    release_status = asyncio.Event()
    status_checks = 0

    async def gm_response(_session, method, url, _host, **kwargs):
        nonlocal status_checks
        if method == "POST":
            if final_status == "COMPLETED":
                kwargs["response_metadata"].location = status_url
                return {"status": "PENDING", "requestId": "fixture-request"}
            return pending
        if url != status_url:
            return {"vin": TEST_VIN, "commands": {"vehicleCommands": [{"name": "lockDoor", "isEligible": True}]}}
        status_checks += 1
        requested_status.set()
        await release_status.wait()
        if status_checks == 1:
            return pending
        if isinstance(final_status, CloudError):
            raise final_status
        if final_status is None:
            await asyncio.Event().wait()
        return {"commandResponse": {"requestId": "fixture-request", "status": final_status}}

    with (
        patch("custom_components.chevy_on_demand.token_store", return_value=store),
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_INTERVAL", 0),
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_TIMEOUT", 0.25),
        patch.object(GMAuth, "access_token", AsyncMock(return_value="fixture-token")),
        patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(side_effect=gm_response)) as request,
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        coordinator.client.auth.authorized_vins = [TEST_VIN]
        coordinator.async_set_updated_data(Snapshot(capability=ControlSupport({Command.LOCK: "eligible"})))
        await hass.async_block_till_done()
        request.assert_not_awaited()

        button = registry.async_get_entity_id("button", DOMAIN, f"{TEST_VIN}_command_lock")
        sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{TEST_VIN}_command_result")
        assert sensor == existing_status.entity_id
        assert registry.async_get(sensor).entity_category == EntityCategory.DIAGNOSTIC
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
        await asyncio.wait_for(requested_status.wait(), timeout=1)
        assert hass.states.get(sensor).state == "Lock doors: in progress"
        release_status.set()
        await asyncio.wait_for(coordinator.commands.monitor, timeout=1)
        assert hass.states.get(sensor).state == f"Lock doors: {expected}"
        assert coordinator.update_interval is None
        if isinstance(final_status, CloudError):
            with pytest.raises(HomeAssistantError, match="cooldown"):
                await coordinator.async_read_now()

        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert [call.args[1] for call in request.await_args_list] == ["GET", "POST", "GET", "GET"]
        assert [call.args[2] for call in request.await_args_list[2:]] == [status_url, status_url]
        assert all(call.kwargs["headers"]["push-request"] == "allow" for call in request.await_args_list[1:])


@pytest.mark.parametrize(("body_link", "header_link", "expected_path", "rejected"), [
    (None, None, None, False),
    ("https://example.invalid/status", None, None, True),
    (f"https://{GM_HOST}:443/veh/cmd/v3/status/abc", None, "/veh/cmd/v3/status/abc", False),
    (None, "../status/abc", "/veh/cmd/v3/status/abc", False),
    (None, f"http://{GM_HOST}/veh/cmd/v3/status/abc", None, True),
])
async def test_command_status_link_formats(body_link, header_link, expected_path, rejected: bool) -> None:
    receipt = CommandReceipt.from_response(
        {"status": "IN_PROGRESS", "requestId": "abc", "url": body_link},
        command_url=f"https://{GM_HOST}/veh/cmd/v3/lock/{TEST_VIN}", location=header_link,
    )
    assert receipt.status == CommandStatus.IN_PROGRESS
    assert receipt.status_url == (f"https://{GM_HOST}{expected_path}" if expected_path else None)
    assert receipt.status_url_rejected == rejected


async def test_status_link_header_is_captured_on_accepted_command() -> None:
    async def body(_chunk_size):
        yield b'{"status":"IN_PROGRESS","requestId":"abc"}'

    @asynccontextmanager
    async def response(*_args, **_kwargs):
        yield SimpleNamespace(
            status=202, headers={"Location": "/veh/cmd/v3/status/abc"},
            content=SimpleNamespace(iter_chunked=body),
        )

    metadata = ResponseMetadata()
    result = await request_json(
        SimpleNamespace(request=response), "POST", f"https://{GM_HOST}/veh/cmd/v3/lock/{TEST_VIN}", GM_HOST,
        response_metadata=metadata,
    )
    assert result["status"] == "IN_PROGRESS"
    assert metadata.location == "/veh/cmd/v3/status/abc"


async def test_command_tracking_rejects_untrusted_url_and_mismatched_request() -> None:
    auth = SimpleNamespace(
        access_token=AsyncMock(return_value="fixture-token"), authorized_vins=[TEST_VIN], session=object(),
    )
    client = VehicleClient(auth)
    pending = {"status": "IN_PROGRESS", "requestId": "fixture-request"}
    with patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value={
        "status": "SUCCESS", "requestId": "different-request",
    })) as request:
        untrusted = CommandReceipt.from_response({**pending, "url": "https://example.invalid/status"})
        assert untrusted.status_url is None
        assert await client.command_status(TEST_VIN, untrusted) == CommandPoll(CommandStatus.SUBMITTED)
        request.assert_not_awaited()

        receipt = CommandReceipt.from_response({**pending, "url": "/veh/cmd/v3/status/fixture-request"})
        assert await client.command_status(TEST_VIN, receipt) == CommandPoll(CommandStatus.SUBMITTED)
        request.assert_awaited_once()


@pytest.mark.parametrize(("error", "summary"), [
    (CloudError(400, stage="gm_token_exchange", oauth_error="invalid_scope"), "GM vehicle session exchange returned HTTP 400 (invalid_scope)"),
    (CloudError(400, stage="discovery"), "GM garage request returned HTTP 400"),
])
async def test_discovery_error_preserves_request_stage(hass: HomeAssistant, error: CloudError, summary: str) -> None:
    async def authorize(auth, attempt, redirect):
        auth.subject = "test-only"

    with (
        patch.object(GMAuth, "metadata", AsyncMock(return_value={
            "authorization_endpoint": "https://example.invalid/authorize",
        })),
        patch.object(GMAuth, "authorize", authorize),
        patch.object(VehicleClient, "vehicles", AsyncMock(side_effect=error)),
    ):
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"redirect": "fixture-callback"})
        assert result["step_id"] == "retry"
        assert result["description_placeholders"]["status"] == summary


async def test_0530_saved_entry_keeps_named_sensor_device_and_existing_button_target(hass):
    """Start with preexisting HA registry entries and the 0.5.30 disk layout."""
    from custom_components.chevy_on_demand.storage import token_store

    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=account_key("fixture"), title="Garage EV", minor_version=4,
        data={"vin": TEST_VIN, "make": EQUINOX.make, "model": EQUINOX.model,
              "device_id": "existing-device", "is_electric": True},
        options={"push_enabled": False, CONF_POLL_INTERVAL: 1440, "distance_unit": "mi"},
    )
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, TEST_VIN)}, name="Garage EV",
    )
    registry = er.async_get(hass)
    existing = [
        registry.async_get_or_create(
            platform, DOMAIN, f"{TEST_VIN}_{key}", config_entry=entry, device_id=device.id,
            suggested_object_id=f"garage_existing_{key}",
        )
        for platform, key in (("sensor", "battery"), ("button", "manual_refresh"))
    ]
    await token_store(hass, entry.unique_id).async_save({"subject": "fixture", "refresh_token": "fixture"})
    snapshot = Snapshot()
    snapshot.metrics = Metrics.from_record({"soc": 54, "ts": DIAGNOSTIC_TIME})
    snapshot.fetched_at["charging"] = DIAGNOSTIC_TIME
    await snapshot_store(hass, entry.entry_id).async_save(snapshot.as_cache())
    with (
        patch.object(GMAuth, "access_token", AsyncMock(return_value="fixture")),
        patch.object(VehicleClient, "vehicles", AsyncMock()) as discover,
        patch.object(VehicleClient, "metrics", AsyncMock(return_value=Metrics.from_record({"soc": 67}))) as read,
        patch.object(VehicleClient, "health", AsyncMock(return_value=VehicleHealth())),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport())),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        discover.assert_not_awaited()
        read.assert_not_awaited()
        assert float(hass.states.get(existing[0].entity_id).state) == 54
        assert entry.runtime_data.update_interval == timedelta(days=1)
        assert entry.options["distance_unit"] == "mi"
        for original in existing:
            row = registry.async_get(original.entity_id)
            assert (row.id, row.device_id, row.unique_id) == (original.id, device.id, original.unique_id)
        await hass.services.async_call("button", "press", {"entity_id": existing[1].entity_id}, blocking=True)
        read.assert_awaited_once_with(TEST_VIN)
        assert float(hass.states.get(existing[0].entity_id).state) == 67
        await hass.config_entries.async_remove(entry.entry_id)


@pytest.mark.parametrize("endpoint", ["health", "metrics"])
async def test_misrouted_vehicle_read_is_rejected(endpoint):
    other = "1GC00000000005678"
    auth = SimpleNamespace(
        session=object(), device_id="fixture-device", access_token=AsyncMock(return_value="fixture"),
        authorized_vins=[TEST_VIN, other],
    )
    client = VehicleClient(auth)
    response = {"diagnostics": [], "vin": other} if endpoint == "health" else {
        "results": [{"vin": other, "vehicleId": "fixture-car", "soc": 75}],
    }
    session = SimpleNamespace(vehicle_id="fixture-car", token="fixture", architecture="unknown", sid="fixture")
    with (
        patch.object(client, "_ev_session", AsyncMock(return_value=session)),
        patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value=response)),
        pytest.raises(CloudError) as error,
    ):
        await getattr(client, endpoint)(TEST_VIN)
    assert error.value.reason == "unexpected_vehicle"
