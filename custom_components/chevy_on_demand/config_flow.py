"""Sign in to Chevrolet and configure the vehicle and its units."""

from collections.abc import Mapping
from datetime import timedelta
from time import monotonic
from typing import Any
from uuid import uuid4

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import CONFIG_ENTRY_MINOR_VERSION, CONF_POLL_INTERVAL, DOMAIN, INITIAL_READ_PENDING
from .garage import (
    LOCAL_KEYS, POLL_KEYS, SETTINGS, change_selection, garage_data, local_options,
    used_elsewhere, vehicles, with_local_options,
)
from .gm_auth import BrowserAttempt, GMAuth
from .http import AuthError, CloudError
from .payload import CONF_SAVE_PAYLOADS
from .push import CONF_PUSH, CONF_READ, VERIFY_PUSH
from .storage import account_key, token_store
from .twin_poll import CONF_TWIN, INTERVALS
from .units import AUTOMATIC, UNIT_PREFERENCES, async_apply_unit_options
from .vehicle import Vehicle, VehicleClient

CALLBACK_FORM = vol.Schema({
    vol.Required("redirect"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
})


def _validate_intervals(options: dict) -> dict:
    errors = {}
    for key in (CONF_POLL_INTERVAL, *(key for key, _ in INTERVALS.values())):
        if key in options:
            if not options[key].is_integer():
                errors[key] = "invalid_poll_interval"
            else:
                options[key] = int(options[key])
    return errors


def settings_fields(options: Mapping[str, Any], *, new=False) -> dict:
    return {
        vol.Required(CONF_PUSH, default=options.get(CONF_PUSH, new)): bool,
        vol.Required(CONF_READ, default=options.get(CONF_READ, True)): bool,
        vol.Required(CONF_SAVE_PAYLOADS, default=options.get(CONF_SAVE_PAYLOADS, False)): bool,
        vol.Required(CONF_POLL_INTERVAL, default=options.get(CONF_POLL_INTERVAL, 0)): NumberSelector(
            NumberSelectorConfig(
                min=0, max=timedelta.max.days * 1440, mode=NumberSelectorMode.BOX, unit_of_measurement="min",
            ),
        ),
        vol.Required(CONF_TWIN, default=options.get(CONF_TWIN, False)): bool,
        **{
            vol.Required(key, default=options.get(key, default)): NumberSelector(
                NumberSelectorConfig(min=1, max=1440, mode=NumberSelectorMode.BOX, unit_of_measurement="min"),
            )
            for key, default in INTERVALS.values()
        },
        **{
            vol.Required(key, default=options.get(key, AUTOMATIC)): SelectSelector(SelectSelectorConfig(
                options=[SelectOptionDict(value=AUTOMATIC, label="Automatic")]
                + [SelectOptionDict(value=unit, label=label) for unit, label in units],
            ))
            for key, units in UNIT_PREFERENCES.values()
        },
    }


def vehicle_label(car):
    suffix = car.vin[-6:]
    return car.name if car.name.endswith(suffix) else f"{car.name} · {suffix}"


def choices(cars):
    return [SelectOptionDict(value=car.vin, label=vehicle_label(car)) for car in cars]


def valid_selection(vins, available):
    return bool(vins) and len(vins) == len(set(vins)) and set(vins) <= available.keys()


class ChevyOnDemandConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        return ChevyOnDemandOptionsFlow()

    def __init__(self) -> None:
        self._client: VehicleClient | None = None
        self._attempt: BrowserAttempt | None = None
        self._vehicles: dict[str, Vehicle] = {}
        self._account = ""
        self._details = ""
        self._retry_at = 0.0

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        return await self._sign_in("user", user_input)

    async def async_step_reauth(self, entry_data: dict[str, Any]):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None):
        return await self._sign_in("reauth_confirm", user_input)

    async def _sign_in(self, step_id: str, user_input: dict[str, Any] | None):
        if self._client is None:
            device_id = (
                self._get_reauth_entry().data["device_id"]
                if self.source == config_entries.SOURCE_REAUTH else str(uuid4())
            )
            self._client = VehicleClient(GMAuth(async_get_clientsession(self.hass), device_id))
        auth = self._client.auth
        try:
            metadata = await auth.metadata()
        except CloudError:
            return self.async_abort(reason="sign_in_unavailable")

        error = None
        if user_input is not None and self._attempt is not None:
            try:
                await auth.authorize(self._attempt, user_input["redirect"])
            except AuthError:
                error = "invalid_callback"
            except CloudError:
                error = "cannot_connect"
            else:
                self._attempt = None
                if not auth.subject:
                    return self.async_abort(reason="invalid_account")
                self._account = account_key(auth.subject)
                if self.source == config_entries.SOURCE_REAUTH:
                    if self._account != self._get_reauth_entry().unique_id:
                        return self.async_abort(reason="wrong_account")
                else:
                    await self.async_set_unique_id(self._account)
                    self._abort_if_unique_id_configured()
                return await self._discover()
        if self._attempt is None or self._attempt.consumed or monotonic() >= self._attempt.deadline:
            self._attempt = BrowserAttempt()
        return self.async_show_form(
            step_id=step_id,
            data_schema=CALLBACK_FORM,
            description_placeholders={"url": self._attempt.url(metadata["authorization_endpoint"])},
            errors={"base": error} if error else None,
        )

    async def _discover(self):
        assert self._client is not None
        try:
            records = await self._client.vehicles()
        except AuthError:
            return self.async_abort(reason="access_denied")
        except CloudError as err:
            if err.status in (401, 403):
                return self.async_abort(reason="access_denied")
            stage = {
                "microsoft_token": "GM account sign-in",
                "gm_token_exchange": "GM vehicle session exchange",
                "token_cooldown": "GM vehicle session cooldown",
                "discovery": "GM garage request",
            }.get(err.stage, "Vehicle discovery")
            status = f"HTTP {err.status}" if err.status else "No usable response"
            code = f" ({err.oauth_error})" if err.oauth_error else ""
            self._details = f"{stage} returned {status}{code}"
            self._retry_at = monotonic() + max(err.retry_after, 60 if err.status == 429 else 0)
            return self._retry_form()
        if not records:
            return self.async_abort(reason="no_vehicles")
        self._vehicles = {vehicle.vin: vehicle for vehicle in records}
        if self.source == config_entries.SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if not vehicles(entry).keys() & self._vehicles.keys():
                return self.async_abort(reason="wrong_account")
            try:
                await self._save()
            except OSError:
                return self._retry_form("cannot_save")
            return self.async_update_reload_and_abort(entry, data_updates={VERIFY_PUSH: True})
        for vin in used_elsewhere(self.hass):
            self._vehicles.pop(vin, None)
        if not self._vehicles:
            return self.async_abort(reason="vehicles_configured")
        return await self.async_step_vehicle()

    @callback
    def _retry_form(self, error: str = "cannot_connect"):
        return self.async_show_form(
            step_id="retry",
            data_schema=vol.Schema({}),
            description_placeholders={"status": self._details or "Try again."},
            errors={"base": error},
        )

    async def async_step_retry(self, user_input: dict[str, Any] | None = None):
        if user_input is None or monotonic() < self._retry_at:
            return self._retry_form()
        return await self._discover()

    async def _save(self) -> None:
        assert self._client is not None and self._client.auth.subject is not None
        await token_store(self.hass, self._account).async_save({
            "refresh_token": self._client.auth.refresh_token,
            "subject": self._client.auth.subject,
        })

    async def async_step_vehicle(self, user_input: dict[str, Any] | None = None):
        errors = {}
        if user_input is not None:
            vin = user_input["vin"]
            selected = [vin] if isinstance(vin, str) else vin
            errors = _validate_intervals(user_input)
            if not valid_selection(selected, self._vehicles) or used_elsewhere(self.hass).intersection(selected):
                errors["base"] = "invalid_vehicle"
            elif not errors:
                try:
                    await self._save()
                except OSError:
                    errors["base"] = "cannot_save"
                else:
                    assert self._client is not None
                    options = {key: value for key, value in user_input.items() if key != "vin"}
                    cars = [self._vehicles[key] for key in selected]
                    # These are explicit setup choices. Later additions start on demand.
                    if len(cars) > 1:
                        options[SETTINGS] = {
                            car.vin: {k: v for k, v in options.items() if k in POLL_KEYS}
                            for car in cars[1:]
                        }
                    return self.async_create_entry(
                        title=cars[0].name,
                        data={
                            **garage_data(cars),
                            "device_id": self._client.auth.device_id,
                            INITIAL_READ_PENDING: True,
                        },
                        options=options,
                    )
        return self.async_show_form(
            step_id="vehicle",
            data_schema=vol.Schema({
                vol.Required("vin"): SelectSelector(SelectSelectorConfig(
                    options=choices(self._vehicles.values()), multiple=len(self._vehicles) > 1,
                )),
                **settings_fields(user_input or {}, new=True),
            }),
            errors=errors or None,
        )


class ChevyOnDemandOptionsFlow(config_entries.OptionsFlow):
    """Only discover vehicles on explicit request. Ordinary edits work offline."""

    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        cars = vehicles(entry)
        fields = settings_fields(entry.options)
        actions = [SelectOptionDict(value="save", label="Save settings"),
                   SelectOptionDict(value="garage", label="Manage vehicles")]
        for car in list(cars.values())[1:]:
            actions.append(SelectOptionDict(value=car.vin, label=f"Polling · {vehicle_label(car)}"))
        fields[vol.Required("next_step", default="save")] = SelectSelector(SelectSelectorConfig(options=actions))
        errors = {}
        if user_input is not None:
            action = user_input.pop("next_step", "save")
            errors = _validate_intervals(user_input)
            self._changes = user_input
            self._membership = tuple(cars)
            if not errors:
                if action == "save":
                    return self._finish()
                if action == "garage":
                    return await self._discover(cars)
                self._target = action
                return await self.async_step_polling()
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(fields), errors=errors or None,
            description_placeholders={"vehicle": vehicle_label(cars[entry.data["vin"]])},
        )

    async def async_step_polling(self, user_input=None):
        current = local_options(self.config_entry, self._target)
        errors = {}
        if user_input is not None:
            errors = _validate_intervals(user_input)
            if not errors:
                return self._finish(polling=user_input)
        car = vehicles(self.config_entry)[self._target]
        return self.async_show_form(
            step_id="polling",
            data_schema=vol.Schema({k: v for k, v in settings_fields(current).items() if k.schema in POLL_KEYS}),
            description_placeholders={"vehicle": vehicle_label(car)},
            errors=errors or None,
        )

    async def _discover(self, current):
        entry = self.config_entry
        if not hasattr(entry, "runtime_data"):
            return self.async_abort(reason="garage_unavailable")
        owner = entry.runtime_data
        try:
            async with owner.request_lock:
                if owner.in_cooldown:
                    return self.async_abort(reason="garage_unavailable")
                records = await owner.client.vehicles()
        except AuthError:
            entry.async_start_reauth_if_available(self.hass)
            return self.async_abort(reason="garage_unavailable")
        except CloudError as err:
            owner.record_retry(err)
            return self.async_abort(reason="garage_unavailable")
        except OSError:
            return self.async_abort(reason="garage_unavailable")

        # Keep existing selections even on a partial garage response. Only
        # add vehicles from the intersection of GM garage and token grants.
        blocked = used_elsewhere(self.hass, entry)
        self._current = current
        self._available = dict(current)
        for car in records:
            if car.vin not in blocked:
                self._available.setdefault(car.vin, car)
        return await self.async_step_vehicles()

    async def async_step_vehicles(self, user_input=None):
        errors = {}
        if user_input is not None:
            vins = user_input["vehicles"]
            if not valid_selection(vins, self._available):
                errors["base"] = "invalid_vehicle"
            else:
                # The UI may reorder the list. Never move a retained primary.
                self._selected = [car for vin, car in self._available.items() if vin in vins]
                self._removed = [car for vin, car in self._current.items() if vin not in vins]
                if self._removed:
                    return await self.async_step_confirm_remove()
                return self._finish(selected=self._selected)
        return self.async_show_form(
            step_id="vehicles", data_schema=vol.Schema({
                vol.Required("vehicles", default=list(self._current)): SelectSelector(
                    SelectSelectorConfig(options=choices(self._available.values()), multiple=True)
                ),
            }), errors=errors or None,
        )

    async def async_step_confirm_remove(self, user_input=None):
        if user_input is not None:
            if user_input["confirm"]:
                return self._finish(selected=self._selected)
            return await self.async_step_vehicles()
        return self.async_show_form(
            step_id="confirm_remove", data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={"vehicles": ", ".join(
                vehicle_label(car) for car in self._removed
            )},
        )

    def _finish(self, *, selected=None, polling=None):
        entry = self.config_entry
        if self._membership != tuple(vehicles(entry)):
            return self.async_abort(reason="garage_changed")
        options = {**entry.options, **self._changes}
        if polling is not None:
            current = local_options(entry, self._target)
            values = {k: v for k, v in current.items() if k in LOCAL_KEYS}
            options = with_local_options(entry, self._target, options, {**values, **polling})
        if selected and selected != list(self._current.values()):
            added = {car.vin for car in selected} - self._current.keys()
            if added & used_elsewhere(self.hass, entry):
                return self.async_abort(reason="garage_changed")
            data, options = change_selection(entry, selected, options)
            async_apply_unit_options(self.hass, entry, options)
            self.hass.config_entries.async_update_entry(
                entry, data=data, title=selected[0].name, options=options,
            )
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        else:
            async_apply_unit_options(self.hass, entry, options)
        return self.async_create_entry(title="", data=options)
