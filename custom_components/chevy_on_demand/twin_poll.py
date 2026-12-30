"""Schedule one cached read per interval independently of full vehicle reads."""

import asyncio
from contextlib import suppress
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .digital_twin import parse_response
from .http import AuthError, CloudError

if TYPE_CHECKING:
    from .coordinator import OnDemandCoordinator

CONF_TWIN = "digital_twin_enabled"
INTERVALS = {
    "parked": ("digital_twin_parked_minutes", 15),
    "driving": ("digital_twin_driving_minutes", 2),
    "charging": ("digital_twin_charging_minutes", 5),
}


def driving_mode(snapshot) -> str:
    """Ignition is a proxy for driving. A connected plug alone does not mean charging."""
    if snapshot is None:
        return "parked"
    if snapshot.ev_sample("ignition")[0] == "on":
        return "driving"
    if snapshot.ev_sample("charge_state")[0] == "charging" and not snapshot.unplug_supersedes_charge():
        return "charging"
    return "parked"


class TwinPoll:
    def __init__(self, owner: "OnDemandCoordinator"):
        self.owner = owner
        self.intervals = {}
        self.mode = "parked"
        self.status = "disabled"
        self.success_count = self.failure_count = 0
        self.last_success = None
        self.attempt = self.next_poll = self._retry_at = None
        self._cancel = self._task = None
        self._failures = 0
        self.received = []
        self.updated = []

    def diagnostics(self):
        return {
            "digital_twin_status": self.status,
            "digital_twin_success_count": self.success_count,
            "digital_twin_failure_count": self.failure_count,
            "digital_twin_last_success": self.last_success,
            "digital_twin_mode": self.mode if self.intervals else None,
            "digital_twin_interval_minutes": self.intervals.get(self.mode),
            "digital_twin_last_attempt": self.attempt.isoformat() if self.attempt else None,
            "digital_twin_next_poll": self.next_poll.isoformat() if self.next_poll else None,
            "digital_twin_received_fields": self.received,
            "digital_twin_updated_fields": self.updated,
        }

    async def configure(self):
        options = self.owner.poll_options
        intervals = {}
        if options.get(CONF_TWIN) and self.owner.is_electric is not False:
            intervals = {mode: int(options.get(key, default)) for mode, (key, default) in INTERVALS.items()}
        if intervals == self.intervals:
            return
        was_enabled = bool(self.intervals)
        await self.stop()
        self.intervals = intervals
        if intervals:
            self.mode = driving_mode(self.owner.data)
            if not was_enabled:
                self.status = "scheduled"
                self._schedule(1)
            elif self.status != "suspended":
                self._schedule()
        else:
            self.status = "disabled"
        self.owner.async_update_listeners()

    async def stop(self):
        self.intervals = {}
        if self._cancel:
            self._cancel()
            self._cancel = None
        self.next_poll = None
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    def measurements_changed(self, *, fresh_push=False):
        """React to a mode change or comprehensive push, never unrelated HA updates."""
        if not self.intervals or self._task or self.status == "suspended":
            return
        mode = driving_mode(self.owner.data)
        if mode != self.mode or fresh_push:
            self.mode = mode
            self._schedule()

    def _schedule(self, seconds=None):
        if self._cancel:
            self._cancel()
        if seconds is None:
            seconds = self.intervals[self.mode] * 60
        now = dt_util.utcnow()
        delay = max(seconds, self.owner.cooldown_remaining)
        if self._retry_at:
            delay = max(delay, (self._retry_at - now).total_seconds())
        self.next_poll = now + timedelta(seconds=delay)
        self._cancel = async_call_later(self.owner.hass, delay, self._start)

    @callback
    def _start(self, _now):
        self._cancel = self.next_poll = None
        if self.intervals and not self.owner.hass.is_stopping:
            # Assign the handle before the coroutine can finish and clear it.
            self._task = self.owner.config_entry.async_create_background_task(
                self.owner.hass, self._run(), "Chevrolet Digital Twin read", eager_start=False,
            )

    async def _run(self):
        """Skip a busy slot. Never queue a second read behind a pending command."""
        try:
            if self.owner.in_cooldown:
                self.status = "cooldown"
            elif self.owner.request_lock.locked():
                self.status = "busy"
            else:
                async with self.owner.request_lock:
                    self.attempt = dt_util.utcnow()
                    self.received = []
                    self.updated = []
                    body = await self.owner.client.digital_twin(self.owner.vin)
                    readings, partial = parse_response(body, self.owner.vin, dt_util.utcnow().timestamp())
                    self.received = sorted(readings)
                    self.updated = await self.owner.async_apply_twin(readings)
                    self.status = "partial" if partial else "checked"
                    self.last_success = dt_util.utcnow().isoformat()
                    self.success_count += 1
                    self._failures = 0
                    self._retry_at = None
        except AuthError:
            self.failure_count += 1
            self.status = "suspended"
            self.owner.config_entry.async_start_reauth_if_available(self.owner.hass)
        except CloudError as err:
            self.failure_count += 1
            self.owner.record_retry(err)
            if err.status in (401, 403) or err.reason == "vehicle_not_authorized":
                self.status = "suspended"
            else:
                self._backoff("rate_limited" if err.status == 429 else "failed")
        except (OSError, HomeAssistantError):
            self.failure_count += 1
            self._backoff("failed")
        finally:
            self._task = None
            if self.intervals and not self.owner.hass.is_stopping:
                self.mode = driving_mode(self.owner.data)
                if self.status != "suspended":
                    self._schedule()
                self.owner.async_update_listeners()

    def _backoff(self, status):
        self.status = status
        self._failures = min(6, self._failures + 1)
        minutes = min(120, 5 * 2 ** (self._failures - 1))
        self._retry_at = dt_util.utcnow() + timedelta(minutes=minutes)
