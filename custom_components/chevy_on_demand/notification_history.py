"""Small, private alert journal independent of HA Recorder and vehicle telemetry."""

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
import logging
import re

from homeassistant.exceptions import HomeAssistantError

from .ev_push import authorization_code
from .firebase_details import firebase_details, restore_details
from .notifications import EV_TYPES
from .payload import captured_payload, firebase_payload
from .storage import history_store
from .vehicle import Command, CommandStatus

_LOGGER = logging.getLogger(__name__)
LIMIT = 50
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
    payload: dict | None = field(default=None, repr=False)
    telemetry_result: str | None = None
    source: str = "firebase"
    command: str | None = None
    command_status: str | None = None
    gm_error_code: int | None = None
    details: dict[str, str] = field(default_factory=dict)

    def stored(self):
        """Exclude the optional field entirely when capture is disabled."""
        row = asdict(self)
        if not self.details:
            del row["details"]
        if self.payload is None:
            del row["payload"]
        elif self.source == "firebase":
            # Only private storage uses this marker. Legacy entries have no
            # marker and must still go through the older privacy filter.
            row["full_firebase"] = True
        if self.telemetry_result is None:
            del row["telemetry_result"]
        if self.command is None:
            del row["command"]
        if self.command_status is None:
            del row["command_status"]
        if self.gm_error_code is None:
            del row["gm_error_code"]
        return row

    def public(self):
        """Opt in to each public attribute so future private fields stay private."""
        row = {
            "received_at": self.received_at,
            "source": self.source,
            "kind": self.kind,
            "alert_type": self.alert_type,
            "vehicle_match": self.vehicle_match,
            "refresh_result": self.refresh_result,
            "refresh_triggered": self.refresh_result in ATTEMPTED,
        }
        row.update(self.details)
        if self.payload is not None:
            row["payload"] = self.payload
        if self.telemetry_result is not None:
            row["telemetry_result"] = self.telemetry_result
        if self.command is not None:
            row["command"] = self.command
        if self.command_status is not None:
            row["command_status"] = self.command_status
        if self.gm_error_code is not None:
            row["gm_error_code"] = self.gm_error_code
        return row

    @classmethod
    def restore(cls, data, *, save_payloads=False):
        """Validate the summary and reapply capture rules to the stored payload."""
        if not isinstance(data, dict):
            return None
        try:
            fields = dict(data)
            saved = fields.pop("payload", None)
            full_firebase = fields.pop("full_firebase", False) is True
            details = fields.pop("details", None)
            item = cls(**fields)
            if item.source == "firebase":
                item.details = restore_details(details)
            item.gm_error_code = authorization_code(item.gm_error_code) if item.command_status == CommandStatus.FAILED else None
            if save_payloads:
                if item.source == "firebase" and full_firebase:
                    item.payload = firebase_payload(saved, restore=True)
                else:
                    item.payload = captured_payload(saved)
            stamp = datetime.fromisoformat(item.received_at)
            if (stamp.tzinfo is None or stamp.isoformat() != item.received_at
                    or item.source not in {"firebase", "status_poll"}
                    or (item.command is not None and item.command not in Command)
                    or (item.command_status is not None and item.command_status not in CommandStatus)
                    or item.kind not in {"charging_hint", "command_response", "other"}
                    or (item.alert_type is not None and item.alert_type not in EV_TYPES)
                    or item.vehicle_match not in {"matched", "unidentified", "other"}
                    or item.refresh_result not in ATTEMPTED | SKIPPED
                    or item.telemetry_result not in {None, "applied", "duplicate", "stale", "failed"}
                    or (item.fingerprint is not None and not re.fullmatch("[0-9a-f]{64}", item.fingerprint))):
                return None
        except (TypeError, ValueError):
            return None
        if item.refresh_result == "pending":
            item.refresh_result = "interrupted"
        return item


class NotificationHistory:
    def __init__(self, hass, entry, vehicle, *, vin=None, save_payloads=False):
        self.save_payloads = save_payloads
        self.store = history_store(hass, entry, vin)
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
            rewrite = len(rows) > LIMIT
            for row in rows[:LIMIT]:
                item = Notification.restore(row, save_payloads=self.save_payloads)
                if item is not None:
                    self.records.append(item)
                if isinstance(row, dict) and "details" in row:
                    rewrite |= item is None or row["details"] != item.details
                if isinstance(row, dict) and "payload" in row:
                    # Reapply current privacy rules after a restore or interrupted opt-out.
                    rewrite |= item is None or item.payload is None or row["payload"] != item.payload
            if rewrite:
                await self._rewrite_history()

    async def async_set_capture(self, enabled: bool) -> None:
        """Apply the setting without restarting the listener or erasing summaries."""
        if enabled == self.save_payloads:
            return
        self.save_payloads = enabled
        if not enabled:
            for row in self.records:
                row.payload = None
        if self.notify:
            self.notify()
        if not enabled:
            await self._rewrite_history()

    async def _rewrite_history(self):
        # Replace any queued write immediately, including one created just before opt-out.
        self._changed = True
        try:
            await self.store.async_save(self._snapshot())
        except (HomeAssistantError, OSError, ValueError):
            _LOGGER.warning("Unable to rewrite Chevrolet history after a capture change")
            self._publish()

    def _snapshot(self):
        return {"vehicle": self.vehicle, "records": [item.stored() for item in self.records]}

    def _publish(self):
        self._changed = True
        # Capture immutable data on the event loop. HA flushes delayed writes on stop.
        snapshot = self._snapshot()
        self.store.async_delay_save(lambda: snapshot, 0.25)
        if self.notify:
            self.notify()

    def add(self, item, payload=None):
        if not self._closed:
            if item.source == "firebase":
                item.details = firebase_details(payload)
                capture = firebase_payload
            else:
                capture = captured_payload
            item.payload = capture(payload) if self.save_payloads else None
            self.records.appendleft(item)
            self._publish()

    def finish(self, item, result):
        if not self._closed and any(row is item for row in self.records):
            item.refresh_result = result
            self._publish()

    def finish_telemetry(self, item, result):
        """Applying pushed data is independent of triggering an API read."""
        if not self._closed and any(row is item for row in self.records):
            item.telemetry_result = result
            self._publish()

    async def async_close(self):
        self._closed = True
        if self._changed:
            for item in self.records:
                if item.refresh_result == "pending":
                    item.refresh_result = "interrupted"
            await self.store.async_save(self._snapshot())
