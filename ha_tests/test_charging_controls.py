"""Offline checks of the charging catalog, fixed endpoints and one-shot submission."""

from secrets import token_bytes
from unittest.mock import AsyncMock, patch

import jwt
import pytest

from custom_components.chevy_on_demand.ev_session import EVSession, error_detail
from custom_components.chevy_on_demand.gm_auth import GMAuth
from custom_components.chevy_on_demand.http import GM_HOST, CloudError, ResponseMetadata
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
    auth = GMAuth(object(), "test-device")
    auth._gm_token = "fixture"
    auth._gm_expires = float("inf")
    auth._gm_scopes = frozenset({"onstar", "gmoc", "user", "priv"})
    auth.authorized_vins = [VIN]
    return VehicleClient(auth)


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
    with (
        patch("custom_components.chevy_on_demand.vehicle.request_json", request),
        patch.object(vehicle.auth, "_ensure_account_token", AsyncMock()),
        patch.object(vehicle.auth, "_request_mobile_token", return_value={
            "access_token": jwt.encode({"vehs": [{"vin": VIN}]}, token_bytes(32), algorithm="HS256"),
            "expires_in": 3600, "scope": "onstar gmoc user msso",
        }) as renew,
    ):
        await vehicle.metrics(VIN)
        with pytest.raises(CloudError) as rejected:
            await vehicle.send(VIN, Command.SET_LIMIT, 90)
        assert rejected.value.status == 403
        assert VIN not in vehicle._ev_sessions
        assert request.await_count == 4
        assert vehicle.auth.gm_priv_scope == "unknown"
        renew.assert_not_awaited()
        # Only an independent user read may open a new session here.
        await vehicle.metrics(VIN)
        assert [call.args[0] for call in renew.await_args_list] == [
            "onstar gmoc user msso", "onstar gmoc user msso priv",
        ]
        assert vehicle.auth.gm_priv_scope == "absent"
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
async def test_v3_listing_uses_only_gm_one_for_target(name, path, level):
    request = AsyncMock(side_effect=[catalog(name, path), ev_login([]), {}])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", request):
        receipt = await client().send(VIN, Command.SET_LIMIT, level)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST", "POST"]
    post = request.await_args
    assert post.args[2] == f"{EV_URL}/vehicle/performSetChargingSettings"
    assert post.kwargs["data"]["tcl"] == str(level)
    assert "json" not in post.kwargs
    assert receipt.request_id == post.kwargs["data"]["clientRequestId"]
    assert receipt.readings is None


@pytest.mark.parametrize("response", [
    CloudError(403, stage="ev_command"), CloudError(stage="ev_command", reason="transport"),
    {"success": False}, {"results": [{"vin": "other"}]}, {"ref": "other"},
])
async def test_target_never_replays_after_denial_timeout_or_conflict(response):
    request = AsyncMock(side_effect=[catalog("evTargetChargeLevelUpdate", TARGET_PATH), ev_login([]), response])
    with patch("custom_components.chevy_on_demand.vehicle.request_json", request), pytest.raises(CloudError):
        await client().send(VIN, Command.SET_LIMIT, 90)
    assert [call.args[1] for call in request.await_args_list] == ["GET", "POST", "POST"]
    assert request.await_args.args[2] == f"{EV_URL}/vehicle/performSetChargingSettings"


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


async def test_restored_catalog_cannot_select_the_previous_v3_transport():
    details = catalog("evTargetChargeLevelUpdate", TARGET_PATH.format(VIN=VIN))
    support = command_support(details)
    assert support.charge_limit_route == "performSetChargingSettings"
    cache = Snapshot(capability=support, fetched_at={"controls": "2026-01-01T00:00:00+00:00"}).as_cache()
    assert VIN not in repr(cache)
    cache["controls"]["charge_limit_route"] = "setTargetChargeLevel"
    del cache["controls"]["ev_default_chrg"]
    restored = Snapshot.from_cache(cache, include_ev=True).capability
    assert restored.charge_limit_route == "performSetChargingSettings"
    assert restored.ev_default_chrg == "unknown"
    cache["controls"]["ev_default_chrg"] = "sensitive-value"
    assert Snapshot.from_cache(cache, include_ev=True).capability.ev_default_chrg == "unknown"


@pytest.mark.parametrize(("rows", "expected"), [
    ([], "unknown"),
    ([{"id": "another-car", "permissions": ["EV_DEFAULT_CHRG"]}], "unknown"),
    ([{"id": VIN, "permissions": ["CMD_TARGET_CHARGE_LEVEL"]}], "unknown"),
    ([{"id": VIN, "permissions": ["EV_DEFAULT_CHRG"]}] * 2, "unknown"),
    ([{"id": VIN, "permissions": ["EV_DEFAULT_CHRG"]},
      {"id": "another-car", "disabledPermissions": ["EV_DEFAULT_CHRG"]}], "enabled"),
    ([{"id": VIN, "disabledPermissions": [{"code": "EV_DEFAULT_CHRG", "reason": "unavailable"}]}], "disabled"),
    ([{"id": VIN, "disabledPermissions": ["EV_DEFAULT_CHRG"], "permissions": ["EV_DEFAULT_CHRG"]}], "disabled"),
])
async def test_target_permission_is_vehicle_specific(rows, expected):
    details = catalog("evTargetChargeLevelUpdate", TARGET_PATH)
    details["commands"]["permissions"] = {"devicePermissions": rows}
    support = command_support(details)
    assert support.ev_default_chrg == expected
    cache = Snapshot(capability=support, fetched_at={"controls": "2026-01-01T00:00:00+00:00"}).as_cache()
    assert Snapshot.from_cache(cache, include_ev=True).capability.ev_default_chrg == expected
    assert VIN not in repr(cache) and "another-car" not in repr(cache)
    if expected == "disabled":
        assert support.charge_limit_route is None
        with patch("custom_components.chevy_on_demand.vehicle.request_json", AsyncMock(return_value=details)) as request:
            with pytest.raises(CloudError) as err:
                await client().send(VIN, Command.SET_LIMIT, 90)
            assert err.value.reason == "charging_permission_disabled"
            request.assert_awaited_once()
            assert request.await_args.args[1] == "GET"
    else:
        assert support.controls[Command.SET_LIMIT] == "eligible"


def session_token(exp):
    """Generate a short-lived fixture locally. No production credentials."""
    return jwt.encode({"exp": exp}, token_bytes(32), algorithm="HS256")


@pytest.mark.parametrize(("problem", "expected"), [
    ("success", "Unrecognized EV session success flag"),
    ("expiry", "Unrecognized EV session expiry format"),
    ("jwt", "Could not read EV session JWT metadata"),
    ("missing", "EV session response lacked a usable login token"),
    ("vehicle", "EV session did not include a vehicle ID"),
])
async def test_invalid_session_reports_only_fixed_labels(problem, expected):
    response = ev_login([])
    item = response["results"][0]
    if problem == "success":
        item["success"] = "true"
    elif problem == "expiry":
        item["loginResponse"]["token"] = session_token("unsupported fixture expiry")
    elif problem == "jwt":
        item["loginResponse"]["token"] = "private.fixture.data"
    elif problem == "missing":
        del item["loginResponse"]
    elif problem == "vehicle":
        del item["getVehicleChargingMetricsResponse"]
    with pytest.raises(CloudError) as err:
        EVSession.from_response(response, VIN, "test-sid")
    assert error_detail(err.value) == expected


@pytest.mark.parametrize(("exp", "label"), [
    (1_800_000_200, "seconds"),
    ("1800000200", "seconds_string"),
    (1_800_000_200_000, "milliseconds"),
    ("1800000200000", "milliseconds_string"),
])
async def test_expiry_reopens_session_only_on_the_next_requested_operation(exp, label):
    login = ev_login([])
    login["results"][0]["loginResponse"]["token"] = session_token(exp)
    readings = {"results": [{"vehicleId": "test-car", "tcl": 80}]}
    request = AsyncMock(side_effect=[login, readings, readings, ev_login([]), readings])
    vehicle = client()
    with (
        patch("custom_components.chevy_on_demand.vehicle.request_json", request),
        patch("custom_components.chevy_on_demand.ev_session.time", return_value=1_800_000_000),
        patch("custom_components.chevy_on_demand.ev_session.monotonic", return_value=100),
        patch("custom_components.chevy_on_demand.vehicle.monotonic", side_effect=[269, 270]),
    ):
        await vehicle.metrics(VIN)
        assert vehicle.ev_diagnostics(VIN) == {
            "ev_session_source": "body", "ev_session_rotated": False,
            "ev_session_expiry": "jwt", "ev_session_expiry_format": label,
        }
        await vehicle.metrics(VIN)
        assert request.await_count == 3
        await vehicle.metrics(VIN)
        assert vehicle.ev_diagnostics(VIN)["ev_session_expiry"] == "fallback"
        assert "ev_session_expiry_format" not in vehicle.ev_diagnostics(VIN)
    assert [c.args[1] for c in request.await_args_list] == ["POST", "GET", "GET", "POST", "GET"]


async def test_header_rotation_recomputes_deadline_and_format_without_exposing_claims():
    initial = session_token("1800000200500")
    renewed = session_token("1800000400.25")
    with (
        patch("custom_components.chevy_on_demand.ev_session.time", return_value=1_800_000_000),
        patch("custom_components.chevy_on_demand.ev_session.monotonic", return_value=100),
    ):
        session = EVSession.from_response(ev_login([]), VIN, "test-sid", initial)
        assert session.expires == 270.5
        assert session.diagnostics()["ev_session_expiry_format"] == "milliseconds_string"
        rotated = session.with_header(renewed)
        assert rotated.expires == 470.25
        assert rotated.diagnostics() == {
            "ev_session_source": "header", "ev_session_rotated": True,
            "ev_session_expiry": "jwt", "ev_session_expiry_format": "seconds_string",
        }
        assert "ev_session_expiry_format" not in rotated.with_header("opaque").diagnostics()


@pytest.mark.parametrize("exp", [
    0, 1, True, False, "expired", None, "", [], {}, -1, "1e12", "9" * 100, "NaN",
    float("nan"), float("inf"), 10**11, 10**15, "1800000200000000",
    1_799_999_999_000, "1799999999000", 1_800_000_000, "1800000029",
    1_800_000_030, "1800000030000",
])
async def test_invalid_or_expiring_session_stops_before_write(exp):
    login = ev_login([])
    login["results"][0]["loginResponse"]["token"] = session_token(exp)
    vehicle = client()
    request = AsyncMock(side_effect=[catalog("evTargetChargeLevelUpdate", TARGET_PATH), login])
    with (
        patch("custom_components.chevy_on_demand.vehicle.request_json", request),
        patch("custom_components.chevy_on_demand.ev_session.time", return_value=1_800_000_000),
        pytest.raises(CloudError) as error,
    ):
        await vehicle.send(VIN, Command.SET_LIMIT, 90)
    assert error.value.stage == "ev_session"
    assert error.value.reason in {"ev_invalid_expiry", "ev_session_expired"}
    assert request.await_count == 2
    assert VIN not in vehicle._ev_sessions


async def test_session_updates_follow_matching_reads_and_commands_only():
    vehicle = client()
    sent = []
    headers = iter(["initial", "changed", "refreshed", "after-write", None])

    async def respond(_session, _method, url, host, **kwargs):
        if host == GM_HOST:
            assert url.endswith("/details")
            return catalog("evTargetChargeLevelUpdate", TARGET_PATH)
        metadata = kwargs["response_metadata"]
        metadata.ev_token = next(headers)
        if url.endswith("/initSession"):
            return ev_login([])
        sent.append(kwargs["headers"]["x-gm-token"])
        if url.endswith("/performSetChargingSettings"):
            return {"success": True, "ref": kwargs["data"]["clientRequestId"]}
        return {"results": [{"vehicleId": "test-car", "soc": 70}]}

    with patch("custom_components.chevy_on_demand.vehicle.request_json", side_effect=respond):
        await vehicle.metrics(VIN)
        original = vehicle._ev_sessions[VIN]
        await vehicle.metrics(VIN, refresh=True)
        vehicle._accept_ev_header(VIN, original, "late-reply")
        receipt = await vehicle.send(VIN, Command.SET_LIMIT, 90)
        assert receipt.status == CommandStatus.COMPLETED
        await vehicle.metrics(VIN)
    assert sent == ["initial", "changed", "refreshed", "after-write"]
    assert vehicle.ev_diagnostics(VIN) == {
        "ev_session_source": "header", "ev_session_expiry": "fallback", "ev_session_rotated": True,
    }
    assert vehicle.ev_diagnostics("other") == {}
    current = vehicle._ev_sessions[VIN]
    assert current.with_header("after-write").expires == current.expires
    assert "after-write" not in repr(ResponseMetadata(ev_token=current.token))
    assert "after-write" not in repr(current)


@pytest.mark.parametrize("header", ["", "bad header", "multiple,values", "bad.jwt.data", "x" * 8193])
async def test_invalid_renewal_preserves_measurement_and_drops_session(header):
    vehicle = client()
    vehicle._store_session(VIN, EVSession.from_response(ev_login([]), VIN, "test-sid"))

    async def respond(*args, response_metadata, **kwargs):
        response_metadata.ev_token = header
        return {"results": [{"vehicleId": "test-car", "soc": 67}]}

    with patch("custom_components.chevy_on_demand.vehicle.request_json", side_effect=respond) as request:
        assert (await vehicle.metrics(VIN)).battery == 67
    request.assert_awaited_once()
    assert VIN not in vehicle._ev_sessions
    assert vehicle.ev_diagnostics(VIN)["ev_session_source"] == "invalid_header"


@pytest.mark.parametrize("reply", [
    {"results": [{"vehicleId": "other", "soc": 75}]},
    {"vin": "other", "results": [{"vehicleId": "test-car", "soc": 75}]},
    {"success": False, "results": [{"vehicleId": "test-car", "soc": 75}]},
])
async def test_failed_or_foreign_read_cannot_rotate_session(reply):
    vehicle = client()
    original = EVSession.from_response(ev_login([]), VIN, "test-sid")
    vehicle._store_session(VIN, original)

    async def respond(*args, response_metadata, **kwargs):
        response_metadata.ev_token = "wrong-session"
        return reply

    with patch("custom_components.chevy_on_demand.vehicle.request_json", side_effect=respond), pytest.raises(CloudError):
        await vehicle.metrics(VIN)
    assert vehicle._ev_sessions[VIN] is original
