"""Native Chevrolet sensors with on-demand or scheduled refreshes."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .ev_push import EVResponse, merge_ev_record, reported_time
from .gm_auth import GMAuth
from .http import AuthError, CloudError
from .notification_history import Notification
from .push import CONF_PUSH, VERIFY_PUSH, PushManager, belongs_to
from .push_api import Notifications
from .snapshot import Snapshot
from .status_poll import merge_status, status_sections
from .storage import DOMAIN, history_store, push_store, snapshot_store, token_store, valid_session
from .vehicle import (
    CABIN_START_COMMAND, CABIN_TEMPERATURE_C, CABIN_TEMPERATURES_C, DIRECT_COMMANDS, ROUTE_NOT_IMPLEMENTED,
    Command, CommandPoll, CommandReceipt, CommandStatus, Metrics, VehicleClient,
)

CONFIG_ENTRY_MINOR_VERSION = 4
CONF_POLL_INTERVAL = "poll_interval_minutes"
INITIAL_READ_PENDING = "initial_read_pending"
COMMAND_STATUS_INTERVAL = 6
COMMAND_STATUS_TIMEOUT = 90
MANUAL_REFRESH_STATUS = "manual_refresh_status"
EV_REFRESH_STATUS = "ev_refresh_status"
PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.DEVICE_TRACKER, Platform.NUMBER, Platform.SELECT, Platform.SENSOR]
_LOGGER = logging.getLogger(__name__)


@dataclass
class RefreshResult:
    started_at: str
    status: str = "In progress"
    finished_at: str | None = None
    detail: str | None = None


class OnDemandCoordinator(DataUpdateCoordinator[Snapshot]):
    """Share vehicle reads and the GM cooldown across all refresh triggers."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: VehicleClient) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=self._interval(entry))
        self.client = client
        self.vin = entry.data["vin"]
        self.is_electric = entry.data.get("is_electric")
        self.device = DeviceInfo(
            identifiers={(DOMAIN, self.vin)},
            manufacturer=entry.data["make"] or "Chevrolet",
            model=entry.data["model"] or None,
            name=entry.title,
        )
        self._request = asyncio.Lock()
        # Push can arrive while an HTTP refresh is waiting for the vehicle.
        # Serialize only the final cache writes and compare timestamps there.
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_store = snapshot_store(hass, entry.entry_id)
        self.push = PushManager(hass, entry, self)
        self._retry_at = 0.0
        self.refresh_results: dict[str, RefreshResult] = {}
        self.command_result: str | None = None
        self._pending_command: tuple[Command, str, float] | None = None
        self._command_monitor: asyncio.Task[None] | None = None
        self._early_replies: dict[str, bool] | None = None
        self._ev_query: str | None = None

    @staticmethod
    def _interval(entry: ConfigEntry) -> timedelta | None:
        minutes = entry.options.get(CONF_POLL_INTERVAL, 0)
        return timedelta(minutes=minutes) if minutes else None

    async def async_apply_options(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        await self.push.configure()
        interval = self._interval(entry)
        if interval == self.update_interval:
            return
        self._async_unsub_refresh()
        self.update_interval = interval
        if self._listeners and not hass.is_stopping:
            self._schedule_refresh()

    @contextmanager
    def _track_refresh(self, key: str) -> Iterator[RefreshResult]:
        if self._request.locked() or any(result.finished_at is None for result in self.refresh_results.values()):
            raise HomeAssistantError("A Chevrolet request is already in progress.")
        result = self.refresh_results[key] = RefreshResult(dt_util.utcnow().isoformat())
        self.async_update_listeners()
        try:
            if monotonic() < self._retry_at:
                raise HomeAssistantError("Chevrolet requests are temporarily in cooldown.")
            yield result
        except HomeAssistantError as err:
            result.detail = result.detail or str(err)
            raise
        except asyncio.CancelledError:
            result.status = "Canceled"
            raise
        finally:
            if result.status == "In progress":
                result.status = "Failed"
            result.finished_at = dt_util.utcnow().isoformat()
            self.async_update_listeners()

    async def async_read_now(self) -> str:
        with self._track_refresh(MANUAL_REFRESH_STATUS) as result:
            await self.async_refresh()
            if not self.last_update_success and isinstance(self.last_exception, (ConfigEntryAuthFailed, UpdateFailed)):
                result.detail = str(self.last_exception)
            snapshot = self.data if self.last_update_success else None
            if snapshot is not None and snapshot.errors:
                result.detail = ", ".join(f"{source.capitalize()} ({error})" for source, error in snapshot.errors.items())
            if snapshot is None or not snapshot.completed_reads:
                raise HomeAssistantError("Chevrolet could not refresh vehicle data. Check Diagnostic for details.")
            result.status = "Partial" if snapshot.errors else "Completed"
            return result.status

    async def async_refresh_ev_now(self) -> None:
        """Request one EV snapshot and keep the other sources' readings and timestamps."""
        with self._track_refresh(EV_REFRESH_STATUS) as result:
            async with self._request:
                try:
                    self._ev_query = str(uuid4())
                    metrics = await self.client.metrics(self.vin, refresh=True, request_id=self._ev_query)
                except AuthError:
                    self.config_entry.async_start_reauth_if_available(self.hass)
                    raise HomeAssistantError("Sign in to Chevrolet again.") from None
                except CloudError as err:
                    self._record_retry(err)
                    if err.reason in {"unexpected_payload", "transport", "invalid_json"} and result.status == "Completed":
                        return
                    raise HomeAssistantError(f"GM EV refresh failed. {err}.") from None
                except OSError:
                    raise HomeAssistantError("Could not save the Chevrolet session.") from None
                finally:
                    self._ev_query = None

                if result.status == "Failed":
                    raise HomeAssistantError("GM reported the EV refresh failed.")
                async with self._snapshot_lock:
                    if not self._keep_newer_ev(metrics):
                        await self._publish_ev(metrics, dt_util.utcnow().isoformat(), pushed=False)
                result.status = "Completed"

    def _keep_newer_ev(self, incoming: Metrics | None) -> bool:
        """A delayed HTTP read must not undo a newer push or status measurement."""
        if not self.data or not self.data.ev_source or not self.data.metrics:
            return False
        current = reported_time(self.data.metrics.extra)
        stamp = reported_time(incoming.extra) if incoming else None
        return current is not None and (stamp is None or stamp <= current)

    async def async_apply_ev_push(self, fields: dict, received_at: str) -> str:
        """Update only EV readings, without a GM request or a command confirmation."""
        async with self._snapshot_lock:
            current = self.data.metrics if self.data else None
            previous = reported_time(current.extra) if current else None
            stamp = reported_time(fields)
            if stamp is None or (previous is not None and stamp < previous):
                return "stale"
            if stamp == previous:
                return "duplicate"
            await self._publish_ev(merge_ev_record(current, fields), received_at, pushed=True)
            return "applied"

    async def _publish_ev(self, metrics: Metrics, received_at: str, *, pushed: bool) -> None:
        snapshot = self.data or Snapshot()
        snapshot.metrics = metrics
        snapshot.ev_source = "push" if pushed else None
        snapshot.fetched_at["charging"] = received_at
        snapshot.cached_sources.discard("charging")
        snapshot.errors.pop("charging", None)
        snapshot.completed_reads = max(snapshot.completed_reads, 1)
        await self._snapshot_store.async_save(snapshot.as_cache())
        if pushed:
            self._publish_measurements(snapshot)
        else:
            self.async_set_updated_data(snapshot)

    def _publish_measurements(self, snapshot: Snapshot) -> None:
        """Keep the user's scheduled health and controls reads on their original interval."""
        if self.data is not None and self.last_update_success:
            self.async_update_listeners()
        else:
            self.async_set_updated_data(snapshot)

    async def _async_update_data(self) -> Snapshot:
        async with self._request:
            if monotonic() < self._retry_at:
                raise UpdateFailed("Chevrolet requests are temporarily in cooldown.")
            return await self._read_snapshot()

    async def async_restore_cache(self) -> None:
        try:
            saved = await self._snapshot_store.async_load()
        except (HomeAssistantError, OSError):
            _LOGGER.warning("Could not load the cached vehicle readings")
        else:
            if snapshot := Snapshot.from_cache(saved, include_ev=self.is_electric is not False):
                self.async_set_updated_data(snapshot)

    async def async_remove_cache(self) -> None:
        async with self._request:
            await self._snapshot_store.async_remove()

    async def _read_snapshot(self) -> Snapshot:
        snapshot = Snapshot()
        if previous := self.data:
            snapshot.metrics = previous.metrics
            snapshot.ev_source = previous.ev_source
            snapshot.health = previous.health
            snapshot.polled_health = dict(previous.polled_health)
            snapshot.capability = previous.capability
            snapshot.fetched_at = dict(previous.fetched_at)
            snapshot.cached_sources = set(previous.fetched_at)

        async def read[T](name: str, load: Callable[[str], Awaitable[T]]) -> T | None:
            if monotonic() < self._retry_at:
                snapshot.errors[name] = "Deferred by GM rate limit"
                return None
            try:
                result = await load(self.vin)
            except CloudError as err:
                self._record_retry(err)
                snapshot.errors[name] = str(err)
                return None
            snapshot.completed_reads += 1
            snapshot.fetched_at[name] = dt_util.utcnow().isoformat()
            snapshot.cached_sources.discard(name)
            return result

        try:
            # Refresh the GM session once. Requests below reuse the current access token.
            await self.client.auth.access_token()
            if self.is_electric is not False and (metrics := await read("charging", self.client.metrics)) is not None:
                snapshot.metrics = metrics
                snapshot.ev_source = None
            if health := await read("health", self.client.health):
                snapshot.health = health
                snapshot.polled_health.clear()
            if capability := await read("controls", self.client.capabilities):
                snapshot.capability = capability
        except AuthError:
            raise ConfigEntryAuthFailed("Sign in to Chevrolet again.") from None
        except CloudError as err:
            self._record_retry(err)
            raise UpdateFailed(str(err)) from None
        except OSError:
            raise UpdateFailed("Could not save the Chevrolet session.") from None
        async with self._snapshot_lock:
            # Health and controls can finish well after a push arrived.
            if self._keep_newer_ev(snapshot.metrics):
                latest = self.data
                snapshot.metrics = latest.metrics
                snapshot.ev_source = latest.ev_source
                snapshot.fetched_at["charging"] = latest.fetched_at["charging"]
                if "charging" in latest.cached_sources:
                    snapshot.cached_sources.add("charging")
                else:
                    snapshot.cached_sources.discard("charging")
            if snapshot.fetched_at.keys() - snapshot.cached_sources:
                await self._snapshot_store.async_save(snapshot.as_cache())
            return snapshot

    def _record_retry(self, err: CloudError) -> None:
        delay = max(err.retry_after, 60 if err.status == 429 else 0)
        self._retry_at = max(self._retry_at, monotonic() + delay)

    def command_available(self, command: Command) -> bool:
        return (
            self.last_update_success and self.data is not None
            and self.data.capability.controls.get(command) == "eligible"
        )

    @property
    def cabin_temperature_available(self) -> bool:
        return (
            self.command_available(Command.START)
            and self.is_electric is not False
            and (self.is_electric is True or self.data.metrics is not None)
            and self.data.capability.advertised.get(CABIN_START_COMMAND) == "eligible"
            and CABIN_START_COMMAND not in self.data.capability.unsupported_routes
        )

    @property
    def cabin_temperature_c(self) -> int | None:
        value = self.config_entry.options.get(CABIN_TEMPERATURE_C)
        return value if type(value) is int and value in CABIN_TEMPERATURES_C else None

    def _set_command_result(self, command: Command, status: str) -> None:
        self.command_result = f"{command}: {status}"
        self.async_update_listeners()

    def _cancel_monitor(self) -> None:
        self._pending_command = None
        if self._command_monitor is not None:
            self._command_monitor.cancel()
            self._command_monitor = None

    async def _async_monitor_command(self, command: Command, receipt: CommandReceipt, deadline: float) -> None:
        """Wait for push. Only poll a trusted status link while the receiver is offline."""
        try:
            async with asyncio.timeout(max(0, deadline - monotonic())):
                while True:
                    await self.push.disconnected.wait()
                    await asyncio.sleep(COMMAND_STATUS_INTERVAL)
                    if self.push.connected:
                        continue
                    async with self._request:
                        # The receiver may reconnect while another read holds the lock.
                        if self.push.connected:
                            continue
                        if monotonic() >= deadline:
                            raise TimeoutError
                        if monotonic() < self._retry_at:
                            self._set_command_result(command, "status check stopped during GM cooldown")
                            return
                        poll = await self.client.command_status(
                            self.vin, receipt, can_check=self.push.disconnected.is_set
                        )
                        if poll.status != CommandStatus.IN_PROGRESS:
                            break
        except TimeoutError:
            self._pending_command = None
            self._set_command_result(command, "timed out, completion unconfirmed")
        except AuthError:
            self.config_entry.async_start_reauth_if_available(self.hass)
            self._set_command_result(command, "status unavailable, sign in to Chevrolet again")
        except CloudError as err:
            self._record_retry(err)
            self._set_command_result(command, f"status unavailable ({err})")
        except OSError:
            self._set_command_result(command, "status unavailable (GM session unavailable)")
        else:
            status = await self._handle_status_poll(command, poll)
            if status != CommandStatus.SUBMITTED:
                self._pending_command = None
            self._set_command_result(command, status)

    async def _handle_status_poll(self, command: Command, poll: CommandPoll) -> CommandStatus:
        """Process a final reply even when no diagnostic payload will be retained."""
        if not poll.payload or poll.status == CommandStatus.SUBMITTED:
            return poll.status
        parts = status_sections(poll.payload, self.vin, self.client.known_ev_id(self.vin))
        if not parts:
            return CommandStatus.SUBMITTED
        now = dt_util.utcnow()
        outcome = None
        if poll.status in {CommandStatus.COMPLETED, CommandStatus.PARTIAL_SUCCESS}:
            try:
                async with self._snapshot_lock:
                    snapshot = self.data or Snapshot()
                    outcome = merge_status(snapshot, parts, now, electric=self.is_electric is not False)
                    if outcome == "applied":
                        await self._snapshot_store.async_save(snapshot.as_cache())
                        self._publish_measurements(snapshot)
            except (HomeAssistantError, CloudError, OSError, ValueError, TypeError, OverflowError):
                _LOGGER.warning("Could not apply vehicle readings from command status")
                outcome = "failed"
        if self.push.history.save_payloads:
            item = Notification(
                now.isoformat(), "command_response", None, "matched", "not_applicable",
                source="status_poll", command=command.value, telemetry_result=outcome,
            )
            self.push.history.add(item, poll.payload)
        return poll.status

    def confirm_push(self, reply: EVResponse) -> None:
        """Only an exact, live reference can resolve a request. Never infer physical state."""
        if not reply.ref:
            return
        if reply.ref == self._ev_query:
            if not reply.success or reply.fields is not None:
                result = self.refresh_results[EV_REFRESH_STATUS]
                result.status = "Completed" if reply.success else "Failed"
                self._ev_query = None
                self.async_update_listeners()
            return
        if self._early_replies is not None:
            # A delivery can race the POST response containing the request ID.
            if len(self._early_replies) < 8:
                self._early_replies.setdefault(reply.ref, reply.success)
            return
        if self._pending_command:
            command, request_id, expires = self._pending_command
            if monotonic() > expires:
                self._pending_command = None
            elif request_id == reply.ref:
                self._cancel_monitor()
                self._set_command_result(command, CommandStatus.COMPLETED if reply.success else CommandStatus.FAILED)

    async def async_send(self, command: Command, level: int | None = None) -> None:
        if not self.command_available(command):
            raise HomeAssistantError("GM has not reported that this control is eligible. Read vehicle data first.")
        if self._request.locked():
            raise HomeAssistantError("A Chevrolet request is already in progress.")
        async with self._request:
            if monotonic() < self._retry_at:
                raise HomeAssistantError("GM asked us to wait before sending a request.")
            self._cancel_monitor()
            deadline = monotonic() + COMMAND_STATUS_TIMEOUT
            self._early_replies = early = {}
            try:
                temperature = self.cabin_temperature_c if command == Command.START and self.cabin_temperature_available else None
                if temperature is None:
                    receipt = await self.client.send(self.vin, command, level)
                else:
                    receipt = await self.client.send(self.vin, command, level, cabin_temperature_c=temperature)
            except AuthError:
                self.config_entry.async_start_reauth_if_available(self.hass)
                self._set_command_result(command, "sign in to Chevrolet again")
                raise HomeAssistantError("Sign in to Chevrolet again.") from None
            except (CloudError, OSError) as err:
                status = "GM session unavailable"
                if isinstance(err, CloudError):
                    self._record_retry(err)
                    stage = {
                        "command_eligibility": "Checking eligibility",
                        "ev_session": "Opening the EV session",
                        "ev_command": "Submitting the EV command",
                        "vehicle_command": "Submitting the command",
                        "gm_token_exchange": "Opening the GM vehicle session",
                        "microsoft_token": "Refreshing the GM account session",
                    }.get(err.stage)
                    status = f"{stage} returned {err}" if stage else str(err)
                    if err.gm_error_code is not None:
                        status = f"{status} (GM code {err.gm_error_code})"
                    if err.reason == "command_not_eligible":
                        self.data.capability.controls[command] = "eligibility changed"
                        status = "GM no longer reports eligibility"
                    elif err.reason == "command_route_not_implemented":
                        self.data.capability.controls[command] = ROUTE_NOT_IMPLEMENTED
                        status = "GM advertises a command route this integration has not implemented"
                    elif err.reason == "cabin_temperature_not_eligible":
                        self.data.capability.advertised[CABIN_START_COMMAND] = "eligibility changed"
                        status = "GM no longer reports eligibility for cabin preconditioning"
                    elif err.reason == "cabin_temperature_route_not_implemented":
                        control_support = self.data.capability
                        control_support.unsupported_routes = (*control_support.unsupported_routes, CABIN_START_COMMAND)
                        status = "GM advertises a cabin preconditioning route this integration has not implemented"
                    if err.reason in {"command_not_eligible", "command_route_not_implemented", "cabin_temperature_not_eligible",
                                      "cabin_temperature_route_not_implemented"} and "controls" in self.data.fetched_at:
                        await self._snapshot_store.async_save(self.data.as_cache())
                self._set_command_result(command, status)
                raise HomeAssistantError(f"{status}. Vehicle execution was not verified.") from None
            finally:
                self._early_replies = None
            if receipt.status in {CommandStatus.FAILED, CommandStatus.CANCELED}:
                self._set_command_result(command, receipt.status)
                raise HomeAssistantError(f"Command {receipt.status}.")
            if receipt.status in {CommandStatus.SUBMITTED, CommandStatus.IN_PROGRESS}:
                if receipt.request_id and receipt.request_id in early:
                    status = CommandStatus.COMPLETED if early[receipt.request_id] else CommandStatus.FAILED
                    self._set_command_result(command, status)
                    if status == CommandStatus.FAILED:
                        raise HomeAssistantError(f"Command {status}.")
                    return
                if receipt.request_id and monotonic() < deadline:
                    self._pending_command = command, receipt.request_id, deadline
                    if receipt.status == CommandStatus.IN_PROGRESS and receipt.status_url:
                        self._command_monitor = self.config_entry.async_create_background_task(
                            self.hass, self._async_monitor_command(command, receipt, deadline), f"{DOMAIN} command status",
                        )
                        self._set_command_result(command, CommandStatus.IN_PROGRESS)
                        return
                self._set_command_result(command, "accepted, completion unconfirmed")
                return
            self._set_command_result(command, receipt.status)


type ChevyConfigEntry = ConfigEntry[OnDemandCoordinator]


async def async_migrate_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> bool:
    if entry.version != 1:
        return False
    if entry.minor_version < CONFIG_ENTRY_MINOR_VERSION:
        registry = er.async_get(hass)
        vin = entry.data["vin"]
        for command in Command:
            if command == Command.SET_LIMIT:
                continue
            entity_id = registry.async_get_entity_id("button", DOMAIN, f"{vin}_command_{command.name.lower()}")
            if not entity_id or not (entity := registry.async_get(entity_id)) or entity.config_entry_id != entry.entry_id:
                continue
            if command in DIRECT_COMMANDS:
                if entity.hidden_by == er.RegistryEntryHider.INTEGRATION:
                    registry.async_update_entity(entity_id, hidden_by=None)
            else:
                registry.async_update_entity(
                    entity_id, device_id=None, hidden_by=entity.hidden_by or er.RegistryEntryHider.INTEGRATION,
                )
        for platform, suffix in (("select", "actions_doors"), ("switch", "remote_climate_request")):
            entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{vin}_{suffix}")
            if entity_id and (entity := registry.async_get(entity_id)) and entity.config_entry_id == entry.entry_id:
                registry.async_update_entity(
                    entity_id, device_id=None,
                    disabled_by=entity.disabled_by or er.RegistryEntryDisabler.INTEGRATION,
                    hidden_by=entity.hidden_by or er.RegistryEntryHider.INTEGRATION,
                )
        hass.config_entries.async_update_entry(entry, minor_version=CONFIG_ENTRY_MINOR_VERSION)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> bool:
    """Restore the account and read telemetry once for a newly added vehicle."""
    if not entry.unique_id:
        raise ConfigEntryAuthFailed("Sign in to Chevrolet again.")
    store = token_store(hass, entry.unique_id)
    saved = await store.async_load()
    if not valid_session(saved, entry.unique_id):
        raise ConfigEntryAuthFailed("Sign in to Chevrolet again.")

    async def save(refresh_token: str) -> None:
        await store.async_save({"refresh_token": refresh_token, "subject": saved["subject"]})

    auth = GMAuth(
        async_get_clientsession(hass),
        entry.data["device_id"],
        saved["refresh_token"],
        subject=saved["subject"],
        save=save,
    )
    coordinator = entry.runtime_data = OnDemandCoordinator(hass, entry, VehicleClient(auth))
    await coordinator.async_restore_cache()
    await coordinator.push.async_restore_history()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    data = dict(entry.data)
    first = data.pop(INITIAL_READ_PENDING, False)
    verify = data.pop(VERIFY_PUSH, False)
    if first or verify:
        options = {CONF_PUSH: True, **entry.options}
        hass.config_entries.async_update_entry(entry, data=data, options=options)
    entry.async_on_unload(entry.add_update_listener(coordinator.async_apply_options))
    if first:
        await coordinator.async_refresh()
    await coordinator.push.configure(verify=verify)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    entry.runtime_data._cancel_monitor()
    await entry.runtime_data.push.configure(stop=True)
    await entry.runtime_data.push.history.async_close()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ChevyConfigEntry) -> None:
    coordinator = getattr(entry, "runtime_data", None)
    # Revoke only this device while the session is available. Clean up locally
    # even when the remote service is unavailable or a store is unreadable.
    receiver = push_store(hass, entry)
    if entry.unique_id:
        store = token_store(hass, entry.unique_id)
        try:
            record = await receiver.async_load()
            if belongs_to(record, entry) and record.get("registered"):
                if coordinator is not None:
                    client = coordinator.client
                else:
                    saved = await store.async_load()
                    if not valid_session(saved, entry.unique_id):
                        raise AuthError
                    client = VehicleClient(GMAuth(
                        async_get_clientsession(hass), entry.data["device_id"],
                        saved["refresh_token"], subject=saved["subject"],
                    ))
                async with asyncio.timeout(25):
                    await Notifications(client, entry.data["vin"]).unregister()
        except Exception:
            _LOGGER.warning("Could not confirm removal of the Home Assistant notification device at GM")
        if coordinator is not None:
            await coordinator.client.auth.remove(store.async_remove)
        else:
            await store.async_remove()
    await receiver.async_remove()
    await history_store(hass, entry).async_remove()
    if coordinator is not None:
        await coordinator.async_remove_cache()
    else:
        await snapshot_store(hass, entry.entry_id).async_remove()
