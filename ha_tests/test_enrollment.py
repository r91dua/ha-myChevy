"""Synthetic directories with a personal phone and a separate HA installation."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest

from custom_components.chevy_on_demand import push_api
from custom_components.chevy_on_demand.enrollment import Enrollment
from custom_components.chevy_on_demand.http import CloudError
from custom_components.chevy_on_demand.notification_preferences import CATEGORIES, preferences

VIN = "1GC00000000001234"
TRIP = "TRIP_INSIGHT_INDIV"
DEVICE = str(uuid4())


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """No adapters used."""


def directory(*enabled):
    rows = []
    for code in (TRIP, "CHARGING", "MARKETING", "OFFERS", "LOCATION_MASK", "UNRECOGNIZED"):
        rows.append({
            "code": code, "enabled": True, "notificationTypeCategory": "Vehicle", "vin": VIN,
            "ContactMechanisms": [{"category": "MYBRAND_MOBILE_APP", "ContactMechanismDetails": [
                {"address": "other-installation", "customerIssName": "Phone",
                 "id": "private-phone-id", "receiveNotfn": True},
                {"address": DEVICE.upper(), "customerIssName": "Home Assistant",
                 "id": 123, "receiveNotfn": code in enabled},
            ]}],
        })
    return {"NotificationTypes": rows}


def parse(data):
    return preferences(data, DEVICE, VIN, "profile")


def receiver():
    return SimpleNamespace(store=SimpleNamespace(async_save=AsyncMock()), notify=Mock(),
                           coordinator=SimpleNamespace(in_cooldown=False, record_retry=Mock()),
                           update_preferences=Mock())


@pytest.mark.parametrize(("change", "reason"), [
    ({"notificationTypeCategory": "Customer"}, "scope_unverified"),
    ({"notificationTypeCategory": None}, "scope_unverified"),
    ({"vin": VIN[:-1] + "5"}, "scope_unverified"),
    ({"enabled": False}, "category_disabled"),
    ({"enabled": None}, "category_unknown"),
    ({"status": "INACTIVE"}, "inactive"),
    ({"ContactMechanisms": []}, "no_ha_contact"),
])
def test_no_broad_activation(change, reason):
    data = directory()
    data["NotificationTypes"][0].update(change)
    prefs = parse(data)
    assert prefs.states[TRIP] == reason and TRIP not in prefs.ids


@pytest.mark.parametrize("case", ["duplicate", "alias", "other_channel", "no_id", "two_rows",
                                  "invalid_id", "unknown_flag", "name_only", "phone_only"])
def test_require_unique_device_contact(case):
    data = directory()
    row = data["NotificationTypes"][0]
    mechanisms = row["ContactMechanisms"]
    contacts = mechanisms[0]["ContactMechanismDetails"]
    phone, ha = contacts
    if case == "duplicate":
        contacts.append({**ha, "id": 321})
    elif case == "alias":
        phone["id"] = "00123"
    elif case == "other_channel":
        mechanisms.append({"category": "EMAIL", "ContactMechanismDetails": [{"id": "123"}]})
    elif case == "no_id":
        del ha["id"]
    elif case == "two_rows":
        data["NotificationTypes"].append(deepcopy(row))
    elif case == "invalid_id":
        ha["id"] = True
    elif case == "unknown_flag":
        del ha["receiveNotfn"]
    elif case == "name_only":
        ha["address"] = "different-device"
    else:
        contacts.pop()
    prefs = parse(data)
    assert TRIP not in prefs.ids
    assert prefs.states[TRIP] in ("unknown", "ambiguous", "no_ha_contact")


@pytest.mark.asyncio
async def test_app_request_and_independent_readback():
    api = push_api.Notifications(SimpleNamespace(auth=SimpleNamespace(session=object(), device_id=DEVICE)), VIN)
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    enrollment = Enrollment(receiver())
    record = {}
    with patch.object(push_api, "request_json", AsyncMock(side_effect=[
        directory(), {}, directory(TRIP), {}, directory(TRIP, "CHARGING")
    ])) as request:
        await enrollment.run(record, api, None)
        calls = request.await_args_list
        assert [call.args[1] for call in calls] == ["GET", "POST", "GET", "POST", "GET"]
        for call, code in zip(calls[1::2], (TRIP, "CHARGING"), strict=True):
            assert call.args[2] == f"{push_api.BASE}/customers/profile/notificationTypes/{code}"
            assert call.kwargs["json"] == {
                "enabled": True, "vin": VIN, "PatchContactMechanisms": [
                    {"ContactMechanismDetails": [{"id": 123, "receiveNotfn": True}]}
                ],
            }
        assert enrollment.status == "verified"
        assert enrollment.confirmed == [TRIP, "CHARGING"]
        assert enrollment.categories[TRIP] == "enabled"
        assert set(enrollment.categories) == set(CATEGORIES)
        assert enrollment.categories["LOCATION_ALERTS"] == "not_listed"
        for private in ("private-phone-id", DEVICE, "profile", "other-installation", "123", VIN):
            assert private not in str(record)
            assert private not in repr(parse(directory()))


@pytest.mark.asyncio
async def test_reject_cross_receiver_reuse_and_unknown_codes():
    api = push_api.Notifications(SimpleNamespace(auth=SimpleNamespace(device_id=DEVICE)), VIN)
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    with patch.object(push_api, "request_json", AsyncMock()) as request:
        for code in ("MARKETING", "../unexpected", "EV", TRIP):
            with pytest.raises(CloudError):
                await api.enable_contact(parse(directory(TRIP)), code)
        with pytest.raises(CloudError):
            await api.enable_contact(preferences(directory(), DEVICE, VIN, "different-profile"), TRIP)
        for field in ("device", "vin"):
            with patch.object(api, field, "changed"), pytest.raises(CloudError):
                await api.enable_contact(parse(directory()), TRIP)
        request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["phone", "unchanged", "wrong_id", "stale", "rate_limit", "timeout", "storage"])
async def test_stop_on_uncertain_write_or_changed_phone(case):
    push = receiver()
    enrollment = Enrollment(push)
    record = {}
    after = directory() if case == "unchanged" else directory(TRIP)
    phone, ha = after["NotificationTypes"][0]["ContactMechanisms"][0]["ContactMechanismDetails"]
    if case == "phone":
        phone["receiveNotfn"] = False
    if case == "wrong_id":
        ha["id"] = 321
    api = SimpleNamespace(lookup=AsyncMock(return_value=parse(after)), enable_contact=AsyncMock())
    if case == "rate_limit":
        api.enable_contact.side_effect = CloudError(429, 120)
    if case == "timeout":
        api.lookup.side_effect = TimeoutError
    if case == "storage":
        push.store.async_save.side_effect = OSError
    before = directory("CHARGING") if case == "stale" else directory()
    await enrollment.run(record, api, parse(before))
    assert enrollment.status == ("other_contacts_changed" if case == "phone" else "unverified")
    assert enrollment.confirmed == []
    assert api.enable_contact.await_count == (0 if case == "storage" else 1)
    if case == "rate_limit":
        push.coordinator.record_retry.assert_called_once()
        api.lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_only_and_safe_restore():
    push = receiver()
    enrollment = Enrollment(push)
    api = SimpleNamespace(lookup=AsyncMock(), enable_contact=AsyncMock())
    push.coordinator.in_cooldown = True
    await enrollment.run({}, api, None)
    assert enrollment.status == "cooldown"
    api.lookup.assert_not_awaited()
    push.coordinator.in_cooldown = False
    record = {}
    await enrollment.run(record, api, parse(directory(TRIP, "CHARGING")))
    assert enrollment.status == "no_changes"
    api.enable_contact.assert_not_awaited()
    record["enrollment"]["categories"].update({"private": "enabled", TRIP: "private"})
    record["enrollment"].update(status="private", confirmed=["private"])
    enrollment.restore(record)
    assert enrollment.status == "interrupted"
    assert "private" not in str(enrollment.summary())
    with pytest.raises(CloudError):
        parse({"NotificationTypes": [], "notificationTypes": []})
