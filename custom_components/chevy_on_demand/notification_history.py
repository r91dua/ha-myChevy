"""Small, private alert journal independent of HA Recorder and vehicle telemetry."""

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
import logging
import re

from homeassistant.exceptions import HomeAssistantError

from .storage import history_store

_LOGGER = logging.getLogger(__name__)
LIMIT = 50
EV_TYPES = {
    "charging.started", "completed", "aborted", "plugin", "discharging", "pnc.failure",
    "public.session", "general.alert", "general.info", "general.news",
}
SKIPPED = {"not_applicable", "unidentified_vehicle", "different_vehicle", "disabled", "cooldown", "stopping"}
ATTEMPTED = {"pending", "completed", "partial", "failed", "interrupted"}


@dataclass(slots=True)
class Notification:
    received_at: str
    kind: str
    alert_type: str | None
    vehicle_match: str
    refresh_result: str
    fingerprint: str | None = field(default=None, repr=False)

    def public(self):
        """Opt in to each public attribute so future private fields stay private."""
        return {
            "received_at": self.received_at,
            "kind": self.kind,
            "alert_type": self.alert_type,
            "vehicle_match": self.vehicle_match,
            "refresh_result": self.refresh_result,
            "refresh_triggered": self.refresh_result in ATTEMPTED,
        }

    @classmethod
    def restore(cls, data):
        """Never expose arbitrary fields or free text from a malformed store."""
        if not isinstance(data, dict):
            return None
        try:
            item = cls(**data)
            stamp = datetime.fromisoformat(item.received_at)
            if (stamp.tzinfo is None or stamp.isoformat() != item.received_at
                    or item.kind not in {"charging_hint", "command_response", "other"}
                    or (item.alert_type is not None and item.alert_type not in EV_TYPES)
                    or item.vehicle_match not in {"matched", "unidentified", "other"}
                    or item.refresh_result not in ATTEMPTED | SKIPPED
                    or (item.fingerprint is not None and not re.fullmatch("[0-9a-f]{64}", item.fingerprint))):
                return None
        except (TypeError, ValueError):
            return None
        if item.refresh_result == "pending":
            item.refresh_result = "interrupted"
        return item


class NotificationHistory:
    def __init__(self, hass, entry, vehicle):
        self.store = history_store(hass, entry)
        self.vehicle = vehicle
        self.records = deque(maxlen=LIMIT)
        self.notify = None
        self._changed = False
        self._closed = False

    async def async_load(self):
        try:
            data = await self.store.async_load()
        except (HomeAssistantError, OSError, ValueError):
            _LOGGER.warning("Could not restore Chevrolet notification history")
            return
        if not isinstance(data, dict) or data.get("vehicle") != self.vehicle:
            return
        if isinstance(rows := data.get("records"), list):
            for row in rows[:LIMIT]:
                if item := Notification.restore(row):
                    self.records.append(item)

    def _snapshot(self):
        return {"vehicle": self.vehicle, "records": [asdict(item) for item in self.records]}

    def _publish(self):
        self._changed = True
        # Capture immutable data on the event loop. HA flushes delayed writes on stop.
        snapshot = self._snapshot()
        self.store.async_delay_save(lambda: snapshot, 0.25)
        if self.notify:
            self.notify()

    def add(self, item):
        if not self._closed:
            self.records.appendleft(item)
            self._publish()

    def finish(self, item, result):
        if not self._closed and any(row is item for row in self.records):
            item.refresh_result = result
            self._publish()

    async def async_close(self):
        self._closed = True
        if self._changed:
            for item in self.records:
                if item.refresh_result == "pending":
                    item.refresh_result = "interrupted"
            await self.store.async_save(self._snapshot())
