"""Offline checks of the charging catalog, fixed endpoints and one-shot submission."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.chevy_on_demand.ev_session import EVSession
from custom_components.chevy_on_demand.http import GM_HOST, CloudError
from custom_components.chevy_on_demand.snapshot import Snapshot
from custom_components.chevy_on_demand.vehicle import (
    EV_URL, Command, CommandStatus, VehicleClient, command_support,
)

VIN = "1GC00000000001234"
GM_ONE_PATH = "/api/gmone/v1/vehicle/performSetChargingSettings"
TARGET_PATH = "/veh/ev/v3/setTargetChargeLevel/{VIN}"
OVERRIDE_PATH = "/veh/ev/v3/chargeOverride/{VIN}"
pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """The integration does not use the HA plugin's Linux Bluetooth fixtures."""


def catalog(name, path, **flags):
    record = {"name": name, "url": path, "isEligible": True, **flags}
    return {"vin": VIN, "commands": {"vehicleCommands": [record]}}


def client():
    return VehicleClient(SimpleNamespace(
        access_token=AsyncMock(return_value="fixture"), device_id="test-device",
        authorized_vins=[VIN], session=object(),
    ))


@pytest.mark.parametrize("level", [80, 90, 100])
async def test_gm_one_target_uses_one_ev_write_and_matches_the_session(level):
    vehicle = client()
    request = AsyncMock(side_effect=[
        catalog("evTargetChargeLevelUpdate", GM_ONE_PATH),
        {"results": [{"loginResponse": {"token": "fixture"},
                      "getVehicleChargingMetricsResponse": {"vehicleId": "test-car"}}]},
        {"success": True, "ref": "example-ref", "results": [{"vehicleId": "test-car", "tcl": level}]},
    ])
    with (
        patch("custom_components.chevy_on_demand.vehicle.request_json", request),
        patch("custom_components.chevy_on_demand.vehicle.uuid4", return_value="example-ref"),
    ):
        receipt = await vehicle.send(VIN, Command.SET_LIMIT, level)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST", "POST"]
    post = request.await_args
    assert post.args[2] == f"{EV_URL}/vehicle/performSetChargingSettings"
    assert post.kwargs["data"] == {
        "tcl": str(level), "vehicleId": "test-car", "clientRequestId": "example-ref",
        "clientDeviceId": "test-device", "refreshTrigger": "setTargetChargeLevel", "thunkKeySuffix": VIN,
    }
    assert receipt.status == CommandStatus.COMPLETED
    assert receipt.readings["results"][0]["tcl"] == level
    assert "test-car" not in repr(receipt)


@pytest.mark.parametrize("name,path", [
    ("evChargeOverride", OVERRIDE_PATH),
    ("chargeOverride", "/api/v1/account/vehicles/{VIN}/commands/chargeOverride"),
])
async def test_override_uses_its_own_profile_independent_command(name, path):
    request = AsyncMock(side_effect=[
        catalog(name, path),
        {"commandResponse": {"requestId": "override-test", "status": "PENDING",
                             "url": "/veh/ev/v3/history/chargeOverride/requests/override-test"}},
    ])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", request):
        receipt = await client().send(VIN, Command.CHARGE_NOW)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST"]
    assert request.await_args.args[2] == f"https://{GM_HOST}" + path.format(VIN=VIN)
    assert request.await_args.kwargs["json"] == {"chargeOverrideRequest": {"mode": "CHARGE_NOW"}}
    assert request.await_args.kwargs["headers"]["push-request"] == "allow"
    assert receipt.status == CommandStatus.IN_PROGRESS
    assert receipt.status_url == f"https://{GM_HOST}/veh/ev/v3/history/chargeOverride/requests/override-test"


@pytest.mark.parametrize("details", [
    catalog("evChargeOverride", None),
    catalog("evChargeOverride", "https://example.invalid" + OVERRIDE_PATH),
    catalog("evChargeOverride", OVERRIDE_PATH + "?extra=1"),
    catalog("evChargeOverride", OVERRIDE_PATH.replace("{VIN}", "1GC00000000009999")),
    catalog("evChargeOverride", OVERRIDE_PATH, isEligible=False),
    catalog("evChargeOverride", OVERRIDE_PATH, isPrivSessionRequired=True),
    catalog("evChargeModeUpdate", OVERRIDE_PATH),
    catalog("evChargeOverride", "/veh/ev/v3/setChargingProfile/{VIN}"),
])
async def test_charge_now_rechecks_eligibility_and_route_before_writing(details):
    with patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value=details)) as request:
        with pytest.raises(CloudError):
            await client().send(VIN, Command.CHARGE_NOW)
    request.assert_awaited_once()
    assert request.await_args.args[1] == "GET"


@pytest.mark.parametrize("response", [
    {"success": False},
    {"status": "FAILED", "results": [{"tcl": 90}]},
    {"success": True, "ref": "someone-else"},
    {"results": [{"vehicleId": "other-car", "tcl": 90}]},
    {"results": [{"vehicleVin": "1GC00000000009999", "tcl": 90}]},
    {"results": [{"tcl": 90}, {"tcl": 80}]},
    {"results": [{"error": "rejected"}]},
])
async def test_target_rejects_conflicting_results_without_retry(response):
    request = AsyncMock(side_effect=[catalog("evTargetChargeLevelUpdate", GM_ONE_PATH), response])
    vehicle = client()
    with (
        patch("custom_components.chevy_on_demand.vehicle.request_json", request),
        patch.object(vehicle, "_ev_session", AsyncMock(return_value=EVSession("fixture", "test-car", 0, "test-sid", "globalb"))),
        pytest.raises(CloudError),
    ):
        await vehicle.send(VIN, Command.SET_LIMIT, 90)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST"]


def ev_login(related):
    return {"results": [{
        "loginResponse": {"token": "fixture-ev"},
        "getLoginInfoResponse": {"relatedVehicles": related},
        "getVehicleChargingMetricsResponse": {"vehicleId": "test-car", "vehicleVIN": VIN},
    }]}


async def test_charge_target_reuses_ev_context_until_refusal_then_opens_a_new_session():
    """A read and write share one context. A denial does not cause a second write."""
    related = [
        {"vehicleVIN": "1GC00000000009999", "vehicleId": "other", "architecture": "other"},
        {"vehicleVIN": VIN, "vehicleId": "test-car", "architecture": "globalb"},
    ]
    read = {"results": [{"vehicleId": "test-car", "soc": 65, "tcl": 80}]}
    request = AsyncMock(side_effect=[
        ev_login(related), read, catalog("evTargetChargeLevelUpdate", GM_ONE_PATH),
        CloudError(403, stage="ev_command"), ev_login(related), read,
    ])
    vehicle = client()
    with patch("custom_components.chevy_on_demand.vehicle.request_json", request):
        await vehicle.metrics(VIN)
        with pytest.raises(CloudError) as rejected:
            await vehicle.send(VIN, Command.SET_LIMIT, 90)
        assert rejected.value.status == 403
        assert VIN not in vehicle._ev_sessions
        assert request.await_count == 4
        # Only an independent user read may open a new session here.
        await vehicle.metrics(VIN)
    init, first, details, post, renewed, last = request.await_args_list
    assert details.kwargs["headers"]["app-version"] == "8.24.0"
    assert init.kwargs["data"]["vehicleVIN"] == VIN
    assert post.args[2] == f"{EV_URL}/vehicle/performSetChargingSettings"
    assert post.kwargs["timeout_seconds"] == 240
    assert post.kwargs["data"]["clientDeviceId"] == init.kwargs["params"]["deviceId"]
    assert post.kwargs["data"]["vehicleId"] == "test-car"
    assert post.kwargs["data"]["tcl"] == "90"
    assert post.kwargs["data"]["thunkKeySuffix"] == VIN
    assert post.kwargs["data"]["refreshTrigger"] == "setTargetChargeLevel"
    assert "noMetricsRefresh" not in post.kwargs["data"]
    for call in (init, first, post, renewed, last):
        params = call.kwargs["params"]
        assert params["vehicleVIN"] == VIN and "vehicleVin" not in params
        assert params["clientVersion"] == "8.24.0.8209"
        assert params["clientType"] == "bev-myowner" and params["os"] == "a"
        assert params["pid"] == init.kwargs["params"]["pid"]
    assert init.kwargs["params"]["sid"] == first.kwargs["params"]["sid"] == post.kwargs["params"]["sid"]
    assert renewed.kwargs["params"]["sid"] != init.kwargs["params"]["sid"]
    assert renewed.kwargs["params"]["sid"] == last.kwargs["params"]["sid"]
    assert first.kwargs["params"]["varch"] == post.kwargs["params"]["varch"] == "globalb"
    assert "fixture-ev" not in repr(vehicle._ev_sessions[VIN])


@pytest.mark.parametrize("related", [
    [{"vehicleVIN": VIN, "vehicleId": "other"}],
    [{"vehicleVIN": "1GC00000000009999", "vehicleId": "test-car"}],
    [{"vehicleVIN": VIN, "vehicleId": "test-car"}] * 2,
])
async def test_ev_identity_conflict_stops_before_target_write(related):
    request = AsyncMock(side_effect=[catalog("evTargetChargeLevelUpdate", GM_ONE_PATH), ev_login(related)])
    vehicle = client()
    with patch("custom_components.chevy_on_demand.vehicle.request_json", request), pytest.raises(CloudError) as err:
        await vehicle.send(VIN, Command.SET_LIMIT, 80)
    assert err.value.reason == "unexpected_vehicle"
    assert request.await_count == 2
    assert VIN not in vehicle._ev_sessions


async def test_architecture_comes_from_selected_vehicle_and_can_be_unknown():
    car = {"vehicleId": "test-car", "vehicleVIN": VIN, "architecture": "globalA"}
    assert EVSession.from_response(ev_login([car]), VIN, "test-sid").architecture == "globalA"
    assert EVSession.from_response(ev_login([]), VIN, "test-sid").architecture == "unknown"


@pytest.mark.parametrize(("name", "path", "level"), [
    ("evTargetChargeLevelUpdate", f"https://{GM_HOST}:443{TARGET_PATH}", 90),
    ("evTargetChargeLevelUpdate", TARGET_PATH.format(VIN=VIN), 80),
    ("setTargetChargeLevel", TARGET_PATH.replace("{VIN}", "{vin}"), 100),
])
async def test_v3_target_uses_one_mobile_post_and_tracks_gm_reference(name, path, level):
    history = "/veh/ev/v3/history/setTargetChargeLevel/requests/target-1"
    request = AsyncMock(side_effect=[
        catalog(name, path),
        {"commandResponse": {"requestId": "target-1", "status": "PENDING", "url": history}},
    ])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", request):
        receipt = await client().send(VIN, Command.SET_LIMIT, level)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST"]
    post = request.await_args
    assert post.args[2:] == (f"https://{GM_HOST}/veh/ev/v3/setTargetChargeLevel/{VIN}", GM_HOST)
    assert post.kwargs["json"] == {"targetChargeLevel": level}
    assert "data" not in post.kwargs and "params" not in post.kwargs
    assert post.kwargs["headers"] == {**VehicleClient._mobile_headers("fixture"), "push-request": "allow"}
    assert post.kwargs["stage"] == "v3_target" and post.kwargs["read_forbidden_code"]
    assert receipt.status == CommandStatus.IN_PROGRESS and receipt.request_id == "target-1"
    assert receipt.status_url == f"https://{GM_HOST}{history}"
    assert receipt.readings is None


@pytest.mark.parametrize("response", [
    CloudError(403, stage="v3_target"), CloudError(stage="v3_target", reason="transport"),
    {"success": False}, {"commandResponse": {"status": "SUCCESS", "requestId": "test", "vin": "other"}},
    {"requestId": "other", "commandResponse": {"status": "SUCCESS", "requestId": "test"}},
])
async def test_v3_target_never_replays_after_denial_timeout_or_conflict(response):
    request = AsyncMock(side_effect=[catalog("evTargetChargeLevelUpdate", TARGET_PATH), response])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", request), pytest.raises(CloudError):
        await client().send(VIN, Command.SET_LIMIT, 90)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST"]
    assert request.await_args.kwargs["stage"] == "v3_target"


@pytest.mark.parametrize("record", [
    {"isEligible": False}, {"isEligible": "true"}, {"isPrivSessionRequired": True},
    {"url": "https://example.invalid" + TARGET_PATH}, {"url": TARGET_PATH + "?extra=1"},
    {"url": TARGET_PATH.format(VIN="1GC00000000009999")}, {"url": GM_ONE_PATH},
    {"name": "performSetChargingSettings", "url": GM_ONE_PATH},
])
async def test_conflicting_target_catalog_never_writes(record):
    details = catalog("evTargetChargeLevelUpdate", TARGET_PATH)
    records = details["commands"]["vehicleCommands"]
    records.append({**records[0], **record})
    with patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value=details)) as request:
        with pytest.raises(CloudError):
            await client().send(VIN, Command.SET_LIMIT, 90)
    request.assert_awaited_once()
    assert request.await_args.args[1] == "GET"


async def test_v3_target_measurements_and_route_cache():
    details = catalog("evTargetChargeLevelUpdate", TARGET_PATH.format(VIN=VIN))
    support = command_support(details)
    assert support.charge_limit_route == "setTargetChargeLevel"
    cache = Snapshot(capability=support, fetched_at={"controls": "2026-01-01T00:00:00+00:00"}).as_cache()
    assert VIN not in repr(cache)
    assert Snapshot.from_cache(cache, include_ev=True).capability.charge_limit_route == "setTargetChargeLevel"
    cache["controls"]["charge_limit_route"] = "https://example.invalid"
    assert Snapshot.from_cache(cache, include_ev=True).capability.charge_limit_route is None
    del cache["controls"]["charge_limit_route"]
    assert Snapshot.from_cache(cache, include_ev=True).capability.charge_limit_route is None

    response = {"commandResponse": {"status": "SUCCESS", "requestId": "target-2",
                                    "results": [{"utc": 1780000000000, "tcl": 90}]}}
    with patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(side_effect=[details, response])):
        receipt = await client().send(VIN, Command.SET_LIMIT, 90)
    assert receipt.status == CommandStatus.COMPLETED
    assert receipt.readings == response
