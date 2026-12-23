"""Security boundaries exercised with synthetic credentials and no live account."""

from unittest.mock import patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.chevy_on_demand import DOMAIN, async_setup_entry
from custom_components.chevy_on_demand.gm_auth import BrowserAttempt
from custom_components.chevy_on_demand.gm_auth.gm_auth import _granted_scopes, _priv_scope_label
from custom_components.chevy_on_demand.gm_auth.constants import AUTH_REDIRECT_URI
from custom_components.chevy_on_demand.gm_auth.scope_diagnostics import UPGRADE_SCOPE, scope_report
from custom_components.chevy_on_demand.http import AuthError
from custom_components.chevy_on_demand.storage import (
    account_key, history_store, push_store, snapshot_store, token_store,
)


@pytest.mark.parametrize(("scope", "expected"), [
    ("priv", "present"),
    ("  onstar  priv user ", "present"),
    ("privileged notpriv foo:priv PRIV", "absent"),
    ("onstar gmoc user msso", "absent"),
    (None, "unknown"),
    ("  ", "unknown"),
    (["priv"], "unknown"),
    ({"priv": True}, "unknown"),
    ("priv,onstar", "unknown"),
    ("priv\nuser", "unknown"),
    ('"priv"', "unknown"),
])
def test_priv_scope_requires_an_exact_grant(scope, expected):
    assert _priv_scope_label(_granted_scopes(scope)) == expected


@pytest.mark.parametrize("invalid", [None, "", "priv,onstar", "priv\nuser", ["priv"], {"priv": True}])
def test_missing_or_invalid_response_scopes_never_infer_grants_from_jwt(invalid):
    report = scope_report(UPGRADE_SCOPE, invalid, {"scope": UPGRADE_SCOPE, "scp": ["user", "onstar"]})
    assert report["returned"] is None and report["missing"] is None
    assert report["jwt_scope"] == ["onstar", "gmoc", "user", "msso", "priv"]
    assert report["jwt_scp"] == ["onstar", "user"]


def test_scope_comparison_only_projects_known_names():
    claims = {"scope": ["priv", "private@example.invalid", "priv"], "scp": "privileged USER private-name"}
    report = scope_report(UPGRADE_SCOPE, "priv private-name onstar onstar user", claims)
    assert report == {
        "requested": ["onstar", "gmoc", "user", "msso", "priv"],
        "returned": ["onstar", "user", "priv"],
        "missing": ["gmoc", "msso"],
        "jwt_scope": ["priv"],
        "jwt_scp": [],
    }
    malformed = scope_report(UPGRADE_SCOPE, UPGRADE_SCOPE, {"scope": ["priv", {}], "scp": 1})
    assert malformed["missing"] == []
    assert malformed["jwt_scope"] is None and malformed["jwt_scp"] is None


@pytest.mark.parametrize("field", ["access_token", "id_token", "refresh_token", "code", "state"])
def test_single_use_callback(field):
    attempt = BrowserAttempt()
    url = f"{AUTH_REDIRECT_URI}?state={attempt.state}&code=synthetic"
    with pytest.raises(AuthError):
        attempt.code(f"{url}&{field}=unexpected")
    assert attempt.code(url) == "synthetic"
    with pytest.raises(AuthError):
        attempt.code(url)


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", ["different", None, "", 123])
async def test_session_is_bound_to_the_original_subject(hass, subject):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=account_key("original"))
    await token_store(hass, entry.unique_id).async_save(
        {"subject": subject, "refresh_token": "test-only"}
    )
    with patch("custom_components.chevy_on_demand.GMAuth") as client:
        with pytest.raises(ConfigEntryAuthFailed):
            await async_setup_entry(hass, entry)
        client.assert_not_called()


@pytest.mark.asyncio
async def test_stores_are_distinct_private_and_atomic(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=account_key("test"))
    with patch("custom_components.chevy_on_demand.storage.Store") as store:
        token_store(hass, entry.unique_id)
        snapshot_store(hass, entry.entry_id)
        history_store(hass, entry)
        push_store(hass, entry)
        assert len({call.args[2] for call in store.call_args_list}) == 4
        for call in store.call_args_list:
            assert call.kwargs == {"private": True, "atomic_writes": True}
        with pytest.raises(ValueError):
            snapshot_store(hass, "../other")


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """This integration uses no Bluetooth adapters or platform-specific mocks."""


def test_diagnostics_filter_credentials_on_read_and_restore():
    from custom_components.chevy_on_demand.snapshot import Snapshot
    from custom_components.chevy_on_demand.telemetry import vehicle_health

    health = vehicle_health({"diagnostics": [{
        "name": "MODULE",
        "diagnosticElements": [
            {"name": "TEMP", "value": 20},
            {"name": "access_token", "value": "fixture-secret"},
            {"name": "privateKey", "value": "fixture-secret"},
        ],
    }]})
    assert health.fields == {"MODULE/TEMP": {"value": 20}}
    snapshot = Snapshot(health=health, fetched_at={"health": "2025-01-01T12:00:00+00:00"})
    cached = snapshot.as_cache()
    cached["health"]["fields"]["MODULE/TEMP"]["password"] = "fixture-secret"
    cached["health"]["fields"]["MODULE/refreshToken"] = {"value": "fixture-secret"}
    restored = Snapshot.from_cache(cached, include_ev=True)
    assert restored.health.fields == health.fields
