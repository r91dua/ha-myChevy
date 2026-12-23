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
DEVICE = "a" + str(uuid4())[1:]  # Ensure the uppercase fixture always differs.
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
    client = VehicleClient(SimpleNamespace(device_id=DEVICE, session=object(), mobile_generation=0))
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


def previous_record():
    return {"enrollment": {"policy": 2, "status": "no_changes", "categories": {"CHARGING": "enabled"},
                           "ev_status": "unavailable"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["normal", "value_only", "no_success", "uppercase"])
async def test_0521_ev_review_read_only_even_when_an_alert_is_off(variant):
    response = settings()
    if variant == "value_only":
        contact = response["results"][0]["contacts"][0]
        contact["contactValue"] = contact.pop("contactNumber")
    if variant == "uppercase":
        response["results"][0]["contacts"][0]["contactNumber"] = DEVICE.upper()
    if variant == "no_success":
        del response["success"]
    manager = enrollment()
    record = previous_record()
    with patch.object(alerts, "request_json", AsyncMock(return_value=response)) as send:
        await manager.run(record, client_api(), charging())
        assert send.await_count == 1 and send.await_args.args[1] == "GET"
    assert manager.ev_status == "checked" and manager.ev_error == {}
    assert manager.ev_alerts[STARTED] == "disabled"
    assert manager.ev_confirmed == [] and not needs_enrollment(record)
    assert all(value not in str(record) for value in (PERSON, CAR, DEVICE, VIN))
    if variant != "normal":
        with pytest.raises(CloudError):
            alerts.alert_states(response, (PERSON, CAR, DEVICE), VIN)


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "stage", "reason"), [
    (CloudError(403, reason="secret-value"), "lookup", "http_error"),
    (CloudError(429), "lookup", "http_error"),
    (TimeoutError("secret-value"), "lookup", "transport"),
    (ValueError("secret-value"), "lookup", "unexpected_error"),
    ({"success": False, "message": "secret-value"}, "response", "ev_preferences_failed"),
    ({"success": True, "results": None}, "contacts", "invalid_results"),
    ({"success": True, "results": []}, "contacts", "no_known_alerts"),
])
async def test_error_projection_and_restore(error, stage, reason):
    record = previous_record()
    manager = enrollment()
    with patch.object(alerts, "request_json", AsyncMock(side_effect=[error])) as send:
        await manager.run(record, client_api(), charging())
        assert send.await_count == 1 and send.await_args.args[1] == "GET"
    assert manager.ev_status == "unavailable"
    assert manager.ev_error["stage"] == stage and manager.ev_error["reason"] == reason
    if isinstance(error, CloudError):
        assert manager.ev_error["http_status"] == error.status
    assert "secret-value" not in str((record, manager.summary(), manager.push.store.async_save.await_args))
    restored = enrollment()
    restored.restore(record)
    assert restored.summary() == manager.summary()
    record["enrollment"]["ev_error"].update(reason="secret-value", http_status="secret-value")
    record["enrollment"]["catalog_details"] = {"THEFT": {"ha_contact": "secret-value", "raw": PERSON}}
    restored.restore(record)
    assert "secret-value" not in str(restored.summary()) and PERSON not in str(restored.summary())


@pytest.mark.asyncio
async def test_read_only_guard_and_session_failure():
    api = client_api()
    with patch.object(alerts, "request_json", AsyncMock(return_value=settings())) as send:
        ev = alerts.EVNotifications(api, read_only=True)
        await ev.lookup()
        with pytest.raises(CloudError):
            await ev.enable(STARTED)
        assert send.await_count == 1
        api.client._ev_session = AsyncMock(side_effect=CloudError(403))
        manager = enrollment()
        await manager.run(previous_record(), api, charging())
        assert manager.ev_error == {"stage": "ev_session", "reason": "http_error", "http_status": 403}
        assert send.await_count == 1


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("contactNumber", "different-device", "contact_number_mismatch"),
    ("contactValue", "different-device", "contact_value_mismatch"),
    ("contactType", "SMS", "not_push"),
    ("contactNumber", None, "missing_contact_number"),
])
@pytest.mark.asyncio
async def test_read_only_review_rejects_conflicting_contact_fields(field, value, reason):
    manager = enrollment()
    response = settings()
    response["results"][0]["contacts"][0][field] = value
    with patch.object(alerts, "request_json", AsyncMock(return_value=response)) as send:
        await manager.run(previous_record(), client_api(), charging())
    assert send.await_count == 1 and send.await_args.args[1] == "GET"
    assert manager.ev_status == "partial"
    assert manager.ev_alerts[STARTED] == "unverified"
    assert manager.ev_alerts["aborted"] == "enabled"
    assert manager.ev_contact_checks[STARTED]["issue"] == reason
    assert manager.ev_error == {"stage": "contacts", "reason": reason}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["contactValue", "deviceId"])
@pytest.mark.parametrize("number", [812345, "812345", None])
async def test_0522_review_matches_uuid_on_same_contact_only(key, number):
    response = settings()
    contact = response["results"][0]["contacts"][0]
    contact.update(contactNumber=number, **{key: DEVICE.upper()})
    manager = enrollment()
    record = previous_record()
    record["enrollment"]["policy"] = 3
    prefs = Preferences(True, True, {"CHARGING": "enabled"}, {"CHARGING": 812345})
    with patch.object(alerts, "request_json", AsyncMock(return_value=response)) as send:
        await manager.run(record, client_api(), prefs)
        assert send.await_count == 1 and send.await_args.args[1] == "GET"
    assert manager.read_only and manager.ev_status == "checked" and manager.ev_error == {}
    assert manager.ev_alerts[STARTED] == "disabled" and not manager.ev_confirmed
    check = manager.ev_contact_checks[STARTED]
    assert check["matched_by"] == ("contact_value" if key == "contactValue" else "device_id")
    if number is not None:
        assert check["number_matches_charging_id"] is True
    assert not needs_enrollment(record)
    restored = enrollment()
    restored.restore(record)
    assert manager.summary() == restored.summary()
    for value in ("812345", DEVICE, DEVICE.upper(), PERSON, CAR, VIN):
        assert value not in str((record, restored.summary(), manager.push.store.async_save.await_args))
    with pytest.raises(CloudError):
        alerts.alert_states(response, (PERSON, CAR, DEVICE), VIN)


@pytest.mark.asyncio
async def test_0523_upgrade_reads_all_ev_flags_without_changing_any_contact():
    contact_id, phone_id = str(uuid4()), str(uuid4())
    directory = {"notificationTypes": [{
        "code": "CHARGING", "enabled": True, "notificationTypeCategory": "Customer",
        "contactMechanisms": [{"category": "MYBRAND_MOBILE_APP", "contactMechanismDetails": [
            {"address": str(uuid4()), "customerIssName": "Phone", "id": phone_id, "receiveNotfn": True},
            {"address": DEVICE, "customerIssName": "Home Assistant", "id": contact_id, "receiveNotfn": True},
        ]}],
    }]}
    flags = {code: bool(index % 2) for index, code in enumerate(alerts.EV_ALERTS)}
    response = {"success": True, "results": [
        {"notificationType": code, "contacts": [
            {"contactNumber": contact_id, "contactValue": DEVICE, "isEnabled": enabled}
        ]} for code, enabled in flags.items()
    ]}
    manager = enrollment()
    record = previous_record()
    record["enrollment"].update(policy=4, read_only=True,
                                ev_error={"stage": "contacts", "reason": "contact_number_mismatch"})
    assert needs_enrollment(record)
    api = client_api()
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    with (
        patch("custom_components.chevy_on_demand.push_api.request_json", AsyncMock(return_value=directory)) as lookup,
        patch.object(alerts, "request_json", AsyncMock(return_value=response)) as send,
    ):
        await manager.run(record, api, None)
    assert [call.args[1] for call in lookup.await_args_list] == ["GET", "GET"]
    assert [call.args[1] for call in send.await_args_list] == ["GET"]
    assert manager.read_only and manager.status == "no_changes"
    assert manager.ev_status == "checked" and not manager.ev_error
    assert manager.ev_alerts == {code: "enabled" if flag else "disabled" for code, flag in flags.items()}
    assert not manager.confirmed and not manager.ev_confirmed
    for code in flags:
        check = manager.ev_contact_checks[code]
        assert check["matched_by"] == "contact_value" and check["number_matches_charging_id"] is True
    assert not needs_enrollment(record)
    restored = enrollment()
    restored.restore(record)
    assert restored.summary() == manager.summary()
    for value in (DEVICE, contact_id, phone_id, PERSON, CAR, VIN):
        assert value not in str((record, restored.summary(), manager.push.store.async_save.await_args))
    # An enrollment pass must still reject this format even with the correct ID.
    with pytest.raises(CloudError):
        alerts.alert_states(response, (PERSON, CAR, DEVICE), VIN, charging_id=contact_id)


@pytest.mark.parametrize("case", ["missing_value", "device_only", "phone", "wrong_id", "no_id", "conflict", "mixed"])
def test_directory_uuid_requires_both_matches_on_one_contact(case):
    directory_id, phone = str(uuid4()), str(uuid4())
    response = settings()
    contacts = response["results"][0]["contacts"]
    contact = contacts[0]
    contact.update(contactNumber=directory_id, contactValue=DEVICE)
    if case in ("missing_value", "device_only"):
        del contact["contactValue"]
        if case == "device_only":
            contact["deviceId"] = DEVICE
    elif case == "phone":
        contact["contactValue"] = phone
    elif case == "wrong_id":
        contact["contactNumber"] = phone
    elif case == "no_id":
        directory_id = None
    elif case == "conflict":
        contact["deviceId"] = phone
    elif case == "mixed":
        contacts.append({"contactValue": phone, "isEnabled": True})
    states = alerts.alert_states(response, (PERSON, CAR, DEVICE), VIN, read_only=True, charging_id=directory_id)
    assert states[STARTED] == "unverified"
    assert states["aborted"] == "enabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["other_uuid", "directory_id", "phone", "mixed", "conflict", "duplicate"])
async def test_no_device_proof_never_reports_contact_delivery(case):
    response = settings()
    row = response["results"][0]
    phone = str(uuid4())
    contact = row["contacts"][0]
    contact["contactNumber"] = 812345
    if case == "other_uuid":
        contact.update(contactNumber=phone, contactValue=DEVICE)
    elif case == "phone":
        contact["contactValue"] = phone
    elif case == "mixed":
        contact["contactValue"] = DEVICE
        row["contacts"].append({"contactNumber": phone, "isEnabled": True})
    elif case == "conflict":
        contact.update(contactValue=DEVICE, deviceId=phone)
    elif case == "duplicate":
        contact["contactValue"] = DEVICE
        response["results"].append(row)
    manager = enrollment()
    record = previous_record()
    record["enrollment"]["policy"] = 3
    prefs = Preferences(True, True, {"CHARGING": "enabled"}, {"CHARGING": "812345"})
    with patch.object(alerts, "request_json", AsyncMock(return_value=response)) as send:
        await manager.run(record, client_api(), prefs)
        assert send.await_count == 1 and send.await_args.args[1] == "GET"
    assert manager.ev_status == "partial"
    assert manager.ev_alerts[STARTED] in ("unverified", "ambiguous")
    assert manager.ev_alerts["aborted"] == "enabled"
    assert manager.ev_contact_checks[STARTED]["issue"] == manager.ev_error["reason"]
    assert phone not in str(record) and "812345" not in str(record)
    if case == "directory_id":
        assert manager.ev_contact_checks[STARTED]["number_matches_charging_id"] is True


@pytest.mark.asyncio
async def test_all_contacts_unverified_and_restore_filters_details():
    response = settings()
    for row in response["results"]:
        row["contacts"][0]["contactNumber"] = 924681
    manager = enrollment()
    record = previous_record()
    record["enrollment"]["policy"] = 3
    with patch.object(alerts, "request_json", AsyncMock(return_value=response)) as send:
        await manager.run(record, client_api(), charging())
        assert send.await_count == 1 and send.await_args.args[1] == "GET"
    assert manager.ev_status == "unavailable" and manager.ev_alerts == {}
    assert manager.ev_contact_checks[STARTED]["contact_number"] == "numeric"
    assert manager.ev_contact_checks[STARTED]["contact_value"] == "missing"
    assert manager.ev_contact_checks[STARTED]["matched_by"] == "none"
    assert "924681" not in str(record)
    checks = record["enrollment"]["ev_contact_checks"]
    checks["private-label"] = {"issue": "multiple_contacts"}
    checks[STARTED].update(contact_number=DEVICE, issue=PERSON, arbitrary=CAR, number_matches_charging_id=VIN)
    restored = enrollment()
    restored.restore(record)
    for private in (DEVICE, PERSON, VIN, CAR, "private-label"):
        assert private not in str(restored.summary())
