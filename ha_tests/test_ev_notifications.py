"""Synthetic GM One charging preference requests. No vehicle or phone is involved."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest

from custom_components.chevy_on_demand import ev_notifications as alerts
from custom_components.chevy_on_demand.enrollment import Enrollment, needs_enrollment
from custom_components.chevy_on_demand.ev_session import EVSession
from custom_components.chevy_on_demand.http import CloudError
from custom_components.chevy_on_demand.notification_preferences import Preferences
from custom_components.chevy_on_demand.push_api import Notifications
from custom_components.chevy_on_demand.vehicle import VehicleClient

VIN = "1GC00000000001234"
DEVICE = str(uuid4())
PERSON = "fictional-person"
CAR = "synthetic-car"
STARTED = "charging.started"


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """No adapters used."""


def settings(enabled=False):
    return {"success": True, "results": [
        {"notificationType": key, "contacts": [{"contactNumber": DEVICE, "isEnabled": flag}]}
        for key, flag in [(STARTED, enabled), ("plugin", False), ("general.news", False), ("aborted", True)]
    ]}


def client_api():
    client = VehicleClient(SimpleNamespace(device_id=DEVICE, session=object()))
    client._vehicle_token = AsyncMock(return_value="mobile")
    session = EVSession.from_response({"results": [{
        "loginResponse": {"token": "opaque"},
        "getVehicleChargingMetricsResponse": {"vehicleId": CAR},
        "getLoginInfoResponse": {"personId": PERSON, "relatedVehicles": [{"vehicleId": CAR, "vin": VIN}]},
    }]}, VIN, "fixture")
    assert PERSON not in repr(session) and PERSON not in str(session.diagnostics())
    client._store_session(VIN, session)
    return Notifications(client, VIN)


def enrollment():
    coordinator = SimpleNamespace(is_electric=True, request_lock=asyncio.Lock(), in_cooldown=False,
                                  record_retry=Mock())
    return Enrollment(SimpleNamespace(coordinator=coordinator, notify=None, update_preferences=Mock(),
                                      store=SimpleNamespace(async_save=AsyncMock())))


def charging():
    return Preferences(True, True, {"CHARGING": "enabled"}, contact_flags={"CHARGING": True})


@pytest.mark.asyncio
async def test_read_enable_verify_one_ev_contact_and_restore():
    api = client_api()
    record = {}
    manager = enrollment()
    with patch.object(alerts, "request_json", AsyncMock(side_effect=[settings(), {}, settings(True)])) as send:
        await manager.run(record, api, charging())
    assert manager.status == manager.ev_status == "verified"
    assert manager.ev_confirmed == [STARTED]
    get, post, check = send.await_args_list
    assert get.args[1] == check.args[1] == "GET"
    assert get.args[2].endswith("/vehicle/getVehicleNotificationSettings")
    assert get.kwargs["params"]["contactType"] == "push"
    assert get.kwargs["params"]["contactValue"] == DEVICE
    assert post.args[1] == "POST" and post.args[2].endswith("/vehicle/setVehicleNotificationSettings")
    data = post.kwargs["data"]
    assert data["vehicleId"] == CAR and data["personId"] == PERSON
    assert json.loads(data["contactSettings"]) == [
        {"notificationType": STARTED, "contactNumber": DEVICE, "contactIsEnabled": True}
    ]
    assert manager.ev_alerts["plugin"] == manager.ev_alerts["general.news"] == "disabled"
    assert not needs_enrollment(record)
    assert all(value not in str(record) for value in (PERSON, CAR, DEVICE, VIN, "opaque", "mobile"))
    other = enrollment()
    other.restore(record)
    assert other.summary() == manager.summary()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["phone", "shared", "vehicle", "person", "device", "vin", "failed"])
async def test_ev_rejects_mixed_destinations_and_foreign_responses(problem):
    response = settings()
    row = response["results"][0]
    if problem == "phone":
        row["contacts"][0]["contactNumber"] = str(uuid4())
    elif problem == "shared":
        row["contacts"].append({"contactNumber": "other", "isEnabled": True})
    elif problem == "failed":
        response["success"] = False
    else:
        row[{"vehicle": "vehicleId", "person": "personId", "device": "deviceId", "vin": "vin"}[problem]] = "other"
    manager = enrollment()
    with patch.object(alerts, "request_json", AsyncMock(return_value=response)) as send:
        await manager.run({}, client_api(), charging())
    assert manager.ev_status == "unavailable"
    assert send.await_count == 1 and send.await_args.args[1] == "GET"


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [TimeoutError(), CloudError(429), {}, {"personId": "different"}])
async def test_uncertain_ev_change_is_not_replayed(result):
    record = {}
    manager = enrollment()
    replies = [settings(), result, settings()]
    with patch.object(alerts, "request_json", AsyncMock(side_effect=replies)) as send:
        await manager.run(record, client_api(), charging())
    assert manager.status == manager.ev_status == "unverified"
    assert not needs_enrollment(record)
    assert sum(call.args[1] == "POST" for call in send.await_args_list) == 1
    if isinstance(result, CloudError):
        manager.push.coordinator.record_retry.assert_called_once()


@pytest.mark.asyncio
async def test_never_set_reminder_news_unknown_or_unread_alert():
    ev = alerts.EVNotifications(client_api())
    with patch.object(alerts, "request_json", AsyncMock(return_value=settings())) as send:
        with pytest.raises(CloudError):
            await ev.enable(STARTED)
        await ev.lookup()
        for code in ("plugin", "general.news", "unknown", "aborted", "completed"):
            with pytest.raises(CloudError):
                await ev.enable(code)
        assert send.await_count == 1


@pytest.mark.asyncio
async def test_missing_ev_identity_leaves_charging_read_only():
    api = client_api()
    response = {"results": [{
        "loginResponse": {"token": "opaque"},
        "getVehicleChargingMetricsResponse": {"vehicleId": CAR},
        "getLoginInfoResponse": {"personId": PERSON, "vin": "other"},
    }]}
    session = EVSession.from_response(response, VIN, "fixture")
    assert session.person_id is None and session.vehicle_id == CAR
    api.client._store_session(VIN, session)
    manager = enrollment()
    with patch.object(alerts, "request_json", AsyncMock()) as send:
        await manager.run({}, api, charging())
    send.assert_not_awaited()
    assert manager.ev_status == "unavailable"
    assert manager.categories["CHARGING"] == "enabled"
