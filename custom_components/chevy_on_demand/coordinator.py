"""Coordinate vehicle reads, refresh results and the shared Home Assistant snapshot."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .command_push import CommandReply
from .commands import CommandManager
from .digital_twin import Reading
from .ev_metrics import Metrics, merge_ev_record, reported_time
from .ev_push import EVResponse
from .ev_session import error_detail
from .full_poll import FullPoll
from .garage import CONF_POLL_INTERVAL, local_options, vehicles
from .http import AuthError, CloudError
from .notification_history import Notification
from .push import PushManager
from .snapshot import Snapshot
from .status_poll import merge_status, status_sections
from .storage import DOMAIN, schedule_store, snapshot_store, vehicle_key
from .twin_poll import TwinPoll
from .vehicle import (
    CABIN_START_COMMAND,
    CABIN_TEMPERATURE_C,
    CABIN_TEMPERATURES_C,
    CHARGING_CONTROLS,
    Command,
    CommandPoll,
    CommandStatus,
    Vehicle,
    VehicleClient,
)

MANUAL_REFRESH_STATUS = "manual_refresh_status"
EV_REFRESH_STATUS = "ev_refresh_status"
_LOGGER = logging.getLogger(__name__)


@dataclass
class RefreshResult:
    started_at: str
    status: str = "In progress"
    finished_at: str | None = None
    detail: str | None = None


class OnDemandCoordinator(DataUpdateCoordinator[Snapshot]):
    """Share vehicle reads and the GM cooldown across all refresh triggers."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: VehicleClient, *, vehicle: Vehicle) -> None:
        self.vin = vehicle.vin
        self.garage = {self.vin: self}
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=self._interval(entry)
        )
        self.client = client
        self.is_electric = vehicle.is_electric
        self.device = DeviceInfo(
            identifiers={(DOMAIN, self.vin)},
            manufacturer=vehicle.make or "Chevrolet",
            model=vehicle.model or None,
            name=vehicle.name,
        )
        # Serialize outbound reads, commands and status checks. Push must
        # still be able to update sensors while HTTP waits for the vehicle.
        self.request_lock = asyncio.Lock()
        # Compare timestamps and persist the winner under this shorter lock.
        self._snapshot_lock = asyncio.Lock()
        self._snapshot_store = snapshot_store(hass, vehicle_key(entry, self.vin))
        self.push = PushManager(hass, entry, self)
        self._retry_at = 0.0
        self.full = FullPoll(schedule_store(hass, vehicle_key(entry, self.vin)))
        self.twin = TwinPoll(self)
        self.refresh_results: dict[str, RefreshResult] = {}
        self.commands = CommandManager(self)
        self._ev_query: str | None = None

    @property
    def poll_options(self):
        return local_options(self.config_entry, self.vin)

    def _interval(self, entry: ConfigEntry) -> timedelta | None:
        minutes = local_options(entry, self.vin).get(CONF_POLL_INTERVAL, 0)
        return timedelta(minutes=minutes) if minutes else None

    async def async_apply_options(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        if tuple(vehicles(entry)) != tuple(self.garage):
            return  # Pending membership reload owns the transition.
        await self.push.configure()
        await self.twin.configure()
        interval = self._interval(entry)
        if interval == self.update_interval:
            return
        self._async_unsub_refresh()
        self.update_interval = interval
        await self.full.configure(interval)
        self.async_update_listeners()
        if self._listeners and not hass.is_stopping:
            self._schedule_refresh()

    @callback
    def _schedule_refresh(self) -> None:
        """Let HA own cancellation and debouncing, with a shorter first delay on reload."""
        interval = self.update_interval
        if interval and self.full.due:
            seconds = (self.full.due - dt_util.utcnow()).total_seconds()
            self.update_interval = timedelta(seconds=max(5, seconds))
        try:
            super()._schedule_refresh()
        finally:
            self.update_interval = interval

    async def _handle_refresh_interval(self, _now=None) -> None:
        # Only the HA timer consumes a slot. Manual and alert reads leave it in place.
        if self.update_interval is None:
            return
        self.full.advance(self.update_interval)
        await super()._handle_refresh_interval(_now)

    @contextmanager
    def _track_refresh(self, key: str) -> Iterator[RefreshResult]:
        if self.request_lock.locked() or any(
            result.finished_at is None for result in self.refresh_results.values()
        ):
            raise HomeAssistantError("A Chevrolet request is already in progress.")
        result = self.refresh_results[key] = RefreshResult(dt_util.utcnow().isoformat())
        self.async_update_listeners()
        try:
            if self.in_cooldown:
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
            if not self.last_update_success and isinstance(
                self.last_exception, (ConfigEntryAuthFailed, UpdateFailed)
            ):
                result.detail = str(self.last_exception)
            snapshot = self.data if self.last_update_success else None
            if snapshot is not None and snapshot.errors:
                result.detail = ", ".join(
                    f"{source.capitalize()} ({error})" for source, error in snapshot.errors.items()
                )
            if snapshot is None or not snapshot.completed_reads:
                raise HomeAssistantError(
                    "Chevrolet could not refresh vehicle data. Check Diagnostic for details."
                )
            result.status = "Partial" if snapshot.errors else "Completed"
            return result.status

    async def async_refresh_ev_now(self) -> None:
        """Request one EV snapshot and keep the other sources' readings and timestamps."""
        with self._track_refresh(EV_REFRESH_STATUS) as result:
            async with self.request_lock:
                try:
                    self._ev_query = str(uuid4())
                    metrics = await self.client.metrics(self.vin, refresh=True, request_id=self._ev_query)
                except AuthError:
                    self.config_entry.async_start_reauth_if_available(self.hass)
                    raise HomeAssistantError("Sign in to Chevrolet again.") from None
                except CloudError as err:
                    self.record_retry(err)
                    if (
                        err.reason in {"unexpected_payload", "transport", "invalid_json"}
                        and result.status == "Completed"
                    ):
                        return
                    raise HomeAssistantError(f"GM EV refresh failed. {error_detail(err)}.") from None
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
            if check := self.commands.charge_check:
                check.observe(fields)
            await self._publish_ev(merge_ev_record(current, fields), received_at, pushed=True, fields=fields)
            return "applied"

    async def _publish_ev(self, metrics: Metrics, received_at: str, *, pushed: bool, fields=None) -> None:
        if not pushed and (check := self.commands.charge_check):
            check.observe(metrics.extra)
        snapshot = self.data or Snapshot()
        if fields:
            snapshot.note_partial_ev(fields, received_at)
        else:
            snapshot.ev_times.clear()
        snapshot.metrics = metrics
        snapshot.ev_source = "push" if pushed else None
        snapshot.fetched_at["charging"] = received_at
        snapshot.cached_sources.discard("charging")
        snapshot.errors.pop("charging", None)
        snapshot.merge_twin({})
        # Only a recent multi-field measurement can replace a scheduled sample.
        stamp = reported_time(fields) if fields else None
        fresh = bool(stamp and {"soc", "ravg", "ign", "cstate", "cplug"} <= fields.keys()
                     and 0 <= dt_util.utcnow().timestamp() - stamp < 60)
        self.twin.measurements_changed(fresh_push=fresh)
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

    async def async_apply_twin(self, readings) -> list[str]:
        """Push can land while the query is in flight. Merge against the latest snapshot."""
        async with self._snapshot_lock:
            snapshot = self.data or Snapshot()
            updated = snapshot.merge_twin(readings)
            previous = snapshot.last_trip
            new_end = snapshot.observe_trip(readings.get("odometer"))
            if updated or new_end:
                self.data = snapshot
                await self._snapshot_store.async_save(snapshot.as_cache())
            # Establish the first baseline silently, even when the user upgrades.
            if new_end and previous and snapshot.last_trip.value > previous.value:
                self._trip_completed(snapshot.last_trip, previous)
            # The twin timer publishes once, without resetting the full refresh timer.
            return updated

    @callback
    def _trip_completed(self, current: Reading, previous: Reading) -> None:
        entity_id = er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, f"{self.vin}_data_status")
        self.hass.bus.async_fire("chevy_trip_completed", {
            "entity_id": entity_id,
            "config_entry_id": self.config_entry.entry_id,
            "ended_at": current.attributes()["reported_at"],
            "odometer_delta_km": round(current.value - previous.value, 3),
        })

    async def _async_update_data(self) -> Snapshot:
        async with self.request_lock:
            await self.full.flush()
            if self.in_cooldown:
                raise UpdateFailed("Chevrolet requests are temporarily in cooldown.")
            try:
                snapshot = await self._read_snapshot()
            except (HomeAssistantError, OSError):
                self.full.failure_count += 1
                raise
            self.full.observe(snapshot)
            return snapshot

    async def async_restore_cache(self) -> None:
        await self.full.configure(self.update_interval)
        try:
            saved = await self._snapshot_store.async_load()
        except HomeAssistantError, OSError:
            _LOGGER.warning("Could not load the cached vehicle readings")
        else:
            if snapshot := Snapshot.from_cache(saved, include_ev=self.is_electric is not False):
                self.async_set_updated_data(snapshot)

    async def async_remove_cache(self) -> None:
        async with self.request_lock:
            await self._snapshot_store.async_remove()

    async def _read_snapshot(self) -> Snapshot:
        snapshot = Snapshot()
        if previous := self.data:
            snapshot.metrics = previous.metrics
            snapshot.ev_times = dict(previous.ev_times)
            snapshot.ev_source = previous.ev_source
            snapshot.health = previous.health
            snapshot.polled_health = dict(previous.polled_health)
            snapshot.capability = previous.capability
            snapshot.fetched_at = dict(previous.fetched_at)
            snapshot.cached_sources = set(previous.fetched_at)

        async def read[T](name: str, load: Callable[[str], Awaitable[T]]) -> T | None:
            if self.in_cooldown:
                snapshot.errors[name] = "Deferred by GM rate limit"
                return None
            try:
                result = await load(self.vin)
            except CloudError as err:
                self.record_retry(err)
                snapshot.errors[name] = error_detail(err)
                return None
            snapshot.completed_reads += 1
            snapshot.fetched_at[name] = dt_util.utcnow().isoformat()
            snapshot.cached_sources.discard(name)
            return result

        try:
            # Refresh the GM session once. Requests below reuse the current access token.
            await self.client.auth.access_token()
            if (
                self.is_electric is not False
                and (metrics := await read("charging", self.client.metrics)) is not None
            ):
                snapshot.metrics = metrics
                snapshot.ev_times.clear()
                snapshot.ev_source = None
            if health := await read("health", self.client.health):
                snapshot.health = health
                snapshot.polled_health.clear()
            if capability := await read("controls", self.client.capabilities):
                snapshot.capability = capability
        except AuthError:
            raise ConfigEntryAuthFailed("Sign in to Chevrolet again.") from None
        except CloudError as err:
            self.record_retry(err)
            raise UpdateFailed(str(err)) from None
        except OSError:
            raise UpdateFailed("Could not save the Chevrolet session.") from None
        async with self._snapshot_lock:
            # Health and controls can finish well after a push arrived.
            if self._keep_newer_ev(snapshot.metrics):
                latest = self.data
                snapshot.metrics = latest.metrics
                snapshot.ev_times = dict(latest.ev_times)
                snapshot.ev_source = latest.ev_source
                snapshot.fetched_at["charging"] = latest.fetched_at["charging"]
                if "charging" in latest.cached_sources:
                    snapshot.cached_sources.add("charging")
                else:
                    snapshot.cached_sources.discard("charging")
            elif snapshot.metrics and "charging" not in snapshot.cached_sources and (check := self.commands.charge_check):
                check.observe(snapshot.metrics.extra)
            if self.data:
                snapshot.last_trip = self.data.last_trip
                snapshot.twin = dict(self.data.twin)
                snapshot.merge_twin({})
            if snapshot.fetched_at.keys() - snapshot.cached_sources:
                await self._snapshot_store.async_save(snapshot.as_cache())
            return snapshot

    @property
    def cooldown_remaining(self) -> float:
        return max(0.0, max(car._retry_at for car in self.garage.values()) - monotonic())

    @property
    def in_cooldown(self) -> bool:
        return self.cooldown_remaining > 0

    def record_retry(self, err: CloudError) -> None:
        delay = max(err.retry_after, 60 if err.status == 429 else 0)
        self._retry_at = max(self._retry_at, monotonic() + delay)

    def command_available(self, command: Command) -> bool:
        return (
            self.last_update_success
            and self.data is not None
            and (command not in CHARGING_CONTROLS or self.is_electric is not False)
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
        value = local_options(self.config_entry, self.vin).get(CABIN_TEMPERATURE_C)
        return value if type(value) is int and value in CABIN_TEMPERATURES_C else None

    @property
    def command_result(self) -> str | None:
        return self.commands.result

    async def async_send(self, command: Command, level: int | None = None) -> None:
        await self.commands.async_send(command, level)

    async def async_save_controls(self) -> None:
        """Keep a rejected control unavailable after a restart."""
        async with self._snapshot_lock:
            if "controls" in self.data.fetched_at:
                await self._snapshot_store.async_save(self.data.as_cache())

    async def async_apply_command_readings(self, payload: dict) -> None:
        """Keep the POST body transient, even when notification capture is enabled."""
        parts = status_sections(payload, self.vin, self.client.known_ev_id(self.vin))
        if parts:
            await self._apply_response(parts, "command_response")

    async def _apply_response(self, parts: list[dict], source: str) -> str | None:
        """Serialize measurement comparisons with push, without resetting scheduled reads."""
        try:
            async with self._snapshot_lock:
                snapshot = self.data or Snapshot()
                outcome = merge_status(
                    snapshot, parts, dt_util.utcnow(), electric=self.is_electric is not False,
                    source=source, check=self.commands.charge_check,
                )
                if outcome == "applied":
                    await self._snapshot_store.async_save(snapshot.as_cache())
                    self._publish_measurements(snapshot)
                return outcome
        except HomeAssistantError, CloudError, OSError, ValueError, TypeError, OverflowError:
            _LOGGER.warning("Could not apply vehicle readings from command response")
            return "failed"

    async def async_apply_status_poll(self, command: Command, poll: CommandPoll) -> CommandStatus:
        """Process a final reply even when no diagnostic payload will be retained."""
        if not poll.payload or poll.status == CommandStatus.SUBMITTED:
            return poll.status
        parts = status_sections(poll.payload, self.vin, self.client.known_ev_id(self.vin))
        if not parts:
            return CommandStatus.SUBMITTED
        now = dt_util.utcnow()
        outcome = None
        if poll.status in {CommandStatus.COMPLETED, CommandStatus.PARTIAL_SUCCESS}:
            outcome = await self._apply_response(parts, "status_poll")
        # Capture controls retention only. The readings above apply even if
        # the user never enables diagnostic history payloads.
        if self.push.history.save_payloads:
            item = Notification(
                now.isoformat(),
                "command_response",
                None,
                "matched",
                "not_applicable",
                source="status_poll",
                command=command.value,
                telemetry_result=outcome,
            )
            self.push.history.add(item, poll.payload)
        return poll.status

    def confirm_push(self, reply: EVResponse) -> Command | None:
        """Only an exact, live reference can resolve a request. Never infer physical state."""
        if not reply.ref:
            return
        if reply.ref == self._ev_query:
            # An acknowledgement without measurements cannot satisfy an EV read.
            if not reply.success or reply.fields is not None:
                result = self.refresh_results[EV_REFRESH_STATUS]
                result.status = "Completed" if reply.success else "Failed"
                self._ev_query = None
                self.async_update_listeners()
            return
        status = CommandStatus.COMPLETED if reply.success else CommandStatus.FAILED
        return self.commands.confirm(CommandReply(reply.ref, status, error_code=reply.error_code))
