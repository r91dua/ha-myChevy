"""Chevrolet On Demand registration, reconnection and delivery without external calls."""

import asyncio
import json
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
from custom_components.chevy_on_demand.payload import (
    CONF_SAVE_PAYLOADS, MAX_BYTES, MAX_ENCODED_CHARS, MAX_RESULTS_BYTES,
    REDACTED, TRUNCATED, captured_payload,
)
from custom_components.chevy_on_demand.storage import account_key, history_store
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


async def login(hass, **options):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    form = await hass.config_entries.flow.async_configure(flow["flow_id"], {"redirect": "fixture"})
    assert form["step_id"] == "vehicle"
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {"vin": VIN, **options})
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


async def set_capture(hass, entry, enabled):
    form = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(form["flow_id"], {CONF_SAVE_PAYLOADS: enabled})
    await hass.async_block_till_done()
    assert entry.options[CONF_SAVE_PAYLOADS] is enabled


async def test_payload_opt_in_reload_and_opt_out(hass, caplog):
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass)
        assert entry.options[CONF_SAVE_PAYLOADS] is False
        listener = await asyncio.wait_for(net.clients.get(), 2)
        entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")

        def attributes():
            return hass.states.get(entity).attributes

        source = {"data": {"type": "EV_COMMAND_RESPONSE", "vin": VIN, "requestId": "private-request",
                           "token": "private-token", "results": '[{"status":"SUCCESS","soc":74,"odo":12000.5}]'},
                  "notification": {"body": "private-body", "title": "private-title"}}
        listener.callback(source, "first", None)
        assert not attributes()["payload_capture_enabled"]
        assert "payload" not in attributes()["notifications"][0]
        await set_capture(hass, entry, True)
        assert attributes()["payload_capture_enabled"]
        assert entry.runtime_data.push.connected and net.clients.empty()
        listener.callback(source, "second", None)
        listener.callback(source, "second", None)
        newest, original = attributes()["notifications"]
        assert "payload" not in original
        assert newest["payload"] == {
            "data": {"type": "EV_COMMAND_RESPONSE", "vin": REDACTED, "requestId": REDACTED,
                     "token": REDACTED, "results": [{"status": "SUCCESS", "soc": 74, "odo": 12000.5}]},
            "notification": {"body": REDACTED, "title": REDACTED},
        }
        assert source["data"]["vin"] == VIN
        assert len(events) == 2 and all("payload" not in event.data for event in events)
        assert await hass.config_entries.async_reload(entry.entry_id)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        assert attributes()["notifications"] == [newest, original]
        stored = await history_store(hass, entry).async_load()
        assert stored["records"][0]["payload"] == newest["payload"]
        assert "payload" not in stored["records"][1]
        for private in (VIN, "private-request", "private-token", "private-body", "private-title"):
            assert private not in str((stored, attributes(), events))
            assert private not in str([r.getMessage() for r in caplog.records
                                       if r.name.startswith("custom_components.chevy_on_demand")])

        # Turn capture off with a history write still queued.
        listener.callback(source, "third", None)
        await set_capture(hass, entry, False)
        assert not attributes()["payload_capture_enabled"]
        assert len(attributes()["notifications"]) == 3
        assert all("payload" not in row for row in attributes()["notifications"])
        stored = await history_store(hass, entry).async_load()
        assert all("payload" not in row for row in stored["records"])
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        await set_capture(hass, entry, True)
        assert all("payload" not in row for row in attributes()["notifications"])
        net.register.assert_awaited_once()
        net.reads.assert_awaited_once_with(VIN)
        await hass.config_entries.async_remove(entry.entry_id)
        assert await history_store(hass, entry).async_load() is None


async def test_silent_ev_response_history_and_reload(hass):
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass, save_notification_payloads=True)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")
        data = {"eventCode": "EV_COMMAND_RESPONSE", "serviceCode": "SILENT_PUSH",
                "moreInfo": "true", "vin": VIN, "messageId": "private-message"}
        listener.callback({"data": dict(data, silentContent='{"bad":')}, "bad", None)
        result = {"soc": 71, "cstate": "ACTIVE", "cplug": "connected", "ravg": 248.512347, "tcl": 80,
                  "vehicleId": "sample-car", "lat": 12.345, "lng": 67.89, "origin": "TEST",
                  "utc": "2026-01-01T00:00:00Z", "temp": -11.7, "odo": 12000, "lifecons": 25.07,
                  "extraMetrics": {"bprecond": "inactive", "cmodeRate": 1, "cschedule": [{"start": "07:00"}]}}
        response = {"ref": "private-ref", "success": True, "results": [result, {"extra": None}]}
        encoded = json.dumps(json.dumps(response))
        source = {"priority": "high", "data": dict(data, silentContent=encoded), "from": "private-sender"}
        listener.callback(source, "good", None)
        newest, prior = hass.states.get(entity).attributes["notifications"]
        assert prior["payload"]["data"]["silentContent"] == REDACTED
        assert newest["kind"] == "command_response" and newest["vehicle_match"] == "matched"
        assert newest["refresh_result"] == "not_applicable" and not newest["refresh_triggered"]
        expected = dict(response, ref=REDACTED)
        assert newest["payload"] == {
            "priority": "high", "from": REDACTED,
            "data": dict(data, vin=REDACTED, messageId=REDACTED, silentContent=expected),
        }
        assert source["data"]["silentContent"] == encoded
        assert len(events) == 2 and all("payload" not in event.data for event in events)
        assert entry.runtime_data.push.connected
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        assert hass.states.get(entity).attributes["notifications"] == [newest, prior]
        stored = await history_store(hass, entry).async_load()
        assert stored["records"][0]["payload"] == newest["payload"]
        assert "private-" not in str(stored) and VIN not in str(stored)
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize("layers", [0, 1, 2])
async def test_silent_failure_and_private_fields(layers):
    body = {"success": False, "error": 408, "message": "locked", "ref": "success",
            "clientRequestId": "accepted", "command": "getVehicleChargingMetrics"}
    encoded = body
    for _ in range(layers):
        encoded = json.dumps(encoded)
    result = captured_payload({"silentContent": encoded, "moreInfo": False, "priority": "normal"})
    assert result == {"silentContent": dict(body, message=REDACTED, ref=REDACTED, clientRequestId=REDACTED),
                      "moreInfo": False, "priority": "normal"}
    assert result == captured_payload(result)


async def test_silent_content_limits():
    for raw in (json.dumps(json.dumps(json.dumps({"success": True}))), "private-text",
                json.dumps("private-text"), "true", None, "{" * 2000):
        src = {"silentContent": raw, "priority": "private-text", "serviceCode": "private-text"}
        assert captured_payload(src) == dict.fromkeys(src, REDACTED)
    assert captured_payload({"silentContent": "x" * (MAX_ENCODED_CHARS + 1)}) == {"silentContent": TRUNCATED}
    extra = {"extra" * 9 + chr(65 + n) + suffix: "private-text" for n in range(26) for suffix in "abc"}
    raw = {"results": [dict(extra, soc=72, cstate="charging")], "success": True}
    src = {"data": {"silentContent": json.dumps(raw), "moreInfo": "true",
                    "serviceCode": "SILENT_PUSH", "eventCode": "EV_COMMAND_RESPONSE"}}
    result = captured_payload(src)
    assert MAX_BYTES < len(json.dumps(result, separators=(",", ":"))) <= MAX_BYTES + MAX_RESULTS_BYTES
    assert result["data"]["serviceCode"] == "SILENT_PUSH" and result["data"]["moreInfo"] == "true"
    content = result["data"]["silentContent"]
    assert content == raw
    assert result == captured_payload(result)


@pytest.mark.parametrize("kind", ["general.info", "charging.started", "unknown"])
async def test_full_results_for_all_notification_types(hass, kind, caplog):
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass, save_notification_payloads=True, read_on_charge=False)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        results = {"vehicleId": "sample-id", "note": "sample text", "unfamiliar-2": [0, False, None]}
        data = {"notificationType": kind, "results": results, "lat": 12.345, "vin": VIN}
        listener.callback({"data": data}, "sample", None)
        row = entry.runtime_data.push.history.records[0].public()
        captured = row["payload"]["data"]
        assert captured["results"] == results
        assert captured["lat"] == captured["vin"] == REDACTED
        results["unfamiliar-2"].clear()
        assert captured["results"]["unfamiliar-2"] == [0, False, None]
        assert len(events) == 1 and "sample-id" not in str(events[0].data)
        assert "sample-id" not in str([r.getMessage() for r in caplog.records
                                       if r.name.startswith("custom_components.chevy_on_demand")])
        await set_capture(hass, entry, False)
        stored = await history_store(hass, entry).async_load()
        assert "payload" not in stored["records"][0]
        net.reads.assert_awaited_once_with(VIN)


async def test_results_are_bounded_separately_from_the_envelope():
    extra = {"a" * 45 + chr(65 + n) + suffix: "hidden" for n in range(26) for suffix in "ab"}
    result = captured_payload(dict(extra, results=[{"raw field": "preserved"}]))
    assert result["results"] == [{"raw field": "preserved"}]
    assert TRUNCATED in str(result) and "hidden" not in str(result)
    source = {"results": "text result", "data": {"results": ["x" * MAX_RESULTS_BYTES]},
              "requestResults": "private-text", "res.ults": "private-text"}
    assert captured_payload(source) == {"results": "text result", "data": {"results": TRUNCATED},
                                        "requestResults": REDACTED, "res.ults": REDACTED}
    assert captured_payload({"results": [REDACTED]}) == {"results": [REDACTED]}
    assert captured_payload({"results": [{"invalid": 10**100}], "success": True}) == {
        "results": TRUNCATED, "success": True,
    }


async def test_nested_results_keep_original_keys_and_values_on_restore():
    results = [{"id": "sample", "message": "test detail", "ref": "example-ref",
                "entries": [{"field #1": "α", "loc": {"gps": [0.001, -0.123456789]}}] * 150}]
    body = {"success": True, "results": results}
    encoded = json.dumps(json.dumps(body))
    assert len(encoded) > 8192
    source = {"data": {"silentContent": encoded, "ref": "sample-request"}, "results": {"other": 22}}
    captured = captured_payload(source)
    assert captured == {"data": {"silentContent": body, "ref": REDACTED}, "results": {"other": 22}}
    assert captured_payload(json.loads(json.dumps(captured))) == captured


async def test_capture_on_initial_setup_and_eviction(hass):
    with network() as net:
        entry = await login(hass, save_notification_payloads=True)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        for i in range(51):
            listener.callback({"data": {"soc": i}}, f"msg-{i}", None)
        await hass.config_entries.async_unload(entry.entry_id)
        stored = await history_store(hass, entry).async_load()
        assert [row["payload"]["data"]["soc"] for row in stored["records"]] == list(range(50, 0, -1))


@pytest.mark.parametrize("enabled", [True, False])
async def test_restore_scrubs_existing_payloads(hass, enabled):
    from custom_components.chevy_on_demand.notification_history import NotificationHistory
    entry = SimpleNamespace(entry_id="demo")
    history = NotificationHistory(hass, entry, "test", save_payloads=enabled)
    row = dict(received_at="2026-12-22T16:30:00+00:00", alert_type=None,
               kind="command_response", vehicle_match="matched", refresh_result="not_applicable",
               payload={"access_token": "private-data", "soc": 41})
    await history.store.async_save({"vehicle": "test", "records": [row]})
    await history.async_load()
    public = history.records[0].public()
    stored = await history.store.async_load()
    assert "private-data" not in str((public, stored))
    assert ("payload" in public) is enabled
    assert ("payload" in stored["records"][0]) is enabled
    if enabled:
        assert public["payload"] == {"access_token": REDACTED, "soc": 41}


async def test_capture_filters_nested_credentials_location_and_free_text():
    src = {"data": [{"customerId": 12345, "deviceId": 12345, "position": {"latitude": 12.34},
                     "location": {"soc": 42}, "vin": VIN, "phone": "555-0100",
                     "accessToken": "private-data", "payload": '{"user":"private-data","soc":78}',
                     "other": "private-data", "email": "test@example.invalid",
                     "command": "getVehicleChargingMetrics", "stateOfCharge": "57",
                     "result": "SUCCESS", "battery": 134, "request": 12345,
                     "credential": {"status": "success"}, "gps": [12.34, 56.78], VIN: "private-data"}]}
    result = captured_payload(src)
    assert result == captured_payload(result)
    fields = result["data"][0]
    assert fields["payload"]["soc"] == 78 and fields["command"] == "getVehicleChargingMetrics"
    assert fields["stateOfCharge"] == "57" and fields["result"] == "SUCCESS"
    for name in ("customerId", "deviceId", "location", "vin", "phone", "accessToken", "email",
                 "other", "battery", "request", "credential", "gps"):
        assert fields[name] == REDACTED
    for private in (VIN, "private-data", "test@example.invalid", "555-0100", "12.34", "12345"):
        assert private not in str(result)


async def test_capture_limits_and_malformed_values():
    recursive = {}
    recursive["loop"] = recursive
    for src in (recursive, {"items": [{"status": "pending"}] * 1000},
                {"a" * 40 + chr(65 + n): "getVehicleChargingMetrics" for n in range(26)}
                | {"b" * 40 + chr(65 + n): "getVehicleChargingMetrics" for n in range(26)}):
        result = captured_payload(src)
        assert TRUNCATED in str(result)
        assert len(json.dumps(result, separators=(",", ":"))) <= MAX_BYTES
    assert captured_payload({"data": '{"bad": "private"', "soc": float("inf")}) == {
        "data": REDACTED, "soc": REDACTED,
    }
    assert captured_payload("private-data") is None
