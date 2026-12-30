"""Chevrolet On Demand registration, reconnection and delivery without external calls."""

import asyncio
import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza
from homeassistant import config_entries
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.chevy_on_demand import (
    CONFIG_ENTRY_MINOR_VERSION, DOMAIN, EV_REFRESH_STATUS, google_receiver, push, push_api, token_store,
)
from custom_components.chevy_on_demand.gm_auth import GMAuth
from custom_components.chevy_on_demand.ev_session import EVSession
from custom_components.chevy_on_demand.http import CloudError
from custom_components.chevy_on_demand.payload import (
    CONF_SAVE_PAYLOADS, MAX_BYTES, MAX_ENCODED_CHARS, MAX_RESULTS_BYTES,
    REDACTED, TRUNCATED, captured_payload,
)
from custom_components.chevy_on_demand.storage import account_key, history_store, snapshot_store
from custom_components.chevy_on_demand.telemetry import VehicleHealth
from custom_components.chevy_on_demand.vehicle import (
    Command, CommandPoll, CommandReceipt, CommandStatus, ControlSupport, Metrics, Vehicle, VehicleClient,
)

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
def network(*, expected_commands=0):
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
        assert commands.await_count == expected_commands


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


@pytest.mark.parametrize("capture", [False, True])
async def test_firebase_history_details_are_passive_and_survive_opt_out(hass, capture):
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass, save_notification_payloads=capture)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")

        def rows():
            return hass.states.get(entity).attributes["notifications"]

        trip = {"data": {
            "vin": VIN, "eventCode": "PRIVATE_CODE", "serviceCode": "TRIP_INSIGHT_INDIV",
            "routeTo": "TripHistoryDetails", "driveSessionId": "private-trip", "type": VIN,
            "messageId": "private-message", "url": "https://example.invalid/private",
        }}
        theft = {"data": {
            "vin": VIN[:-1] + "5", "eventCode": "THEFT_ALARM", "serviceCode": "THEFT",
            "routeTo": "Dashboard", "notificationType": "THEFT", "body": "private-text",
        }}
        listener.callback(trip, "one", None)
        listener.callback(theft, "two", None)
        await hass.async_block_till_done()
        alarm, journey = rows()
        assert alarm["event_code"] == "THEFT_ALARM" and alarm["service_code"] == "THEFT"
        assert alarm["notification_type"] == "THEFT" and alarm["vehicle_match"] == "other"
        assert journey["event_code"] == journey["message_type"] == "unknown"
        assert journey["route_to"] == "TripHistoryDetails" and journey["vehicle_match"] == "matched"
        assert journey["service_code"] == "TRIP_INSIGHT_INDIV"
        assert all(row["kind"] == "other" and not row["refresh_triggered"] for row in rows())
        assert journey.get("payload") == (trip if capture else None)
        assert alarm.get("payload") == (theft if capture else None)
        assert len(events) == 2
        assert all(set(event.data) == {"kind", "vehicle_match", "alert_type", "entity_id", "config_entry_id"}
                   for event in events)
        assert entry.runtime_data.command_result is None
        if capture:
            await set_capture(hass, entry, False)
        expected = [{k: v for k, v in row.items() if k != "payload"} for row in (alarm, journey)]
        assert rows() == expected
        assert await hass.config_entries.async_reload(entry.entry_id)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        listener.callback(trip, "one", None)
        assert rows() == expected and len(events) == 2
        saved = await history_store(hass, entry).async_load()
        for private in (VIN, VIN[:-1] + "5", "private", "PRIVATE_CODE", "https://", "driveSessionId"):
            assert private not in str((saved, rows(), [event.data for event in events]))
        net.register.assert_awaited_once()
        net.unregister.assert_not_awaited()
        assert net.lookup.await_count == 2
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize("code", [
    "BOUNDARY_ALERT", "RIB_SUCCESS_SILENT", "UNRIB_FAILURE", "DKS_PAIRING_NOTFN",
    "AUTO_RETRY_INPROGRESS", "DIGITAL_KEY_UPDATE_NOTFN", "REQUEST_ACCOUNT_AND_VEHICLE_DATA",
    "VSMS_OTA_UPDATE_SUCCESS_INSTALL", "HEMS_SCHEDULE_CONFLICT",
])
async def test_firebase_details_require_explicit_fields(code):
    from custom_components.chevy_on_demand.firebase_details import firebase_details

    payload = {"eventCode": "THEFT_ALARM", "data": {"eventCode": code, "routeTo": ["private"]},
               "notification": {"notificationType": "plugin", "body": "TripHistoryMonthly"}}
    assert firebase_details(payload) == {
        "event_code": code, "route_to": "unknown", "notification_type": "plugin",
    }
    assert firebase_details({"body": code, "data": {"nested": {"eventCode": code}}}) == {}
    assert firebase_details({"data": None, "routeTo": "OtaSoftware"}) == {"route_to": "OtaSoftware"}


async def test_restore_filters_firebase_details_and_keeps_status_separate(hass):
    from custom_components.chevy_on_demand.notification_history import NotificationHistory

    history = NotificationHistory(hass, SimpleNamespace(entry_id="demo"), "test")
    row = dict(received_at="2026-01-01T00:00:00+00:00", alert_type=None,
               kind="other", vehicle_match="matched", refresh_result="not_applicable")
    details = {"event_code": "THEFT_ALARM", "service_code": ["private"], "route_to": VIN,
               "payload": {"secret": "private"}, "kind": "command_response"}
    await history.store.async_save({"vehicle": "test", "records": [
        {**row, "details": details}, {**row, "details": details, "source": "status_poll"}, row,
    ]})
    await history.async_load()
    firebase, status, legacy = [item.public() for item in history.records]
    assert firebase["event_code"] == "THEFT_ALARM" and firebase["kind"] == "other"
    assert firebase["route_to"] == firebase["service_code"] == "unknown"
    assert "payload" not in firebase and "event_code" not in status and "event_code" not in legacy
    stored = await history.store.async_load()
    assert "private" not in str(stored) and VIN not in str(stored)
    assert "details" not in stored["records"][1]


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
            **source,
            "data": dict(source["data"], results=[{"status": "SUCCESS", "soc": 74, "odo": 12000.5}]),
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
            assert private in str(stored) and private in str(attributes())
            assert private not in str(events)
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
        assert prior["payload"]["data"]["silentContent"] == '{"bad":'
        assert newest["kind"] == "command_response" and newest["vehicle_match"] == "matched"
        assert newest["refresh_result"] == "not_applicable" and not newest["refresh_triggered"]
        assert newest["payload"] == {**source, "data": dict(data, silentContent=response)}
        assert source["data"]["silentContent"] == encoded
        assert len(events) == 2 and all("payload" not in event.data for event in events)
        assert entry.runtime_data.push.connected
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        assert hass.states.get(entity).attributes["notifications"] == [newest, prior]
        stored = await history_store(hass, entry).async_load()
        assert stored["records"][0]["payload"] == newest["payload"]
        assert stored["records"][0]["payload"]["data"]["silentContent"]["ref"] == "private-ref"
        assert "private-" not in str(events) and VIN not in str(events)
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
        assert captured == data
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


def ev_delivery(record=None, *, ref="sample-query", success=True, vin=VIN):
    content = {"success": success, "ref": ref}
    if record is not None:
        content["results"] = [record]
    return {"data": {"vin": vin, "eventCode": "EV_COMMAND_RESPONSE", "serviceCode": "SILENT_PUSH",
                     "silentContent": json.dumps(json.dumps(content))}}


@pytest.mark.parametrize("capture", [False, True])
async def test_direct_ev_push_updates_entities_and_persists_without_extra_reads(hass, capture):
    hass.config.units = METRIC_SYSTEM
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass, save_notification_payloads=capture, read_on_charge=False)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data
        health = coordinator.data.health
        health.readings.update(odometer=777, lifetime_energy_used=70, tire_left_front=235)
        previous = dict(coordinator.data.fetched_at)
        now = dt_util.utcnow()
        record = {"vehicleId": "test-car", "ts": now.isoformat(), "utc": int(now.timestamp() * 1000),
                  "lat": 12.345, "lng": -23.456, "gpsutc": int(now.timestamp()) - 5,
                  "soc": 74.5, "cstate": "ACTIVE", "cplug": "connected", "tcl": 85,
                  "ravg": 274.987654, "kwh": 42.3, "odo": 789.6, "lifekwh": 100.5, "ign": "OFF",
                  "tripodo": 11.5, "meterkwh": 119.2, "extraMetrics": {"bprecond": "INACTIVE", "unknown": "private-extra"}}

        def state(suffix, platform="sensor"):
            entity = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{VIN}_{suffix}")
            return hass.states.get(entity)

        listener.callback(ev_delivery(record), "delivery", None)
        await hass.async_block_till_done()
        for key, expected in (("battery", 74.5), ("range_km", 274.987654), ("charge_limit", 85),
                              ("battery_capacity", 42.3), ("odometer", 789.6), ("lifetime_energy_used", 100.5),
                              ("ev_trip_odometer", 11.5), ("charging_meter", 119.2)):
            assert float(state(key).state) == pytest.approx(expected)
            assert state(key).attributes["source"] == "push"
        assert state("charge_state").state == "charging"
        assert state("plug_status").state == "connected"
        assert state("ignition").state == "off"
        assert state("ev_details").attributes["bprecond"] == "INACTIVE"
        gps = state("last_reported_location", "device_tracker").attributes
        assert (gps["latitude"], gps["longitude"]) == (12.345, -23.456)
        assert coordinator.data.health is health
        assert coordinator.data.fetched_at["health"] == previous["health"]
        assert coordinator.data.fetched_at["controls"] == previous["controls"]
        assert coordinator.update_interval is None
        assert len(events) == 1 and "payload" not in events[0].data and "test-car" not in str(events[0].data)
        row = state("notification_history").attributes["notifications"][0]
        assert row["event_code"] == "EV_COMMAND_RESPONSE" and row["service_code"] == "SILENT_PUSH"
        assert row["telemetry_result"] == "applied" and not row["refresh_triggered"]
        assert ("payload" in row) is capture
        assert state("notification_history").attributes["payload_capture_enabled"] is capture
        assert await hass.config_entries.async_reload(entry.entry_id)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        assert float(state("battery").state) == 74.5 and state("battery").attributes["cached"]
        assert state("last_reported_location", "device_tracker").attributes["latitude"] == 12.345
        saved = await history_store(hass, entry).async_load()
        assert ("payload" in saved["records"][0]) is capture
        if not capture:
            assert "private-extra" not in str(saved) and "12.345" not in str(saved)
        cached = await snapshot_store(hass, entry.entry_id).async_load()
        assert "private-extra" not in str(cached) and "sample-query" not in str(cached)
        assert "test-car" not in str(cached)
        listener.callback(ev_delivery(record), "delivery", None)
        listener.callback(ev_delivery(dict(record, soc=3)), "duplicate", None)
        listener.callback(ev_delivery(dict(record, soc=4, utc=record["utc"] - 2000)), "stale", None)
        await hass.async_block_till_done()
        assert float(state("battery").state) == 74.5
        rows = state("notification_history").attributes["notifications"]
        assert [row["telemetry_result"] for row in rows] == ["stale", "duplicate", "applied"]
        listener.callback(ev_delivery({"vehicleId": "test-car", "soc": 76, "utc": record["utc"] + 2000,
                                       "lat": 11, "lng": 22, "gpsutc": record["gpsutc"] - 10}), "new", None)
        await hass.async_block_till_done()
        assert float(state("battery").state) == 76
        assert state("charge_state").state == "charging"
        assert state("last_reported_location", "device_tracker").attributes["latitude"] == 12.345
        net.reads.assert_awaited_once_with(VIN)


async def test_invalid_or_foreign_push_cannot_change_sensors(hass):
    with network() as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data
        coordinator.client._ev_sessions[VIN] = EVSession("fixture", "test-car", 0, "test-sid", "globalb")
        now = dt_util.utcnow()
        record = {"vehicleId": "test-car", "soc": 83, "ts": now.isoformat()}
        wrong_service = ev_delivery(record)
        wrong_service["data"]["serviceCode"] = "other"
        malformed = ev_delivery(record)
        malformed["data"]["silentContent"] = "{"
        for i, message in enumerate((
            wrong_service, malformed, ev_delivery(record, vin="1GC00000000009999"),
            ev_delivery(dict(record, vehicleId="other")), ev_delivery(record, success=False),
            ev_delivery(record, success="true"), ev_delivery(dict(record, soc=101)),
            ev_delivery(dict(record, soc=True)), ev_delivery(dict(record, ts="bad")),
            ev_delivery(dict(record, ts=(now + timedelta(days=1)).isoformat())),
            ev_delivery({"vehicleId": "test-car", "ts": now.isoformat()}),
        )):
            listener.callback(message, f"bad-{i}", None)
        await hass.async_block_till_done()
        assert coordinator.data.metrics.battery == 65
        assert coordinator.push.connected
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("success", [True, False])
async def test_only_matching_ref_can_finish_pending_control_without_capture(hass, early, success):
    with network(expected_commands=1) as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data
        coordinator.data.capability.controls[Command.SET_LIMIT] = "eligible"

        async def send(*args):
            if early:
                listener.callback(ev_delivery(ref="matching", success=success), "early", None)
            return CommandReceipt(request_id="matching")

        net.commands.side_effect = send
        if early and not success:
            with pytest.raises(HomeAssistantError, match="failed"):
                await coordinator.async_send(Command.SET_LIMIT, 80)
        else:
            await coordinator.async_send(Command.SET_LIMIT, 80)
        net.commands.assert_awaited_once()
        if not early:
            listener.callback(ev_delivery(ref="unrelated"), "unrelated", None)
            listener.callback(ev_delivery(ref="matching", vin="1GC00000000009999"), "foreign", None)
            assert "unconfirmed" in coordinator.command_result
            listener.callback(ev_delivery(ref="matching", success=success), "matched", None)
        listener.callback(ev_delivery(ref="matching", success=not success), "replayed", None)
        status = CommandStatus.COMPLETED if success else CommandStatus.FAILED
        assert coordinator.command_result == f"Set charge limit: {status}"
        assert "matching" not in str([r.stored() for r in coordinator.push.history.records])
        assert not coordinator.push.history.save_payloads
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize("refresh", [True, False])
async def test_newer_push_wins_while_http_is_in_flight(hass, refresh):
    with network() as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data
        now = dt_util.utcnow()

        async def delayed_http(vin, **kwargs):
            record = {"vehicleId": "test-car", "ts": now.isoformat(), "soc": 81}
            listener.callback(ev_delivery(record, ref=kwargs.get("request_id", "other")), "during-http", None)
            await asyncio.gather(*coordinator.push._updates)
            assert coordinator.data.metrics.battery == 81
            if refresh:
                assert coordinator.refresh_results[EV_REFRESH_STATUS].status == "Completed"
            return Metrics.from_record({"soc": 18, "ts": (now - timedelta(minutes=2)).isoformat()})

        net.reads.side_effect = delayed_http
        if refresh:
            await coordinator.async_refresh_ev_now()
        else:
            await coordinator.async_read_now()
        assert coordinator.data.metrics.battery == 81
        saved = await snapshot_store(hass, entry.entry_id).async_load()
        assert saved["charging"]["soc"] == 81
        assert net.reads.await_count == 2


async def test_matching_push_completes_ev_refresh_when_http_times_out(hass):
    with network() as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data

        async def refresh(vin, *, refresh, request_id):
            assert refresh and request_id
            record = {"vehicleId": "test-car", "ts": dt_util.utcnow().isoformat(), "soc": 67}
            listener.callback(ev_delivery(record, ref=request_id), "push-result", None)
            raise CloudError(reason="transport")

        net.reads.side_effect = refresh
        await coordinator.async_refresh_ev_now()
        await hass.async_block_till_done()
        assert coordinator.refresh_results[EV_REFRESH_STATUS].status == "Completed"
        assert coordinator.data.metrics.battery == 67
        assert coordinator.push.history.records[0].payload is None
        assert net.reads.await_count == 2


async def test_vehicle_control_receipt_uses_sent_reference_and_no_status_request():
    auth = GMAuth(object(), "test-device")
    auth._gm_token = "fixture"
    auth._gm_expires = float("inf")
    auth._gm_scopes = frozenset({"onstar", "gmoc", "user", "priv"})
    auth.authorized_vins = [VIN]
    client = VehicleClient(auth)
    with (
        patch.object(client, "capabilities", AsyncMock(return_value=ControlSupport({Command.SET_LIMIT: "eligible"}))),
        patch.object(client, "_ev_session", AsyncMock(return_value=EVSession("fixture", "test-car", 0, "test-sid", "globalb"))),
        patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value={})) as post,
    ):
        receipt = await client.send(VIN, Command.SET_LIMIT, 85)
        post.assert_awaited_once()
        assert receipt.request_id == post.await_args.kwargs["data"]["clientRequestId"]
        assert receipt.status == CommandStatus.SUBMITTED


async def test_replaced_command_cannot_confirm_successor_but_can_supply_new_readings(hass):
    """The request reference controls confirmation. The measurement clock controls sensors."""
    with network(expected_commands=2) as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data
        coordinator.data.capability.controls[Command.LOCK] = "eligible"
        net.commands.side_effect = [
            CommandReceipt(CommandStatus.IN_PROGRESS, "first", "https://example.invalid/status"),
            CommandReceipt(request_id="second"),
        ]
        await coordinator.async_send(Command.LOCK)
        first_monitor = coordinator.commands.monitor
        await coordinator.async_send(Command.LOCK)
        with pytest.raises(asyncio.CancelledError):
            await first_monitor

        reading = {"vehicleId": "test-car", "ts": dt_util.utcnow().isoformat(), "soc": 73}
        listener.callback(ev_delivery(reading, ref="first"), "late-reply", None)
        await asyncio.gather(*coordinator.push._updates)
        assert coordinator.data.metrics.battery == 73
        assert coordinator.command_result == "Lock doors: accepted, completion unconfirmed"
        listener.callback(ev_delivery(ref="second", success=False), "current-reply", None)
        assert coordinator.command_result == "Lock doors: failed (GM reported)"
        assert coordinator.commands.pending is None
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize("delivery", ["ev", "subscription"])
async def test_pending_command_only_checks_status_while_disconnected(hass, delivery):
    checked = asyncio.Event()

    async def pending(*args, can_check):
        assert can_check()
        checked.set()
        return CommandPoll(CommandStatus.IN_PROGRESS)

    with (
        network(expected_commands=1) as net,
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_INTERVAL", 0.01),
        patch.object(VehicleClient, "command_status", AsyncMock(side_effect=pending)) as status,
    ):
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data
        coordinator.data.capability.controls[Command.LOCK] = "eligible"
        net.commands.return_value = CommandReceipt(CommandStatus.IN_PROGRESS, "expected", "https://example.invalid")
        assert coordinator.push.connected
        await coordinator.async_send(Command.LOCK)
        await asyncio.sleep(0.04)
        status.assert_not_awaited()
        deadline = coordinator.commands.pending.deadline

        # Disconnected at the time of the tick, connected before the lock opens.
        async with coordinator.request_lock:
            coordinator.push._state("reconnecting")
            await asyncio.sleep(0.04)
            coordinator.push._state("registered", True)
        await asyncio.sleep(0.03)
        status.assert_not_awaited()

        coordinator.push._state("reconnecting")
        await asyncio.wait_for(checked.wait(), 1)
        coordinator.push._state("registered", True)
        await asyncio.sleep(0.04)
        status.assert_awaited_once_with(VIN, net.commands.return_value, can_check=coordinator.push.disconnected.is_set)
        assert coordinator.commands.pending.deadline == deadline
        make_reply = subscription_delivery if delivery == "subscription" else ev_delivery
        listener.callback(make_reply(ref="wrong-request"), "wrong", None)
        assert "in progress" in coordinator.command_result
        listener.callback(make_reply(ref="expected"), "confirmed", None)
        assert coordinator.command_result == "Lock doors: completed (GM reported)"
        coordinator.push._state("reconnecting")
        await asyncio.sleep(0.03)
        status.assert_awaited_once()
        assert coordinator.commands.monitor is None
        net.reads.assert_awaited_once_with(VIN)


async def test_connected_timeout_never_polls_and_ignores_late_confirmation(hass):
    with (
        network(expected_commands=1) as net,
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_INTERVAL", 0.01),
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_TIMEOUT", 0.06),
        patch.object(VehicleClient, "command_status", AsyncMock()) as status,
    ):
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        coordinator = entry.runtime_data
        coordinator.data.capability.controls[Command.LOCK] = "eligible"
        net.commands.return_value = CommandReceipt(CommandStatus.IN_PROGRESS, "expected", "https://example.invalid")
        await coordinator.async_send(Command.LOCK)
        await asyncio.wait_for(coordinator.commands.monitor, 1)
        listener.callback(ev_delivery(ref="expected"), "late", None)
        listener.callback(subscription_delivery(ref="expected"), "late-subscription", None)
        assert "completion unconfirmed" in coordinator.command_result
        status.assert_not_awaited()
        assert not coordinator.push.history.save_payloads


async def test_reconnect_during_token_renewal_skips_the_status_get():
    client = VehicleClient(SimpleNamespace(session=object()))
    receipt = CommandReceipt(CommandStatus.IN_PROGRESS, "example", "https://example.invalid")
    with (
        patch.object(client, "_vehicle_token", AsyncMock(return_value="fixture")),
        patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock()) as request,
    ):
        assert await client.command_status(VIN, receipt, can_check=lambda: False) == CommandPoll(CommandStatus.IN_PROGRESS)
        request.assert_not_awaited()


async def run_status_poll(hass, net, entry, final):
    """Exercise the real disconnected monitor, status client and entity updates."""
    coordinator = entry.runtime_data
    coordinator.client.auth.authorized_vins = [VIN]
    coordinator.client._ev_sessions[VIN] = EVSession("fixture", "test-car", 0, "test-sid", "globalb")
    coordinator.data.capability.controls[Command.LOCK] = "eligible"
    url = "https://na-mobile-api.gm.com/veh/cmd/v3/status/example"
    pending = {"requestId": "fixture-request", "status": "PENDING", "url": url}
    net.commands.return_value = CommandReceipt.from_response(pending)
    with (
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_INTERVAL", 0),
        patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(side_effect=[pending, final])) as get,
    ):
        await coordinator.async_send(Command.LOCK)
        await asyncio.wait_for(coordinator.commands.monitor, 2)
        await hass.async_block_till_done()
        assert [call.args[1:3] for call in get.await_args_list] == [("GET", url), ("GET", url)]
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize("capture", [False, True])
async def test_status_body_updates_existing_sensors_without_firebase(hass, capture):
    hass.config.units = METRIC_SYSTEM
    with network(expected_commands=1) as net:
        entry = await login(hass, push_enabled=False, save_notification_payloads=capture, pressure_unit="kPa")
        events = async_capture_events(hass, push.EVENT)
        entry.runtime_data.data.health.readings["tire_right_front"] = 231
        record = {"vehicleId": "test-car", "soc": 75.5, "cstate": "ACTIVE", "cplug": "connected",
                  "ravg": 278.12345, "ts": dt_util.utcnow().isoformat(), "odo": 9002.8, "ign": "off",
                  "extraMetrics": {"bprecond": "ACTIVE", "futureKey": "only-in-capture"}}
        body = {"results": [record], "vin": VIN, "access_token": "private-token",
                "diagnosticResponse": [{"name": "TIRE_PRESSURE", "diagnosticElement": [
                    {"name": "LEFT FRONT TIRE PRESSURE", "value": "241", "unit": "kPa"}]}],
                "telemetry": {"data": {"position": {"lat": 11.25, "lng": -31.47}, "velocity": {"spdInKph": 8}}}}
        final = {"commandResponse": {"status": "COMPLETED", "requestId": "fixture-request", "body": body}}
        await run_status_poll(hass, net, entry, final)

        def state(suffix, platform="sensor"):
            return hass.states.get(er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{VIN}_{suffix}"))

        assert state("command_result").state == "Lock doors: completed (GM reported)"
        assert state("charge_state").state == "charging"
        assert state("plug_status").state == "connected"
        assert state("ignition").state == "off"
        assert state("ev_details").attributes["gpsspd"] == 8
        for key, value in (("battery", 75.5), ("odometer", 9002.8), ("tire_left_front", 241)):
            assert float(state(key).state) == value
            assert state(key).attributes["source"] == "status_poll"
        assert float(state("tire_right_front").state) == 231
        assert "source" not in state("tire_right_front").attributes
        assert state("last_reported_location", "device_tracker").attributes["latitude"] == 11.25
        assert not events and entry.runtime_data.push.attributes["messages"] == 0
        rows = state("notification_history").attributes["notifications"]
        if capture:
            assert len(rows) == 1 and rows[0]["source"] == "status_poll"
            assert rows[0]["command"] == "Lock doors" and rows[0]["telemetry_result"] == "applied"
            assert rows[0]["payload"]["commandResponse"]["body"]["results"] == [record]
            assert "private-token" not in str(rows) and "fixture-request" not in str(rows)
        else:
            assert rows == []
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert state("notification_history").attributes["notifications"] == rows
        assert float(state("battery").state) == 75.5 and state("battery").attributes["cached"]
        assert state("battery").attributes["source"] == "status_poll"
        assert float(state("tire_left_front").state) == 241
        cache = await snapshot_store(hass, entry.entry_id).async_load()
        for private in ("private-token", "test-car", "only-in-capture", "fixture-request"):
            assert private not in str(cache)
        saved = await history_store(hass, entry).async_load()
        if capture:
            assert "only-in-capture" in str(saved)
            await set_capture(hass, entry, False)
            assert "payload" not in state("notification_history").attributes["notifications"][0]
            assert float(state("battery").state) == 75.5
        else:
            assert not saved or not saved["records"]


@pytest.mark.parametrize("legacy", [False, True])
async def test_status_diagnostics_without_capture(hass, legacy):
    with network(expected_commands=1) as net:
        entry = await login(hass, push_enabled=False)
        groups, elements, unit = (("diagnosticResponse", "diagnosticElement", "unit") if legacy
                                  else ("diagnostics", "diagnosticElements", "uom"))
        diagnostics = [{"name": "HIGH_VOLTAGE_BATTERY", elements: [
            {"name": "EV BATTERY LEVEL", "value": "62.5", unit: "%"},
            {"name": "EV_RANGE", "value": 214, unit: "km"},
            {"name": "EV PLUG STATE", "value": "unplugged"},
            {"name": "EV CHARGE STATE", "value": "UNCONNECTED"},
            {"name": "AMBIENT AIR TEMPERATURE", "value": -8, unit: "Cel"},
            {"name": "TIRE_LEFT", "value": 111, unit: "kPa"},
            {"name": "FUEL_LEVEL", "value": 150, unit: "%"},
        ]}]
        final = {"requestId": "fixture-request", "status": "COMPLETED", groups: diagnostics}
        await run_status_poll(hass, net, entry, final)
        snapshot = entry.runtime_data.data
        assert snapshot.metrics.battery == 62.5 and snapshot.metrics.range_km == 214
        assert snapshot.metrics.plug_status == "disconnected" and snapshot.metrics.charge_state == "not_connected"
        assert snapshot.health.readings == {"ambient_temperature": -8}
        assert not entry.runtime_data.push.history.records


@pytest.mark.parametrize("case", ["failed", "canceled", "wrong_id", "wrong_car", "wrong_vin", "stale",
                                  "duplicate", "malformed", "empty", "invalid_value", "future"])
async def test_poll_does_not_replace_valid_readings_with_bad_or_missing_data(hass, case):
    with network(expected_commands=1) as net:
        entry = await login(hass, push_enabled=False)
        now = dt_util.utcnow()
        current = Metrics.from_record({"soc": 81, "ts": now.isoformat()})
        entry.runtime_data.data.metrics = current
        record = {"soc": 11, "vehicleId": "test-car", "ts": (now + timedelta(seconds=5)).isoformat()}
        final = {"status": "SUCCESS", "requestId": "fixture-request", "results": [record]}
        if case in ("failed", "canceled"):
            final["status"] = case
        elif case == "wrong_id":
            final["requestId"] = "another"
        elif case == "wrong_car":
            record["vehicleId"] = "another"
        elif case == "wrong_vin":
            final["vin"] = "1GC00000000009999"
        elif case in ("stale", "duplicate", "future"):
            record["ts"] = (now + timedelta(seconds={"stale": -5, "duplicate": 0, "future": 3600}[case])).isoformat()
        elif case == "malformed":
            final["results"] = [None]
        elif case == "invalid_value":
            record["soc"] = 101
        else:
            del final["results"]
        await run_status_poll(hass, net, entry, final)
        assert entry.runtime_data.data.metrics == current
        assert not entry.runtime_data.push.history.records


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED"])
async def test_terminal_poll_without_measurements_is_diagnostic_only(hass, status):
    with network(expected_commands=1) as net:
        entry = await login(hass, push_enabled=False, save_notification_payloads=True)
        entry.runtime_data.data.capability.controls[Command.LOCK] = "eligible"
        before = entry.runtime_data.data.as_cache()
        await run_status_poll(hass, net, entry, {"status": status, "requestId": "fixture-request"})
        assert entry.runtime_data.data.as_cache() == before
        row, = entry.runtime_data.push.history.records
        assert row.source == "status_poll" and row.telemetry_result is None
        assert row.payload == {"status": status, "requestId": REDACTED}
        assert status.lower() in entry.runtime_data.command_result.lower()


async def test_poll_nested_measurement_inherits_parent_time(hass):
    with network(expected_commands=1) as net:
        entry = await login(hass, push_enabled=False, save_notification_payloads=True)
        now = dt_util.utcnow()
        entry.runtime_data.data.metrics = Metrics.from_record({"soc": 77, "ts": now.isoformat()})
        body = {"ts": (now - timedelta(minutes=2)).isoformat(), "results": [{"soc": 12}]}
        await run_status_poll(hass, net, entry, {"commandResponse": {
            "status": "COMPLETED", "requestId": "fixture-request", "body": body}})
        row, = entry.runtime_data.push.history.records
        assert row.telemetry_result == "stale"
        assert row.payload["commandResponse"]["body"]["results"] == [{"soc": 12}]
        assert entry.runtime_data.data.metrics.battery == 77


async def test_poll_preserves_previous_gps_if_the_returned_fix_is_older(hass):
    with network(expected_commands=1) as net:
        entry = await login(hass, push_enabled=False)
        now = dt_util.utcnow()
        entry.runtime_data.data.metrics = Metrics.from_record({
            "soc": 81, "ts": now.isoformat(), "lat": 11, "lng": 12, "gpsutc": now.timestamp(),
        })
        await run_status_poll(hass, net, entry, {"requestId": "fixture-request", "status": "COMPLETED",
            "results": [{"soc": 82, "ts": (now + timedelta(seconds=1)).isoformat(), "lat": 19, "lng": 23,
                         "gpsutc": now.timestamp() - 120}]})
        assert entry.runtime_data.data.metrics.battery == 82
        assert entry.runtime_data.data.metrics.location == (11, 12)


@pytest.mark.parametrize("action", ["lockDoor", "unlockDoor", "start", "cancelStart", "alert", "stopCharging", "unexpected"])
async def test_complete_firebase_commands_are_visible_only_in_capture(hass, action, caplog):
    """Unknown command responses must be inspectable before we know their event codes."""
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass, save_notification_payloads=True)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")
        delivery = {
            "priority": "normal", "from": "example-sender", "fcmMessageId": "example-fcm-id",
            "data": {
                "type": action, "eventCode": "EXAMPLE_EVENT", "serviceCode": "SILENT_PUSH",
                "status": "SUCCESS", "url": "https://example.invalid/status/example",
                "completionTime": "2026-01-01T12:00:02Z", "requestTime": "2026-01-01T12:00:00Z",
                "moreInfo": "true", "vin": VIN, "messageId": "example-message", "routeTo": "example-route",
                "unknown-field": {"example": [True, 12, "sample"]},
            },
        }
        listener.callback(delivery, "internal-delivery-key", None)
        row = hass.states.get(entity).attributes["notifications"][0]
        assert row["source"] == "firebase" and row["payload"] == delivery
        assert "full_firebase" not in row and "internal-delivery-key" not in str(row)
        assert "private-destination" not in str(row) and "private-secret" not in str(row)
        assert len(events) == 1 and "payload" not in events[0].data
        assert "example-route" not in str(events)
        assert "example-route" not in str([r.getMessage() for r in caplog.records
                                          if r.name.startswith("custom_components.chevy_on_demand")])
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        assert hass.states.get(entity).attributes["notifications"][0] == row
        assert entry.runtime_data.command_result is None
        net.reads.assert_awaited_once_with(VIN)


async def test_firebase_copy_is_bounded_and_independent_of_processing():
    from custom_components.chevy_on_demand.payload import MAX_FIREBASE_BYTES, firebase_payload

    nested = {}
    for _ in range(40):
        nested = {"deep": nested}
    for bad in (nested, {"body": "z" * MAX_FIREBASE_BYTES}, {"unserializable": object()}):
        assert firebase_payload(bad) == {"_truncated": TRUNCATED}
    raw = {"data": {"silentContent": "not an object", "unexpected": [0, False, None]}}
    copy = firebase_payload(raw)
    assert copy == raw
    raw["data"]["unexpected"].clear()
    assert copy["data"]["unexpected"] == [0, False, None]


async def test_vehicle_details_uses_existing_read_and_restores_without_capture(hass):
    from custom_components.chevy_on_demand.vehicle import command_support

    response = {
        "vin": VIN,
        "onstarInfo": {"onstarInfo": {"ownerAccount": "private-owner", "address": "private-address"}},
        "metadata": {"metadata": {
            "features": {"remoteStart": {"supported": True}, "accessToken": "private-key"},
            "primaryVehArchCd": "GLOBAL_B", "rpoCodes": ["EX1", "EX2", VIN],
            "account": "private-account",
        }},
        "commands": {
            "permissions": {
                "userPermissions": ["EXAMPLE"], "accountPermissions": [],
                "devicePermissions": [{"id": "private-device", "permissions": ["DEMO"],
                                      "disabledPermissions": [{"code": "TEST", "reason": "Example reason"}]}],
            },
            "vehicleCommands": [
                {"name": "diagnostics", "isEligible": True, "serviceId": "demo-service",
                 "metaData": {"supportedDiagnostics": ["ODOMETER", "EV BATTERY LEVEL", "ODOMETER"],
                              "additional": {"allowed": True, "password": "private-password"}}},
                {"name": "lockDoor", "isEligible": False, "inEligibleReason": "Test reason",
                 "url": f"https://example.invalid/{VIN}", "isPrivSessionRequired": True},
            ],
        },
    }
    with (
        network() as net,
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=command_support(response))) as get,
    ):
        entry = await login(hass, push_enabled=False, save_notification_payloads=False)
        registry = er.async_get(hass)
        entity = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_vehicle_details")
        state = hass.states.get(entity)
        assert state.state == "2"
        attrs = state.attributes
        assert attrs["architecture"] == "GLOBAL_B"
        assert attrs["rpo_codes"] == ["EX1", "EX2"]
        assert attrs["features"] == {"remoteStart": {"supported": True}}
        assert attrs["permissions"]["devicePermissions"][0]["disabledPermissions"][0]["code"] == "TEST"
        assert attrs["permissions"]["accountPermissions"] == []
        assert attrs["supported_diagnostics"] == ["ODOMETER", "EV BATTERY LEVEL"]
        diagnostics, lock = attrs["vehicle_commands"]
        assert diagnostics["metaData"]["additional"] == {"allowed": True}
        assert diagnostics["serviceId"] == "demo-service"
        assert lock["inEligibleReason"] == "Test reason" and lock["isPrivSessionRequired"]
        assert "url" not in lock and "private-" not in str(attrs) and VIN not in str(attrs)
        assert not attrs["cached"]
        store = snapshot_store(hass, entry.entry_id)
        cached = await store.async_load()
        assert "private-" not in str(cached) and VIN not in str(cached)
        cached["controls"]["details"]["onstarInfo"] = {"address": "private-address"}
        cached["controls"]["details"]["features"]["refreshToken"] = "private-token"
        await store.async_save(cached)
        assert await hass.config_entries.async_reload(entry.entry_id)
        restored = hass.states.get(entity)
        assert restored.state == "2" and restored.attributes["cached"]
        assert "private-" not in str(restored.attributes)
        assert restored.attributes["vehicle_commands"] == attrs["vehicle_commands"]
        get.assert_awaited_once_with(VIN)
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize("diagnostics,expected", [(None, "unknown"), ([], "0"), ([{"name": "TEST_GROUP"}], "1")])
async def test_vehicle_details_distinguishes_absent_and_empty_lists(hass, diagnostics, expected):
    from custom_components.chevy_on_demand.vehicle import command_support

    command = {"name": "diagnostics", "isEligible": True, "metaData": {"supportedDiagnostics": diagnostics}}
    support = command_support({"vin": VIN, "commands": {"vehicleCommands": [command]}})
    with network(), patch.object(VehicleClient, "capabilities", AsyncMock(return_value=support)):
        await login(hass, push_enabled=False)
        entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_vehicle_details")
        assert hass.states.get(entity).state == expected
        assert hass.states.get(entity).attributes["vehicle_commands"][0]["name"] == "diagnostics"


async def test_mixed_history_respects_source_and_preserves_legacy_redactions():
    from custom_components.chevy_on_demand.notification_history import Notification

    base = dict(received_at="2026-01-01T00:00:00+00:00", kind="other", alert_type=None,
                vehicle_match="matched", refresh_result="not_applicable")
    legacy = {**base, "payload": {"eventCode": REDACTED, "vin": REDACTED}}
    assert Notification.restore(legacy, save_payloads=True).payload == legacy["payload"]

    full = {**base, "source": "firebase", "full_firebase": True,
            "payload": {"eventCode": "EXAMPLE_CODE", "vin": VIN}}
    assert Notification.restore(full, save_payloads=True).payload == full["payload"]
    assert Notification.restore(full, save_payloads=False).payload is None
    status = {**full, "source": "status_poll"}
    assert Notification.restore(status, save_payloads=True).payload["vin"] == REDACTED


def subscription_delivery(action="lockDoor", ref="fixture-request", status="SUCCESS", **fields):
    """Synthetic subscription notification with a GM history reference, never fetched."""
    url = f"https://na-mobile-api.gm.com:443/veh/cmd/v3/history/{action}/requests/{ref}"
    return {"data": {
        "eventCode": "SUBS_NOTFN", "serviceCode": "SILENT_PUSH", "vin": VIN,
        "type": action, "url": url, "status": status, "moreInfo": "true",
        "messageId": "fixture-message", "routeTo": "Dashboard", **fields,
    }}


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize(("command", "action"), [
    (Command.LOCK, "lockDoor"), (Command.UNLOCK, "unlockDoor"),
    (Command.START, "start"), (Command.START, "remotePreConditionEvStart"),
    (Command.STOP, "cancelStart"), (Command.HONK, "alert"), (Command.FLASH, "alert"),
    (Command.STOP_ALERT, "cancelAlert"), (Command.LOCK_TRUNK, "lockTrunk"),
    (Command.UNLOCK_TRUNK, "unlockTrunk"), (Command.STOP_CHARGING, "performStopCharging"),
    (Command.SET_LIMIT, "evTargetChargeLevelUpdate"), (Command.SET_LIMIT, "setTargetChargeLevel"),
])
async def test_subscription_completes_all_controls_without_a_read(hass, command, action, capture):
    with (
        network(expected_commands=1) as net,
        patch.object(VehicleClient, "command_status", AsyncMock()) as status_get,
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_INTERVAL", 0.01),
    ):
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass, save_notification_payloads=capture)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        owner = entry.runtime_data
        owner.data.capability.controls[command] = "eligible"
        before = owner.data.as_cache()
        net.commands.return_value = CommandReceipt(CommandStatus.IN_PROGRESS, "fixture-request", "https://example.invalid")
        await owner.async_send(command, 80 if command == Command.SET_LIMIT else None)
        assert owner.commands.pending is not None
        delivery = subscription_delivery(action)
        if action == "setTargetChargeLevel":
            delivery["data"]["url"] = delivery["data"]["url"].replace("/veh/cmd/", "/veh/ev/")
        listener.callback(delivery, "delivery", None)
        await hass.async_block_till_done()
        assert owner.commands.pending is None and owner.commands.monitor is None
        assert owner.command_result == f"{command}: {CommandStatus.COMPLETED}"
        registry = er.async_get(hass)
        entity = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_command_result")
        assert hass.states.get(entity).state == owner.command_result
        history = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_history")
        row = hass.states.get(history).attributes["notifications"][0]
        assert row["event_code"] == "SUBS_NOTFN" and row["service_code"] == "SILENT_PUSH"
        assert row["route_to"] == "Dashboard" and row["message_type"] == action
        assert row["kind"] == "command_response" and row["command"] == command.value
        assert row["command_status"] == CommandStatus.COMPLETED.value
        assert not row["refresh_triggered"] and row.get("payload") == (delivery if capture else None)
        assert owner.data.as_cache() == before
        assert len(events) == 1 and events[0].data["kind"] == "command_response"
        assert "fixture-request" not in str(events) and VIN not in str(events)
        listener.callback(subscription_delivery(action, status="FAILED"), "late", None)
        assert owner.command_result == f"{command}: {CommandStatus.COMPLETED}"
        if not capture:
            assert "fixture-request" not in str([item.stored() for item in owner.push.history.records])
        status_get.assert_not_awaited()
        net.reads.assert_awaited_once_with(VIN)


@pytest.mark.parametrize(("raw", "expected"), [
    ("SUCCESS", CommandStatus.COMPLETED), ("FAILED", CommandStatus.FAILED),
    ("CANCELLED", CommandStatus.CANCELED), ("PARTIAL_SUCCESS", CommandStatus.PARTIAL_SUCCESS),
])
async def test_early_subscription_matches_action_and_receipt_on_non_ev(hass, raw, expected):
    with network(expected_commands=1) as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        owner = entry.runtime_data
        owner.is_electric = False
        owner.data.capability.controls[Command.LOCK] = "eligible"

        async def submit(*args):
            listener.callback(subscription_delivery("unlockDoor", status="ERROR"), "wrong-type", None)
            listener.callback(subscription_delivery(status=raw), "matching", None)
            listener.callback(subscription_delivery(status="FAILED"), "repeat", None)
            return CommandReceipt(request_id="fixture-request")

        net.commands.side_effect = submit
        if expected in (CommandStatus.FAILED, CommandStatus.CANCELED):
            with pytest.raises(HomeAssistantError):
                await owner.async_send(Command.LOCK)
        else:
            await owner.async_send(Command.LOCK)
        assert owner.command_result == f"Lock doors: {expected}"
        assert owner.commands.pending is None and not owner.push.history.save_payloads


async def test_subscription_rejects_unmatched_or_ambiguous_payloads_and_never_replays(hass):
    with network(expected_commands=1) as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        owner = entry.runtime_data
        owner.data.capability.controls[Command.LOCK] = "eligible"
        net.commands.return_value = CommandReceipt(request_id="fixture-request")
        await owner.async_send(Command.LOCK)
        pending = owner.commands.pending
        valid = subscription_delivery()["data"]["url"]
        for index, fields in enumerate([
            {"action": "unlockDoor"}, {"type": "unlockDoor"}, {"ref": "fixture-request-suffix"},
            {"vin": VIN[:-1] + "8"}, {"vin": ""}, {"status": "PENDING"},
            {"status": "UNRECOGNIZED"}, {"status": None}, {"type": []}, {"error": "error"},
            {"requestId": "conflicting"}, {"eventCode": "other"}, {"serviceCode": "other"},
            {"url": None}, {"url": []}, {"url": valid.replace("https:", "http:")},
            {"url": valid.replace(".com:443", ".com.example.invalid:443")},
            {"url": valid.replace(":443", ":444")}, {"url": valid.replace("lockDoor", "unlockDoor")},
            {"url": valid + "?requestId=other"}, {"url": valid + "#fragment"},
            {"url": valid + "/extra"}, {"url": valid.replace("fixture-", "%66ixture-")},
        ]):
            listener.callback(subscription_delivery(**fields), f"bad-{index}", None)
            assert owner.commands.pending is pending
            assert "unconfirmed" in owner.command_result
        listener.callback(subscription_delivery(), "correct", None)
        assert owner.command_result == "Lock doors: completed (GM reported)"
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        restored = entry.runtime_data
        assert restored.command_result is None and restored.commands.pending is None
        row = restored.push.history.records[0].public()
        assert row["command_status"] == CommandStatus.COMPLETED and "payload" not in row
        saved = await history_store(hass, entry).async_load()
        for secret in (VIN, "fixture-request", "fixture-message", "https://"):
            assert secret not in str(saved)
        net.reads.assert_awaited_once_with(VIN)


async def test_subscription_requires_exact_references_and_recognizes_all_catalog_aliases():
    from custom_components.chevy_on_demand.command_push import subscription_reply
    from custom_components.chevy_on_demand.vehicle import COMMAND_NAMES

    for command in Command:
        for action in COMMAND_NAMES[command]:
            delivery = subscription_delivery(action)
            reply = subscription_reply(delivery, VIN)
            assert reply.matches(command, "fixture-request")
            assert not reply.matches(command, "fixture")
            data = delivery["data"]
            data["url"] = data["url"].replace(":443", "")
            assert subscription_reply(delivery, VIN) == reply
            data["requestId"] = reply.request_id
            assert subscription_reply(delivery, VIN) == reply
            del data["url"]
            assert subscription_reply(delivery, VIN) == reply
            del data["requestId"]
            assert subscription_reply(delivery, VIN) is None


@pytest.mark.parametrize("capture", [True, False])
async def test_target_immediate_reading_and_late_push_do_not_overwrite_each_other(hass, capture):
    with network(expected_commands=1) as net:
        entry = await login(hass, save_notification_payloads=capture)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        owner = entry.runtime_data
        owner.data.capability.controls[Command.SET_LIMIT] = "eligible"
        now = int(dt_util.utcnow().timestamp()) + 1
        net.commands.return_value = CommandReceipt(
            request_id="target-test",
            readings={"results": [{"utc": now, "tcl": 80, "cmode": "immediate", "soc": 61}]},
        )
        await owner.async_send(Command.SET_LIMIT, 90)
        registry = er.async_get(hass)
        result = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_command_result")
        target = registry.async_get_entity_id("number", DOMAIN, f"{VIN}_command_set_limit")
        assert float(hass.states.get(target).state) == 80
        assert hass.states.get(result).attributes["verification"] == "different reading"
        assert hass.states.get(result).attributes["requested_target"] == 90
        assert owner.data.metrics.charge_mode == "immediate"
        assert not owner.push.history.records
        saved = await snapshot_store(hass, entry.entry_id).async_load()
        assert saved["ev_source"] == "command_response"
        assert "target-test" not in str(saved)
        # A new battery reading does not establish the requested target.
        sample = {"vehicleId": "test-car", "utc": now + 1, "soc": 63}
        listener.callback(ev_delivery(sample, ref="target-test"), "confirmed", None)
        await hass.async_block_till_done()
        assert owner.commands.pending is None
        assert hass.states.get(result).attributes["verification"] == "different reading"
        listener.callback(ev_delivery(dict(sample, tcl=90, utc=now + 2)), "measurement", None)
        await hass.async_block_till_done()
        assert hass.states.get(result).attributes["verification"] == "observed"
        assert float(hass.states.get(target).state) == 90
        for late in ({"utc": now, "tcl": 70}, {"tcl": 70}):
            await owner.async_apply_command_readings({"results": [late]})
        assert owner.data.metrics.charge_limit == 90
        assert owner.data.metrics.battery == 63
        net.reads.assert_awaited_once_with(VIN)
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.data.metrics.charge_limit == 90
        assert entry.runtime_data.commands.charge_check is None


@pytest.mark.parametrize("capture", [False, True])
async def test_charge_now_button_passive_confirmation_after_poll_deadline(hass, capture):
    with (
        network(expected_commands=1) as net,
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_INTERVAL", 0.01),
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_TIMEOUT", 0.06),
        patch.object(VehicleClient, "command_status", AsyncMock(return_value=CommandPoll(CommandStatus.IN_PROGRESS))) as get,
    ):
        entry = await login(hass, save_notification_payloads=capture)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        owner = entry.runtime_data
        owner.data.capability.controls[Command.CHARGE_NOW] = "eligible"
        owner.async_update_listeners()
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        button = registry.async_get_entity_id("button", DOMAIN, f"{VIN}_command_charge_now")
        result = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_command_result")
        net.commands.return_value = CommandReceipt(CommandStatus.IN_PROGRESS, "fixture-request", "https://example.invalid")
        owner.push._state("reconnecting")
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
        net.commands.assert_awaited_once_with(VIN, Command.CHARGE_NOW, None)
        await asyncio.sleep(0.10)
        checks = get.await_count
        assert checks > 0
        await asyncio.sleep(0.03)
        assert get.await_count == checks and owner.commands.pending is not None
        owner.push._state("registered", True)
        reply = subscription_delivery("chargeOverride")
        reply["data"]["url"] = reply["data"]["url"].replace("/veh/cmd/", "/veh/ev/")
        listener.callback(reply, "outcome", None)
        assert owner.commands.pending is None
        assert owner.command_result == f"Charge now: {CommandStatus.COMPLETED}"
        assert hass.states.get(result).attributes["verification"] == "awaiting fresh telemetry"
        assert owner.data.metrics.charge_state is None
        sample = {"vehicleId": "test-car", "utc": dt_util.utcnow().timestamp() + 1, "soc": 64, "cstate": "ACTIVE"}
        listener.callback(ev_delivery(sample), "reading", None)
        await hass.async_block_till_done()
        assert hass.states.get(result).attributes["verification"] == "observed"
        assert owner.data.metrics.charge_state == "charging"
        assert owner.data.metrics.charge_limit is None
        net.reads.assert_awaited_once_with(VIN)


async def test_ev_no_status_link_expires_without_get_or_replay(hass):
    with (
        network(expected_commands=1) as net,
        patch("custom_components.chevy_on_demand.commands.EV_CONFIRMATION_TIMEOUT", 0.04),
        patch.object(VehicleClient, "command_status", AsyncMock()) as get,
    ):
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        owner = entry.runtime_data
        owner.data.capability.controls[Command.SET_LIMIT] = "eligible"
        net.commands.return_value = CommandReceipt(request_id="target-test")
        await owner.async_send(Command.SET_LIMIT, 80)
        await asyncio.wait_for(owner.commands.monitor, 1)
        listener.callback(ev_delivery(ref="target-test"), "late", None)
        assert owner.commands.pending is None
        assert "timed out" in owner.command_result
        assert owner.commands.charge_check.attributes()["verification"] == "unconfirmed"
        get.assert_not_awaited()


@pytest.mark.parametrize("capture", [False, True])
async def test_charge_now_status_confirms_measurement_without_retry(hass, capture):
    with (
        network(expected_commands=1) as net,
        patch("custom_components.chevy_on_demand.commands.COMMAND_STATUS_INTERVAL", 0.01),
        patch.object(VehicleClient, "command_status", AsyncMock()) as get,
    ):
        entry = await login(hass, save_notification_payloads=capture)
        owner = entry.runtime_data
        owner.push._state("reconnecting")
        owner.data.capability.controls[Command.CHARGE_NOW] = "eligible"
        net.commands.return_value = CommandReceipt(CommandStatus.IN_PROGRESS, "test", "https://example.invalid")
        get.return_value = CommandPoll(CommandStatus.COMPLETED, {
            "commandResponse": {"requestId": "test", "status": "SUCCESS", "body": {
                "results": [{"utc": dt_util.utcnow().timestamp() + 1, "cstate": "ACTIVE", "cmode": "delayed"}],
            }},
        })
        await owner.async_send(Command.CHARGE_NOW)
        await asyncio.wait_for(owner.commands.monitor, 1)
        assert owner.commands.charge_check.attributes()["verification"] == "observed"
        assert owner.data.metrics.charge_state == "charging"
        assert owner.data.metrics.charge_mode == "delayed"
        assert owner.data.metrics.battery == 65
        assert bool(owner.push.history.records) == capture
        get.assert_awaited_once()
        net.reads.assert_awaited_once_with(VIN)


def denied_ev_delivery(ref, code=403):
    delivery = ev_delivery(ref=ref, success=False)
    delivery["data"]["silentContent"] = json.dumps({
        "ref": ref, "success": False, "error": code, "message": "private response details",
    })
    return delivery


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("timing", ["early", "pending", "after_http_denial"])
async def test_charge_denial_summary_is_safe_even_after_http_403(hass, timing, capture):
    with network(expected_commands=1) as net:
        entry = await login(hass, save_notification_payloads=capture)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        owner = entry.runtime_data
        owner.data.capability.controls[Command.SET_LIMIT] = "eligible"
        sample = denied_ev_delivery("target-request")

        async def submit(*args):
            if timing == "early":
                listener.callback(sample, "early", None)
            if timing == "after_http_denial":
                raise CloudError(403, stage="ev_command")
            return CommandReceipt(request_id="target-request")

        net.commands.side_effect = submit
        if timing == "pending":
            await owner.async_send(Command.SET_LIMIT, 90)
            listener.callback(denied_ev_delivery("another-client"), "unrelated", None)
            assert owner.commands.pending is not None
            assert owner.push.history.records[0].command is None
        else:
            with pytest.raises(HomeAssistantError, match="403"):
                await owner.async_send(Command.SET_LIMIT, 90)
        if timing != "early":
            listener.callback(sample, "late", None)
        row = owner.push.history.records[0].public()
        assert row["gm_error_code"] == 403
        assert row["command_status"] == CommandStatus.FAILED
        assert ("payload" in row) == capture
        if timing == "pending":
            assert row["command"] == Command.SET_LIMIT
        else:
            assert "command" not in row
        assert owner.commands.pending is None and owner.commands.charge_check is None
        assert "403" in owner.command_result
        assert owner.data.metrics.charge_limit is None
        net.commands.assert_awaited_once()
        net.reads.assert_awaited_once_with(VIN)
        await owner.push.history.async_set_capture(False)
        assert await hass.config_entries.async_reload(entry.entry_id)
        restored = entry.runtime_data.push.history.records[0].public()
        assert restored["gm_error_code"] == 403
        assert "payload" not in restored
        saved = await history_store(hass, entry).async_load()
        for private in ("target-request", "private response details", VIN):
            assert private not in str(saved)


@pytest.mark.parametrize("code", ["401", 403, "private response", {"code": 403}, 403.0, True])
async def test_only_known_ev_denial_codes_reach_summaries(hass, code):
    with network() as net:
        entry = await login(hass)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        listener.callback(denied_ev_delivery("other", code), "unmatched", None)
        row = entry.runtime_data.push.history.records[0].public()
        assert row.get("gm_error_code") == {"401": 401, "403": 403}.get(str(code))
        assert "private response" not in str(row)


@pytest.mark.parametrize(("upgrade", "interrupt"), [(True, False), (True, True), (False, False)])
async def test_enroll_once_with_independent_listener(hass, upgrade, interrupt):
    """New and existing installations keep the original destination across reloads."""
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def enable(prefs, code):
        started.set()
        await proceed.wait()

    pending = push_api.Preferences(True, False, {"CHARGING": "disabled"}, {"CHARGING": "fixture-id"})
    confirmed = push_api.Preferences(True, True, {"CHARGING": "enabled"}, {"CHARGING": "fixture-id"})
    with network() as net, patch.object(push.Notifications, "enable_contact", AsyncMock(side_effect=enable)) as post:
        net.lookup.side_effect = [ABSENT, PRESENT if upgrade else pending, confirmed]
        entry = await login(hass, **{CONF_SAVE_PAYLOADS: upgrade})
        await asyncio.wait_for(net.clients.get(), 2)
        storage = push.push_store(hass, entry)
        if upgrade:
            stored = await storage.async_load()
            stored.pop("enrollment")
            await storage.async_save(stored)
            net.lookup.side_effect = [pending, confirmed]
            assert await hass.config_entries.async_reload(entry.entry_id)
            await asyncio.wait_for(net.clients.get(), 2)
        await asyncio.wait_for(started.wait(), 2)
        assert entry.runtime_data.push.connected
        assert (await storage.async_load())["enrollment"]["status"] == "interrupted"
        sensor = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_preferences")
        assert hass.states.is_state(sensor, "checking")
        if not interrupt:
            proceed.set()
            async with asyncio.timeout(2):
                while hass.states.is_state(sensor, "checking"):
                    await asyncio.sleep(0.01)
        # Reload during an in-flight upgrade models an interrupted POST.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        result = hass.states.get(sensor)
        assert result.state == ("interrupted" if interrupt else "verified")
        assert result.attributes["confirmed"] == ([] if interrupt else ["CHARGING"])
        assert "fixture-id" not in str((result, await storage.async_load()))
        assert net.lookup.await_count == (4 if upgrade and not interrupt else 3)
        post.assert_awaited_once_with(pending, "CHARGING")
        net.google.assert_awaited_once()
        net.register.assert_awaited_once()
        net.reads.assert_awaited_once()
        await hass.config_entries.async_unload(entry.entry_id)


async def test_upgrade_verified_enrollment_without_renewing_receiver(hass):
    """A 0.5.20 success gets one scope check. A later restart uses the new snapshot."""
    with network() as net, patch.object(push.Notifications, "enable_contact", AsyncMock()) as post:
        entry = await login(hass)
        await asyncio.wait_for(net.clients.get(), 2)
        storage = push.push_store(hass, entry)
        stored = await storage.async_load()
        stored["enrollment"] = {
            "status": "verified",
            "categories": {"EMER_ALERT": "scope_unverified", "TRIP_INSIGHT_INDIV": "not_listed"},
            "confirmed": [],
        }
        await storage.async_save(stored)
        before = push_api.Preferences(
            True, None, {"EMER_ALERT": "disabled", "TRIP_INSIGHT_INDIV": "not_listed"},
            {"EMER_ALERT": 456}, scopes={"EMER_ALERT": "Customer"}, contact_flags={"EMER_ALERT": False},
        )
        after = push_api.Preferences(
            True, None, {"EMER_ALERT": "enabled", "TRIP_INSIGHT_INDIV": "not_listed"},
            {"EMER_ALERT": 456}, scopes={"EMER_ALERT": "Customer"}, contact_flags={"EMER_ALERT": True},
        )
        catalog = push_api.Preferences(True, None, {"TRIP_INSIGHT_INDIV": "inactive"})
        net.lookup.side_effect = [before, after, catalog]
        sensor = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_preferences")
        for _ in range(2):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await asyncio.wait_for(net.clients.get(), 2)
            async with asyncio.timeout(2):
                while not hass.states.is_state(sensor, "verified"):
                    await asyncio.sleep(0.01)
            attrs = hass.states.get(sensor).attributes
            assert attrs["confirmed"] == ["EMER_ALERT"]
            assert attrs["categories"]["TRIP_INSIGHT_INDIV"] == "inactive"
            assert attrs["ha_contact_enabled"] == {"EMER_ALERT": True}
            assert attrs["scopes"]["EMER_ALERT"] == "Customer"
            assert attrs["catalog"] == "all"
        assert net.lookup.await_count == 5
        net.register.assert_awaited_once()
        net.google.assert_awaited_once()
        net.reads.assert_awaited_once()
        post.assert_awaited_once_with(before, "EMER_ALERT")
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("policy", [2, 3, 4])
async def test_diagnostic_upgrade_stays_read_only_across_reloads(hass, policy):
    """A saved receiver gets a fresh snapshot once without replacing its registration."""
    with network() as net, patch.object(push.Notifications, "enable_contact", AsyncMock()) as edit:
        entry = await login(hass)
        await asyncio.wait_for(net.clients.get(), 2)
        storage = push.push_store(hass, entry)
        record = await storage.async_load()
        record["enrollment"] = {"policy": policy, "status": "no_changes", "ev_status": "unavailable",
                                "categories": {"THEFT": "outside_active_list"}}
        await storage.async_save(record)
        active = push_api.Preferences(True, True, {"THEFT": "not_listed"})
        listing = push_api.Preferences(True, True, {"THEFT": "category_disabled"},
                                       details={"THEFT": {"ha_contact": "missing", "category_enabled": False}})
        net.lookup.side_effect = [active, listing]
        sensor = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{VIN}_notification_preferences")
        with (
            patch.object(VehicleClient, "_vehicle_token", AsyncMock(return_value="fixture")),
            patch.object(VehicleClient, "_ev_session", AsyncMock(side_effect=CloudError(403))) as session,
        ):
            for _ in range(2):
                assert await hass.config_entries.async_reload(entry.entry_id)
                await asyncio.wait_for(net.clients.get(), 2)
                async with asyncio.timeout(2):
                    while not hass.states.is_state(sensor, "no_changes"):
                        await asyncio.sleep(0.01)
                attributes = hass.states.get(sensor).attributes
                assert attributes["read_only"] is True
                assert attributes["catalog_details"]["THEFT"]["ha_contact"] == "missing"
                assert attributes["ev_error"] == {"stage": "ev_session", "reason": "http_error", "http_status": 403}
                assert entry.runtime_data.push.connected
            session.assert_awaited_once()
        edit.assert_not_awaited()
        net.google.assert_awaited_once()
        net.register.assert_awaited_once()
        assert net.lookup.await_count == 4
        net.reads.assert_awaited_once()
        await hass.config_entries.async_unload(entry.entry_id)


SECOND = Vehicle("1GC00000000005678", "2025 Chevrolet Equinox EV", "Chevrolet", "Equinox EV", True)


async def manage(hass, entry, selection, *, confirm=False):
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    flow_id = form["flow_id"]
    listing = await options.async_configure(flow_id, {"next_step": "garage"})
    assert listing["step_id"] == "vehicles"
    result = await options.async_configure(flow_id, {"vehicles": selection})
    if confirm:
        assert result["step_id"] == "confirm_remove"
        result = await options.async_configure(flow_id, {"confirm": True})
    await hass.async_block_till_done()
    return result


def registered(hass, entry, vin):
    return {
        row.unique_id: (row.entity_id, row.id, row.device_id)
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if row.unique_id.startswith(f"{vin}_")
    }


@pytest.mark.parametrize("capture", [False, True])
async def test_multi_vehicle_upgrade_preserves_automation_targets_and_routes_by_vin(hass, capture):
    with network() as net:
        entry = await login(hass, poll_interval_minutes=1440, save_notification_payloads=capture)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        identity = entry.unique_id, entry.entry_id, entry.data["device_id"]
        assert "additional_vehicles" not in entry.data
        registry = er.async_get(hass)
        battery = registry.async_get_entity_id("sensor", DOMAIN, f"{VIN}_battery")
        renamed = "sensor.existing_automation_battery"
        registry.async_update_entity(battery, new_entity_id=renamed)
        await hass.async_block_till_done()
        before = registered(hass, entry, VIN)
        listener.callback({"data": {"vin": VIN}}, "first", None)
        events = async_capture_events(hass, push.EVENT)
        with patch.object(VehicleClient, "vehicles", AsyncMock(return_value=[SECOND, CAR])):
            await manage(hass, entry, [SECOND.vin, VIN])
        listener2 = await asyncio.wait_for(net.clients.get(), 2)
        assert not listener.do_listen
        net.google.assert_awaited_once()
        net.register.assert_awaited_once()
        assert (entry.unique_id, entry.entry_id, entry.data["device_id"]) == identity
        assert entry.data["vin"] == VIN and len(entry.runtime_data.garage) == 2
        assert registered(hass, entry, VIN) == before
        other_ids = registered(hass, entry, SECOND.vin)
        other_battery, _, other_device = other_ids[f"{SECOND.vin}_battery"]
        assert other_device and other_device != before[f"{VIN}_battery"][2]
        assert [call.args[0] for call in net.reads.await_args_list] == [VIN, SECOND.vin]
        first = entry.runtime_data
        second = first.garage[SECOND.vin]
        assert first.client.auth is second.client.auth
        assert first.push.connected and second.push.connected and second.push.task is None
        assert first.update_interval == timedelta(days=1) and second.update_interval is None
        assert len(first.push.history.records) == 1 and not second.push.history.records
        now = dt_util.utcnow()
        payload = ev_delivery({"vehicleId": "fixture-second", "soc": 83, "utc": int(now.timestamp() * 1000)}, vin=SECOND.vin)
        listener2.callback(payload, "second", None)
        listener2.callback(payload, "second", None)
        listener2.callback({"data": {"vin": VIN, "other": SECOND.vin}}, "conflict", None)
        listener2.callback({"data": {"vin": "1GC00000000007890"}}, "unselected", None)
        listener2.callback({"data": {"notificationType": "completed"}}, "unknown", None)
        await hass.async_block_till_done()
        assert float(hass.states.get(renamed).state) == 65
        assert float(hass.states.get(other_battery).state) == 83
        assert len(events) == 1 and events[0].data["entity_id"] == second.push.entity_id
        assert len(first.push.history.records) == len(second.push.history.records) == 1
        assert ("payload" in second.push.history.records[0].public()) is capture
        form = await hass.config_entries.options.async_init(entry.entry_id)
        options = hass.config_entries.options
        polling = await options.async_configure(form["flow_id"], {"next_step": SECOND.vin})
        assert polling["step_id"] == "polling"
        await options.async_configure(form["flow_id"], {
            "poll_interval_minutes": 720, "digital_twin_enabled": True, "digital_twin_parked_minutes": 45,
        })
        await hass.async_block_till_done()
        assert first.update_interval == timedelta(days=1) and not first.twin.intervals
        assert second.update_interval == timedelta(hours=12) and second.twin.intervals["parked"] == 45
        assert await hass.config_entries.async_reload(entry.entry_id)
        await asyncio.wait_for(net.clients.get(), 2)
        await hass.async_block_till_done()
        assert registered(hass, entry, VIN) == before
        assert float(hass.states.get(other_battery).state) == 83
        assert len(entry.runtime_data.garage[SECOND.vin].push.history.records) == 1
        assert net.reads.await_count == 2
        with patch.object(VehicleClient, "vehicles", AsyncMock(return_value=[CAR, SECOND])):
            await manage(hass, entry, [VIN], confirm=True)
        await asyncio.wait_for(net.clients.get(), 2)
        assert registered(hass, entry, VIN) == before
        assert not registered(hass, entry, SECOND.vin)
        assert await second.push.history.store.async_load() is None
        assert await second._snapshot_store.async_load() is None
        assert not second.twin.intervals
        net.unregister.assert_not_called()
        await hass.config_entries.async_remove(entry.entry_id)
        net.unregister.assert_awaited_once()


async def test_multiple_vehicle_setup_command_and_primary_removal(hass):
    with (
        network(expected_commands=1) as net,
        patch.object(VehicleClient, "vehicles", AsyncMock(return_value=[CAR, SECOND])),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport({Command.LOCK: "eligible"}))),
    ):
        net.commands.return_value = CommandReceipt(CommandStatus.COMPLETED)
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        flow_id = flow["flow_id"]
        await hass.config_entries.flow.async_configure(flow_id, {"redirect": "fixture"})
        for invalid in ([], [VIN, VIN]):
            form = await hass.config_entries.flow.async_configure(flow_id, {"vin": invalid})
            assert form["errors"]["base"] == "invalid_vehicle"
        result = await hass.config_entries.flow.async_configure(flow_id, {"vin": [VIN, SECOND.vin]})
        await hass.async_block_till_done()
        entry = result["result"]
        await asyncio.wait_for(net.clients.get(), 2)
        first = entry.runtime_data
        second = first.garage[SECOND.vin]
        before = registered(hass, entry, SECOND.vin)
        button = before[f"{SECOND.vin}_command_lock"][0]
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
        net.commands.assert_awaited_once_with(SECOND.vin, Command.LOCK, None)
        assert first.command_result is None and second.command_result
        assert first.push.connected and second.push.connected
        await manage(hass, entry, [SECOND.vin], confirm=True)
        await asyncio.wait_for(net.clients.get(), 2)
        assert entry.runtime_data.vin == SECOND.vin
        assert await first._snapshot_store.async_load() is None
        assert await second._snapshot_store.async_load()
        assert registered(hass, entry, SECOND.vin) == before
        assert not registered(hass, entry, VIN)
        net.register.assert_awaited_once()
        net.unregister.assert_not_called()
        await hass.config_entries.async_remove(entry.entry_id)
        net.unregister.assert_awaited_once()


async def test_manage_garage_outage_and_cancel_never_remove_devices(hass):
    with network():
        entry = await login(hass, push_enabled=False)
        initial = registered(hass, entry, VIN)
        options = hass.config_entries.options
        with patch.object(VehicleClient, "vehicles", AsyncMock(side_effect=CloudError(status=503))):
            form = await options.async_init(entry.entry_id)
            result = await options.async_configure(form["flow_id"], {"next_step": "garage"})
            assert result["reason"] == "garage_unavailable"
        with patch.object(VehicleClient, "vehicles", AsyncMock(return_value=[SECOND])):
            result = await manage(hass, entry, [SECOND.vin])
            assert result["step_id"] == "confirm_remove"
            form = await options.async_configure(result["flow_id"], {"confirm": False})
            assert form["step_id"] == "vehicles"
            options.async_abort(form["flow_id"])
        assert registered(hass, entry, VIN) == initial
        assert list(entry.runtime_data.garage) == [VIN]
        await hass.config_entries.async_remove(entry.entry_id)


async def test_mixed_garage_restricts_discovery_and_ev_controls(hass):
    discover = VehicleClient.vehicles
    gas = Vehicle(SECOND.vin, "Fixture gas vehicle", "Chevrolet", "Fixture", False)
    with network() as net:
        entry = await login(hass, push_enabled=False)
        owner = entry.runtime_data
        # Exercise the real GM garage filter with synthetic account grants.
        owner.client.auth.authorized_vins = [VIN, gas.vin]
        other = "1GC00000000008910"
        records = {"vehicles": [
            {"vin": VIN, "isElectric": True},
            {"vin": gas.vin, "isElectric": False},
            {"vin": other, "isElectric": True},
        ]}
        with (
            patch.object(VehicleClient, "vehicles", discover),
            patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value=records)),
        ):
            options = hass.config_entries.options
            flow = await options.async_init(entry.entry_id)
            form = await options.async_configure(flow["flow_id"], {"next_step": "garage"})
            selector = form["data_schema"].schema["vehicles"]
            assert {row["value"] for row in selector.config["options"]} == {VIN, gas.vin}
            await options.async_configure(flow["flow_id"], {"vehicles": [VIN, gas.vin]})
            await hass.async_block_till_done()
        garage = entry.runtime_data.garage
        extra = registered(hass, entry, gas.vin)
        assert f"{gas.vin}_fuel_level" in extra
        assert f"{gas.vin}_battery" not in extra
        assert f"{gas.vin}_refresh_ev_telemetry" not in extra
        assert f"{gas.vin}_last_reported_location" not in extra
        net.reads.assert_awaited_once_with(VIN)
        garage[gas.vin].record_retry(CloudError(status=429))
        assert garage[VIN].in_cooldown
        assert other not in garage
        net.google.assert_not_called()
        await hass.config_entries.async_remove(entry.entry_id)


async def test_multi_vehicle_cabin_target_is_local_and_survives_reload(hass):
    with (
        network(expected_commands=1) as net,
        patch.object(VehicleClient, "vehicles", AsyncMock(return_value=[CAR, SECOND])),
        patch.object(VehicleClient, "capabilities", AsyncMock(return_value=ControlSupport(
            {Command.START: "eligible"}, {"remotePreConditionEvStart": "eligible"},
        ))),
    ):
        net.commands.return_value = CommandReceipt(CommandStatus.COMPLETED)
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        flow_id = flow["flow_id"]
        await hass.config_entries.flow.async_configure(flow_id, {"redirect": "fixture"})
        result = await hass.config_entries.flow.async_configure(flow_id, {
            "vin": [VIN, SECOND.vin], "push_enabled": False, "temperature_unit": "°C",
        })
        await hass.async_block_till_done()
        entry = result["result"]
        select = registered(hass, entry, SECOND.vin)[f"{SECOND.vin}_start_climate_temperature"][0]
        await hass.services.async_call(
            "select", "select_option", {"entity_id": select, "option": "22 °C"}, blocking=True,
        )
        await hass.async_block_till_done()
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.cabin_temperature_c is None
        second = entry.runtime_data.garage[SECOND.vin]
        assert second.cabin_temperature_c == 22
        await second.async_send(Command.START)
        net.commands.assert_awaited_once_with(SECOND.vin, Command.START, None, cabin_temperature_c=22)
        await hass.config_entries.async_remove(entry.entry_id)


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("code,label", [
    ("EV_CHARGE_START", "charging.started"), ("EV_CHARGE_COMPLETE", "completed"),
])
async def test_charge_code_automation_without_notification_type(hass, capture, code, label):
    with network() as net:
        events = async_capture_events(hass, push.EVENT)
        entry = await login(hass, save_notification_payloads=capture)
        listener = await asyncio.wait_for(net.clients.get(), 2)
        receiver = entry.runtime_data.push
        assert receiver.attributes["reconnect_count"] == 0
        receiver._state("reconnecting")
        receiver._state("registered", True)
        receiver._state("registered", True)
        assert receiver.attributes["reconnect_count"] == 1

        payload = {"data": {"vin": VIN, "eventCode": code, "serviceCode": code}}
        listener.callback({"data": {"vin": VIN[:-1] + "5", "eventCode": code}}, "foreign", None)
        listener.callback(payload, "charge", None)
        listener.callback(payload, "charge", None)
        await hass.async_block_till_done()
        assert net.reads.await_count == 2  # Initial read and one matching hint.
        assert len(events) == 2 and events[0].data["vehicle_match"] == "other"
        assert events[1].data == {
            "entity_id": receiver.entity_id, "config_entry_id": entry.entry_id,
            "alert_type": label, "kind": "charging_hint", "vehicle_match": "matched",
        }
        assert await hass.config_entries.async_reload(entry.entry_id)
        row = entry.runtime_data.push.history.records[0].public()
        assert row["alert_type"] == label and row["event_code"] == row["service_code"] == code
        assert row.get("payload") == (payload if capture else None)
        assert len(events) == 2


async def test_charge_labels_require_unambiguous_codes():
    from custom_components.chevy_on_demand.notifications import notification_type

    assert notification_type({"data": {"serviceCode": "EV_CHARGE_COMPLETE"}}) == "completed"
    assert notification_type({"data": {"body": "EV_CHARGE_START"}}) is None
    assert notification_type({"data": {"eventCode": ["EV_CHARGE_START"]}}) is None
    assert notification_type({"eventCode": "EV_CHARGE_START", "serviceCode": "EV_CHARGE_COMPLETE"}) is None
