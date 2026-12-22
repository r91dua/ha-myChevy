"""Chevrolet On Demand registration, reconnection and delivery without external calls."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza
from homeassistant import config_entries
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.chevy_on_demand import (
    CONFIG_ENTRY_MINOR_VERSION, DOMAIN, google_receiver, push, push_api, token_store,
)
from custom_components.chevy_on_demand.gm_auth import GMAuth
from custom_components.chevy_on_demand.http import CloudError
from custom_components.chevy_on_demand.storage import account_key
from custom_components.chevy_on_demand.telemetry import VehicleHealth
from custom_components.chevy_on_demand.vehicle import ControlSupport, Metrics, Vehicle, VehicleClient

pytestmark = [pytest.mark.usefixtures("enable_custom_integrations"), pytest.mark.asyncio]
VIN = "1GC00000000001234"
CAR = Vehicle(VIN, "2025 Chevrolet Equinox EV", "Chevrolet", "Equinox EV", True)
RECEIVER = {"gcm": {"app_id": "fixture"}, "token": "private-destination", "keys": {"secret": "private-secret"}}
ABSENT = push_api.Preferences(False, None)
PRESENT = push_api.Preferences(True, True)


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """No adapters used."""


@contextmanager
def network():
    clients = asyncio.Queue()

    async def listen(client):
        clients.put_nowait(client)
        await asyncio.Event().wait()

    async def authorize(auth, attempt, redirect):
        auth.subject = "test-only"
        auth.refresh_token = "fixture-refresh-token"

    with (
        patch.object(GMAuth, "metadata", AsyncMock(return_value={"authorization_endpoint": "https://example.invalid"})),
        patch.object(GMAuth, "authorize", authorize),
        patch.object(GMAuth, "access_token", AsyncMock(return_value="fixture")),
        patch.object(VehicleClient, "vehicles", AsyncMock(return_value=[CAR])),
        patch.object(VehicleClient, "metrics", AsyncMock(return_value=Metrics.from_record({"soc": 65}))) as reads,
        patch.object(VehicleClient, "health", AsyncMock(return_value=VehicleHealth())),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport())),
        patch.object(VehicleClient, "send", AsyncMock()) as commands,
        patch.object(push.Notifications, "lookup", AsyncMock(side_effect=[ABSENT, PRESENT, PRESENT])) as lookup,
        patch.object(push.Notifications, "register", AsyncMock()) as register,
        patch.object(push.Notifications, "unregister", AsyncMock()) as unregister,
        patch.object(push, "google_receiver", AsyncMock(return_value=RECEIVER)) as google,
        patch.object(push.ChevroletPushClient, "_listen", listen),
        patch.object(push.ChevroletPushClient, "is_started", return_value=True),
    ):
        yield SimpleNamespace(clients=clients, google=google, register=register, unregister=unregister,
                              lookup=lookup, reads=reads, commands=commands)
        commands.assert_not_awaited()


async def login(hass):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    form = await hass.config_entries.flow.async_configure(flow["flow_id"], {"redirect": "fixture"})
    assert form["step_id"] == "vehicle"
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {"vin": VIN})
    await hass.async_block_till_done()
    return result["result"]


async def test_automatic_after_login_and_reauth(hass):
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        device = entry.data["device_id"]
        assert entry.options[push.CONF_PUSH] and entry.options[push.CONF_READ]
        session = await token_store(hass, entry.unique_id).async_load()
        assert session == {"subject": "test-only", "refresh_token": "fixture-refresh-token"}
        assert "fixture-refresh-token" not in str((entry.data, entry.options, hass.states.async_all()))
        assert net.lookup.await_count == 2
        net.google.assert_awaited_once()
        net.register.assert_awaited_once_with("private-destination")
        stored = await push.push_store(hass, entry).async_load()
        assert stored["registered"] and stored["device"] == device
        sensor = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{VIN}_push_connection")
        assert hass.states.is_state(sensor, "on")
        assert hass.states.get(sensor).attributes["charging_alerts"] is True
        net.reads.assert_awaited_once_with(VIN)
        for ident, vin in (("a", ""), ("b", VIN[:-1] + "5"), ("c", VIN), ("c", VIN), ("d", VIN)):
            listener.callback({"data": {"vin": vin, "notificationType": "aborted", "text": "private-text"}}, ident, None)
            await hass.async_block_till_done()
        assert len(events) == 4
        assert events[2].data["kind"] == "charging_hint"
        assert net.reads.await_count == 2
        for value in ("private-secret", "private-text", "private-destination"):
            assert value not in str((events, entry.options, entry.data, hass.states.get(sensor)))
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert not listener.do_listen
        await asyncio.wait_for(net.clients.get(), 2)
        assert net.lookup.await_count == 2
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
            data=dict(entry.data),
        )
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"redirect": "fixture"})
        assert result["reason"] == "reauth_successful"
        await hass.async_block_till_done()
        await asyncio.wait_for(net.clients.get(), 2)
        assert net.lookup.await_count == 3
        assert entry.data["device_id"] == device
        net.google.assert_awaited_once()
        net.register.assert_awaited_once()
        await hass.config_entries.async_remove(entry.entry_id)
        net.unregister.assert_awaited_once()
        assert await token_store(hass, entry.unique_id).async_load() is None
        assert await push.push_store(hass, entry).async_load() is None


async def test_unreadable_delivery_does_not_disconnect_or_refresh(hass, caplog):
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        registry = er.async_get(hass)
        sensor = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{VIN}_push_connection")
        history = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")
        bad = DataMessageStanza(persistent_id="private-bad-id", raw_data=b"private-payload")
        bad.app_data.add(key="crypto-key", value="dh=private-invalid!")
        bad.app_data.add(key="encryption", value="salt=AA")
        listener._handle_data_message(bad)
        await hass.async_block_till_done()
        status = hass.states.get(sensor)
        assert status.state == "on" and status.attributes["registration"] == "registered"
        assert status.attributes["discarded_messages"] == 1
        assert status.attributes["last_discard_stage"] == "metadata"
        assert status.attributes["last_discarded_at"]
        assert status.attributes["messages"] == 0 and hass.states.get(history).state == "0"
        assert not events
        net.reads.assert_awaited_once_with(VIN)
        for private in ("private-bad-id", "private-payload", "private-invalid"):
            assert private not in str((status, hass.states.get(history), caplog.text))

        # The next good alert still follows the usual VIN, cooldown and history rules.
        listener.callback({"vin": VIN, "notificationType": "completed"}, "next", None)
        await hass.async_block_till_done()
        assert hass.states.is_state(sensor, "on")
        assert hass.states.get(sensor).attributes["messages"] == 1
        assert hass.states.get(history).state == "1" and len(events) == 1
        assert net.reads.await_count == 2
        net.register.assert_awaited_once()
        assert net.clients.empty()
        await hass.config_entries.async_unload(entry.entry_id)


async def test_failed_gm_registration_reuses_receiver(hass, caplog):
    with network() as net:
        net.lookup.side_effect = [ABSENT, ABSENT, PRESENT]
        net.register.side_effect = [ValueError("private-secret"), None]
        entry = await login(hass)
        await asyncio.wait_for(asyncio.shield(entry.runtime_data.push.task), 2)
        assert entry.runtime_data.push.attributes["registration"] == "registering_gm_failed"
        assert entry.runtime_data.data.metrics is not None
        # The test plugin dumps the mock Store to its own logger. HA logs only its path.
        assert all("private-secret" not in r.getMessage() for r in caplog.records
                   if r.name != "pytest_homeassistant_custom_component.common")
        assert not (await push.push_store(hass, entry).async_load())["registered"]
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        net.google.assert_awaited_once()
        assert net.register.await_count == 2
        assert net.register.await_args_list[0] == net.register.await_args_list[1]
        await hass.config_entries.async_unload(entry.entry_id)


async def test_settings_and_legacy_import(hass):
    with network() as net, patch.object(push, "load_receiver", return_value=(push.digest(VIN), {"gcm": {}, "keys": {}})):
        net.lookup.side_effect = [PRESENT]
        entry = MockConfigEntry(
            domain=DOMAIN, unique_id=account_key("fixture"), title="Test", minor_version=CONFIG_ENTRY_MINOR_VERSION,
            data={"vin": VIN, "device_id": str(uuid4()), "model": "EV", "make": "Chevrolet"},
        )
        entry.add_to_hass(hass)
        await token_store(hass, entry.unique_id).async_save({"subject": "fixture", "refresh_token": "test"})
        assert await hass.config_entries.async_setup(entry.entry_id)
        net.lookup.assert_not_awaited()
        for enable in (True, False, True):
            form = await hass.config_entries.options.async_init(entry.entry_id)
            await hass.config_entries.options.async_configure(form["flow_id"], {push.CONF_PUSH: enable})
            await hass.async_block_till_done()
            if enable:
                await asyncio.wait_for(net.clients.get(), 2)
            assert entry.runtime_data.push.connected == enable
        net.google.assert_not_awaited()
        net.register.assert_not_awaited()
        net.lookup.assert_awaited_once()
        await hass.config_entries.async_unload(entry.entry_id)


async def test_scoped_device_requests():
    device = str(uuid4())
    auth = SimpleNamespace(device_id=device, session=object(), notification_identity=AsyncMock(
        return_value=("profile", "fixture@example.invalid")))
    client = VehicleClient(auth)
    client._vehicle_token = AsyncMock(return_value="fixture-bearer")
    api = push_api.Notifications(client, VIN)
    contact = {"address": device, "customerIssName": "Home Assistant", "receiveNotfn": True}
    response = {"notificationTypes": [{"code": "CHARGING", "contactMechanisms": [
        {"category": "MYBRAND_MOBILE_APP", "contactMechanismDetails": [contact]}]}]}
    with patch.object(push_api, "request_json", AsyncMock(return_value=response)) as request:
        assert await api.lookup() == PRESENT
        await api.register("fixture-destination")
        body = request.await_args.kwargs["json"]
        assert body["pushNotificationId"] == "fixture-destination"
        assert body["deviceId"] == device and body["pushNotificationProvider"] == "FCM"
        assert body["appId"].endswith(".ownership.owner")
        await api.unregister()
        assert request.await_args.args[2] == f"{push_api.BASE}/unregister/{device}"
        contact["customerIssName"] = "iPhone"
        with pytest.raises(CloudError):
            await api.unregister()
        assert request.await_args.args[1] == "GET"


async def test_google_retry_limit_and_permission_stop():
    trace = google_receiver.registration_trace()
    before, = trace.on_request_start
    after, = trace.on_request_end
    redirect, = trace.on_request_redirect
    request = SimpleNamespace(method="POST", url=google_receiver.GCM_REGISTER_URL)
    reply = SimpleNamespace(status=200, headers={}, text=AsyncMock(return_value="Error=PHONE_REGISTRATION_ERROR"))
    result = SimpleNamespace(url=request.url, response=reply)
    with patch.object(google_receiver.asyncio, "sleep", AsyncMock()) as delay:
        for _ in range(4):
            await before(None, None, request)
            await after(None, None, result)
        with pytest.raises(CloudError):
            await before(None, None, request)
        assert [c.args[0] for c in delay.await_args_list] == [1, 3, 7]
        with pytest.raises(CloudError):
            await redirect(None, None, request)
    for status, headers in [(403, {}), (429, {}), (200, {"Retry-After": "10"})]:
        trace = google_receiver.registration_trace()
        before, = trace.on_request_start
        after, = trace.on_request_end
        reply.status, reply.headers = status, headers
        await before(None, None, request)
        with pytest.raises(CloudError):
            await after(None, None, result)
        with pytest.raises(CloudError):
            await before(None, None, request)


async def test_google_receiver_uses_one_checkin():
    with (
        patch.object(google_receiver.FcmRegister, "gcm_check_in", AsyncMock(return_value={"test": True})) as checkin,
        patch.object(google_receiver.FcmRegister, "gcm_register", AsyncMock(return_value={
            "app_id": "fixture", "android_id": "1", "security_token": "test",
        })) as register,
        patch.object(google_receiver.FcmRegister, "fcm_install", AsyncMock(return_value={"test": True})),
        patch.object(google_receiver.FcmRegister, "fcm_register", AsyncMock(return_value={"token": "destination"})),
    ):
        credentials = await google_receiver.google_receiver()
        assert credentials["token"] == "destination"
        checkin.assert_awaited_once_with()
        register.assert_awaited_once_with({"test": True}, retries=4)


async def test_missing_gm_registration_repaired_without_replacing_google_receiver(hass):
    with network() as net:
        net.lookup.side_effect = [ABSENT, PRESENT, ABSENT, PRESENT]
        entry = await login(hass)
        await asyncio.wait_for(net.clients.get(), 2)
        hass.config_entries.async_update_entry(entry, data={**entry.data, push.VERIFY_PUSH: True})
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        assert net.register.await_count == 2
        net.google.assert_awaited_once()
        assert net.register.await_args_list[0] == net.register.await_args_list[1]
        await hass.config_entries.async_unload(entry.entry_id)


async def test_notification_history_limit_persistence_privacy_and_cleanup(hass):
    from custom_components.chevy_on_demand.notification_history import history_store

    with network() as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")
        assert hass.states.get(entity).state == "0"
        assert er.async_get(hass).async_get(entity).entity_category.value == "diagnostic"
        for index in range(53):
            code = "general.info" if index == 3 else "general.news"
            listener.callback({"data": {"notificationType": code, "vin": VIN, "text": "raw-private"}},
                              f"secret-id-{index}", None)
        listener.callback({"data": {"notificationType": "completed", "vin": VIN}}, "secret-id-52", None)
        await hass.async_block_till_done()
        state = hass.states.get(entity)
        assert state.state == "50"
        rows = state.attributes["notifications"]
        assert len(rows) == 50
        assert rows[-1]["alert_type"] == "general.info"
        assert rows[0]["alert_type"] == "general.news"
        assert all(row["vehicle_match"] == "matched" and not row["refresh_triggered"] for row in rows)
        assert all(a["received_at"] >= b["received_at"] for a, b in zip(rows, rows[1:]))
        assert "fingerprint" not in str(rows)
        assert await hass.config_entries.async_reload(entry.entry_id)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        stored = await history_store(hass, entry).async_load()
        assert len(stored["records"]) == 50
        for private in (VIN, "raw-private", "secret-id-", "private-destination"):
            assert private not in str((stored, rows))
        listener.callback({"notificationType": "completed", "vin": VIN}, "secret-id-52", None)
        assert hass.states.get(entity).attributes["notifications"] == rows
        assert hass.states.get(entity).state == "50"
        net.reads.assert_awaited_once_with(VIN)
        listener.callback({"notificationType": "completed", "vin": VIN}, "another", None)
        await hass.async_block_till_done()
        updated = hass.states.get(entity).attributes["notifications"]
        assert updated[0]["refresh_triggered"] and updated[0]["refresh_result"] == "completed"
        assert updated[1:] == rows[:-1]
        assert rows[0]["alert_type"] == "general.news"
        await hass.config_entries.async_remove(entry.entry_id)
        assert await history_store(hass, entry).async_load() is None


@pytest.mark.parametrize("outcome", ["partial", "failed", "completed"])
async def test_notification_history_tracks_originating_refresh(hass, outcome):
    from homeassistant.exceptions import HomeAssistantError
    with network() as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")
        gate = asyncio.Event()

        async def simulate():
            await gate.wait()
            if outcome == "failed":
                raise HomeAssistantError("private error text")
            return outcome.title()

        with patch.object(entry.runtime_data, "async_read_now", simulate):
            for i, vin in enumerate((VIN, VIN, VIN[:-1] + "5", "")):
                listener.callback({"vin": vin, "notificationType": "charging.started"}, str(i), None)
            before = hass.states.get(entity).attributes["notifications"]
            assert [r["refresh_result"] for r in before] == [
                "unidentified_vehicle", "different_vehicle", "cooldown", "pending",
            ]
            gate.set()
            await hass.async_block_till_done()
        after = hass.states.get(entity).attributes["notifications"]
        assert after[-1]["refresh_result"] == outcome and after[-1]["refresh_triggered"]
        assert after[:-1] == before[:-1]
        assert before[-1]["refresh_result"] == "pending"
        assert "private error text" not in str(after)
        await hass.config_entries.async_unload(entry.entry_id)


async def test_history_restore_validates_and_handles_interrupted_reads(hass):
    from custom_components.chevy_on_demand.notification_history import NotificationHistory
    entry = SimpleNamespace(entry_id="demo")
    history = NotificationHistory(hass, entry, "test")
    row = dict(received_at="2026-12-22T16:30:00+00:00", alert_type="charging.started",
               kind="charging_hint", vehicle_match="matched", refresh_result="pending")
    await history.store.async_save({"vehicle": "test", "records": [
        None, {"raw": "private"}, {**row, "alert_type": "private"}, {**row, "received_at": "unknown"}, row,
    ]})
    await history.async_load()
    assert len(history.records) == 1 and history.records[0].refresh_result == "interrupted"
    other = NotificationHistory(hass, entry, "different")
    await other.async_load()
    assert not other.records
