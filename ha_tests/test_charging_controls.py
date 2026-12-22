"""Offline checks of the charging catalog, fixed endpoints and one-shot submission."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.chevy_on_demand.http import GM_HOST, CloudError
from custom_components.chevy_on_demand.vehicle import (
    EV_URL, Command, CommandStatus, VehicleClient,
)

VIN = "1GC00000000001234"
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
async def test_target_uses_one_ev_write_and_matches_the_session(level):
    vehicle = client()
    request = AsyncMock(side_effect=[
        catalog("evTargetChargeLevelUpdate", f"https://{GM_HOST}:443{TARGET_PATH}"),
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
    request = AsyncMock(side_effect=[catalog("evTargetChargeLevelUpdate", TARGET_PATH), response])
    vehicle = client()
    with (
        patch("custom_components.chevy_on_demand.vehicle.request_json", request),
        patch.object(vehicle, "_ev_session", AsyncMock(return_value=("fixture", "test-car"))),
        pytest.raises(CloudError),
    ):
        await vehicle.send(VIN, Command.SET_LIMIT, 90)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST"]
