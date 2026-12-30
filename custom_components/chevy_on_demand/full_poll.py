"""Per-vehicle full read deadlines, independent of pushes and cached queries."""

from datetime import timedelta
import logging

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)


class FullPoll:
    def __init__(self, store):
        self.store = store
        self.due = None
        self._pending = None
        self.success_count = self.partial_count = self.failure_count = 0
        self.last_success = None

    def diagnostics(self):
        return {
            "next_full_read": self.due.isoformat() if self.due else None,
            "full_read_last_success": self.last_success,
            "full_read_success_count": self.success_count,
            "full_read_partial_count": self.partial_count,
            "full_read_failure_count": self.failure_count,
        }

    async def configure(self, interval: timedelta | None):
        self.due = self._pending = None
        try:
            saved = await self.store.async_load()
            if not interval:
                if saved is not None:
                    await self.store.async_remove()
                return
            if isinstance(saved, dict) and saved.get("seconds") == interval.total_seconds():
                raw = saved.get("due")
                due = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
                if due and due.tzinfo and due <= dt_util.utcnow() + interval:
                    self.due = due
                    return
        except (HomeAssistantError, OSError, ValueError, OverflowError):
            _LOGGER.warning("Could not restore the Chevrolet full read schedule")
        if interval:
            self.advance(interval)
            await self.flush()

    def advance(self, interval: timedelta):
        """Skip missed slots. Never replay a backlog after downtime."""
        now = dt_util.utcnow()
        # Keep the original phase for normal timer jitter. After a long outage
        # allow a full interval before the next request, even near a slot boundary.
        if self.due is not None and abs(now - self.due) < timedelta(seconds=2):
            self.due += interval
        else:
            self.due = now + interval
        self._pending = {"due": self.due.isoformat(), "seconds": interval.total_seconds()}

    async def flush(self):
        if self._pending is None:
            return
        record, self._pending = self._pending, None
        try:
            await self.store.async_save(record)
        except (HomeAssistantError, OSError):
            _LOGGER.warning("Could not save the Chevrolet full read schedule")

    def observe(self, snapshot):
        if not snapshot.completed_reads:
            self.failure_count += 1
        elif snapshot.errors:
            self.partial_count += 1
        else:
            self.success_count += 1
            self.last_success = dt_util.utcnow().isoformat()
