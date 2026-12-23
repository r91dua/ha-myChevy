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
                           coordinator=SimpleNamespace(in_cooldown=False, is_electric=False, record_retry=Mock()),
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
        directory(), {}, directory(TRIP), {}, directory(TRIP, "CHARGING"), directory(TRIP, "CHARGING")
    ])) as request:
        await enrollment.run(record, api, None)
        calls = request.await_args_list
        assert [call.args[1] for call in calls] == ["GET", "PUT", "GET", "POST", "GET", "GET"]
        url = f"{push_api.BASE}/customers/profile/notificationTypes"
        contact = {
            "enabled": True, "vin": VIN, "PatchContactMechanisms": [
                {"ContactMechanismDetails": [{"id": 123, "receiveNotfn": True}]}
            ],
        }
        assert calls[1].args[2] == url
        assert calls[1].kwargs["json"] == [{"code": TRIP, **contact}]
        assert calls[1].kwargs["headers"]["GCCX-Request-Context"] == "UserClaims bearer"
        assert calls[3].args[2] == url + "/CHARGING"
        assert calls[3].kwargs["json"] == contact
        assert calls[0].kwargs["params"] == {"VIN": VIN, "status": "ACTIVE"}
        assert calls[-1].kwargs["params"] == {"VIN": VIN, "status": "ALL"}
        assert enrollment.catalog == "all"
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


@pytest.mark.parametrize("code", CATEGORIES)
@pytest.mark.asyncio
async def test_all_app_categories_prefer_an_exact_contact(code):
    """The native editor and the trip toggles use different request shapes."""
    data = directory()
    row = data["NotificationTypes"][0]
    row["code"] = code
    data["NotificationTypes"] = [row]
    api = push_api.Notifications(SimpleNamespace(auth=SimpleNamespace(session=object(), device_id=DEVICE)), VIN)
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    with patch.object(push_api, "request_json", AsyncMock()) as send:
        await api.enable_contact(parse(data), code)
        args, kwargs = send.await_args
        if code in (TRIP, "TRIP_INSIGHT_MONTHLY"):
            assert args[1] == "PUT"
            [payload] = kwargs["json"]
            assert payload["code"] == code
        else:
            assert args[1] == "POST" and args[2].endswith("/" + code)
            payload = kwargs["json"]
        assert payload["vin"] == VIN and payload["enabled"] is True
        assert payload["PatchContactMechanisms"] == [{"ContactMechanismDetails": [{"id": 123, "receiveNotfn": True}]}]


@pytest.mark.asyncio
async def test_customer_alert_omits_vin_and_upgrade_preserves_opt_out():
    from custom_components.chevy_on_demand.enrollment import needs_enrollment

    data = directory()
    row = data["NotificationTypes"][1]
    row.pop("vin")
    row["notificationTypeCategory"] = "Customer"
    updated = deepcopy(data)
    updated["NotificationTypes"][1]["ContactMechanisms"][0]["ContactMechanismDetails"][1]["receiveNotfn"] = True
    catalog = deepcopy(updated)
    catalog["NotificationTypes"].extend([
        {"code": "LOCATION_ALERTS", "status": "INACTIVE"},
        {"code": "THEFT", "status": "ACTIVE"},
    ])
    # User disabled a previously enabled trip alert between releases.
    saved = {"status": "verified", "categories": {TRIP: "enabled", "CHARGING": "scope_unverified"}}
    record = {"enrollment": saved}
    assert needs_enrollment(record)
    api = push_api.Notifications(SimpleNamespace(auth=SimpleNamespace(session=object(), device_id=DEVICE)), VIN)
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    enrollment = Enrollment(receiver())
    with patch.object(push_api, "request_json", AsyncMock(side_effect=[data, {}, updated, catalog])) as send:
        await enrollment.run(record, api, None)
    assert enrollment.status == "verified" and enrollment.confirmed == ["CHARGING"]
    assert [call.args[1] for call in send.await_args_list] == ["GET", "POST", "GET", "GET"]
    assert send.await_args_list[1].kwargs["json"] == {
        "enabled": True, "PatchContactMechanisms": [{"ContactMechanismDetails": [{"id": 123, "receiveNotfn": True}]}],
    }
    assert enrollment.scopes["CHARGING"] == "Customer"
    assert enrollment.contact_flags == {TRIP: False, "CHARGING": True}
    assert enrollment.categories["LOCATION_ALERTS"] == "inactive"
    assert enrollment.categories["THEFT"] == "outside_active_list"
    assert not needs_enrollment(record)
    restored = Enrollment(receiver())
    restored.restore(record)
    assert restored.summary() == enrollment.summary()
    for state in ("unverified", "interrupted", "other_contacts_changed", "unknown"):
        assert not needs_enrollment({"enrollment": {**saved, "status": state}})


@pytest.mark.asyncio
async def test_no_account_or_inactive_writes_even_with_an_id():
    data = directory()
    api = push_api.Notifications(SimpleNamespace(auth=SimpleNamespace(session=object(), device_id=DEVICE)), VIN)
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    row = data["NotificationTypes"][1]
    row["notificationTypeCategory"] = "Customer"
    assert parse(data).states["CHARGING"] == "scope_unverified"
    row.pop("vin")
    row["enabled"] = False
    assert parse(data).states["CHARGING"] == "category_disabled"
    row["enabled"] = True
    with patch.object(push_api, "request_json", AsyncMock(return_value=data)) as request:
        diagnostic = await api.lookup(include_inactive=True)
        with pytest.raises(CloudError):
            await api.enable_contact(diagnostic, "CHARGING")
        assert request.await_count == 1 and request.await_args.args[1] == "GET"


@pytest.mark.asyncio
async def test_0521_review_exposes_outside_active_contact_without_updating():
    from custom_components.chevy_on_demand.enrollment import needs_enrollment

    # Even an active disabled destination is read-only on this upgrade.
    full = directory()
    trip = full["NotificationTypes"][0]
    trip["enabled"] = False
    theft = deepcopy(trip)
    theft.update(code="THEFT", status="INACTIVE")
    theft["ContactMechanisms"][0]["ContactMechanismDetails"].pop()
    full["NotificationTypes"].append(theft)
    active = {"NotificationTypes": full["NotificationTypes"][1:2]}
    record = {"enrollment": {"policy": 2, "status": "no_changes", "categories": {
        TRIP: "outside_active_list", "THEFT": "outside_active_list", "CHARGING": "scope_unverified",
    }}}
    assert needs_enrollment(record)
    api = push_api.Notifications(SimpleNamespace(auth=SimpleNamespace(session=object(), device_id=DEVICE)), VIN)
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    review = Enrollment(receiver())
    with patch.object(push_api, "request_json", AsyncMock(side_effect=[active, full])) as send:
        await review.run(record, api, None)
        assert [call.args[1] for call in send.await_args_list] == ["GET", "GET"]
    assert review.status == "no_changes" and review.read_only
    assert review.categories[TRIP] == "outside_active_list"
    assert review.categories["THEFT"] == "inactive"
    assert TRIP not in review.contact_flags
    assert review.catalog_details[TRIP] == {
        "status": "not_reported", "scope": "Vehicle", "category_enabled": False,
        "ha_contact": "matched", "ha_contact_enabled": False, "unique_contact_id": True,
        "other_app_contacts": "some_enabled",
    }
    assert review.catalog_details["THEFT"]["status"] == "INACTIVE"
    assert review.catalog_details["THEFT"]["ha_contact"] == "missing"
    assert not needs_enrollment(record)
    restored = Enrollment(receiver())
    restored.restore(record)
    assert restored.summary() == review.summary()
    for private in ("private-phone-id", DEVICE, VIN, "other-installation", "profile", "123"):
        assert private not in str((record, restored.summary()))


@pytest.mark.parametrize("case", ["duplicate", "shared_id", "foreign", "conflict"])
def test_supplemental_details_never_hide_ambiguity(case):
    full = directory()
    trip = full["NotificationTypes"][0]
    phone, ha = trip["ContactMechanisms"][0]["ContactMechanismDetails"]
    if case == "duplicate":
        full["NotificationTypes"].append(deepcopy(trip))
    if case == "shared_id":
        phone["id"] = ha["id"]
    if case == "foreign":
        trip["vin"] = VIN[:-1] + "5"
    if case == "conflict":
        trip.update(status="ACTIVE", notificationTypeStatus="INACTIVE")
    prefs = parse(full)
    assert TRIP not in prefs.ids
    detail = prefs.details[TRIP]
    if case == "foreign":
        assert detail["ha_contact"] == "unverified" and detail["ha_contact_enabled"] is None
    elif case == "shared_id":
        assert detail["unique_contact_id"] is False
    else:
        assert detail["status"] == "ambiguous"


@pytest.mark.asyncio
@pytest.mark.parametrize(("other", "expected"), [
    (True, "some_enabled"), (False, "all_disabled"), (None, "unknown"), ("absent", "none_listed"),
])
async def test_0522_shared_categories_never_activate_even_if_no_other_contacts(other, expected):
    full = directory("CHARGING", TRIP)
    trip = full["NotificationTypes"][0]
    trip["enabled"] = False
    contacts = trip["ContactMechanisms"][0]["ContactMechanismDetails"]
    if other == "absent":
        contacts.pop(0)
    else:
        contacts[0]["receiveNotfn"] = other
    theft = deepcopy(trip)
    theft["code"] = "THEFT"
    full["NotificationTypes"].append(theft)
    active = {"NotificationTypes": full["NotificationTypes"][1:2]}
    record = {"enrollment": {"policy": 3, "status": "no_changes", "categories": {
        TRIP: "outside_active_list", "THEFT": "outside_active_list", "CHARGING": "enabled",
    }}}
    api = push_api.Notifications(SimpleNamespace(auth=SimpleNamespace(session=object(), device_id=DEVICE)), VIN)
    api._session = AsyncMock(return_value=("bearer", "profile", "unused", {}))
    review = Enrollment(receiver())
    with patch.object(push_api, "request_json", AsyncMock(side_effect=[active, full])) as send:
        await review.run(record, api, None)
        assert [call.args[1] for call in send.await_args_list] == ["GET", "GET"]
    assert review.read_only and review.confirmed == []
    for code in (TRIP, "THEFT"):
        detail = review.catalog_details[code]
        assert detail["category_enabled"] is False and detail["ha_contact_enabled"] is True
        assert detail["other_app_contacts"] == expected
        assert review.categories[code] == "outside_active_list"
    restored = Enrollment(receiver())
    restored.restore(record)
    assert review.summary() == restored.summary()
    assert "private-phone-id" not in str(record) and "other-installation" not in str(record)
