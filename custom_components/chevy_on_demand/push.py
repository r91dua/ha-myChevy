"""One independent, persistent push receiver per Chevrolet config entry."""

import asyncio
import json
import logging
import re
from collections import deque
from contextlib import suppress
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .command_push import CommandReply, subscription_reply
from .enrollment import Enrollment, needs_enrollment
from .ev_push import EVResponse, ev_response
from .google_receiver import firebase_settings, google_receiver
from .http import CloudError
from .notification_history import Notification, NotificationHistory
from .notifications import classify, delivery_vin, digest, notification_type
from .payload import CONF_SAVE_PAYLOADS
from .push_api import Notifications
from .push_client import ChevroletPushClient
from .storage import enrollment_store, push_store
from .vehicle import CommandStatus

_LOGGER = logging.getLogger(__name__)
CONF_PUSH = "push_enabled"
CONF_READ = "read_on_charge"
VERIFY_PUSH = "verify_push"
EVENT = "chevy_push_received"


def load_receiver(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    vehicle = data["vehicle"]
    if not isinstance(vehicle, str) or not re.fullmatch("[a-f0-9]{64}", vehicle):
        raise ValueError
    credentials = {}
    for section, fields in (("gcm", ("android_id", "security_token", "app_id")),
                            ("keys", ("private", "secret"))):
        credentials[section] = {key: data[section][key] for key in fields}
        if not all(isinstance(v, str) and v for v in credentials[section].values()):
            raise ValueError
    return vehicle, credentials


def belongs_to(record, entry, vin=None):
    return (isinstance(record, dict) and record.get("device") == entry.data["device_id"]
            and record.get("account") == entry.unique_id and record.get("vehicle") == digest(vin or entry.data["vin"]))


class PushManager:
    """Own one listener and serialize enable, reload and shutdown for this entry."""

    def __init__(self, hass, entry, coordinator):
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.primary = coordinator.vin == entry.data["vin"]
        self.store = (push_store(hass, entry) if self.primary
                      else enrollment_store(hass, entry, coordinator.vin))
        self.enrollment = Enrollment(self)
        self.vehicle = digest(coordinator.vin)
        self.history = NotificationHistory(
            hass, entry, self.vehicle, vin=coordinator.vin, save_payloads=entry.options.get(CONF_SAVE_PAYLOADS) is True
        )
        self.attributes = {
            "registration": "disabled", "messages": 0, "discarded_messages": 0, "reconnect_count": 0,
        }
        self._was_connected = False
        self.connected = False
        self.disconnected = asyncio.Event()
        self.disconnected.set()
        self.entity_id = None
        self.notify = None
        self.task = None
        self._seen = deque(maxlen=256)
        self._next_read = 0.0
        self._lock = asyncio.Lock()
        self._enabled = False
        self._updates: set[asyncio.Task] = set()

    def _others(self):
        return [car.push for car in self.coordinator.garage.values() if car.push is not self]

    def _state(self, status, connected=False):
        if self.primary:
            for other in self._others():
                other._state(status, connected)
        self.attributes["registration"] = status
        if connected and not self.connected:
            if self._was_connected:
                self.attributes["reconnect_count"] += 1
            self._was_connected = True
        elif status == "disabled":
            self._was_connected = False
        self.connected = connected
        if connected:
            self.disconnected.clear()
        else:
            self.disconnected.set()
        if self.notify:
            self.notify()

    async def configure(self, *, verify=False, stop=False):
        async with self._lock:
            if not stop:
                await self.history.async_set_capture(self.entry.options.get(CONF_SAVE_PAYLOADS) is True)
            enabled = not stop and self.entry.options.get(CONF_PUSH, False)
            if self._enabled == enabled and not verify:
                return
            self._enabled = enabled
            if self.task and not self.task.done():
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task
            self.task = None
            if not enabled:
                if self._updates:
                    await asyncio.gather(*self._updates, return_exceptions=True)
                self._state("disabled")
                return
            if not self.primary:
                return  # Connection state comes from the account listener.
            self.task = self.entry.async_create_background_task(
                self.hass, self._run(verify), "Chevrolet push receiver"
            )

    def update_preferences(self, prefs):
        self.attributes.update(gm_device_listed=prefs.present, charging_alerts=prefs.charging)

    def _restore_preferences(self, record):
        saved = record.get("preferences", {})
        for key in ("gm_device_listed", "charging_alerts"):
            value = saved.get(key)
            self.attributes[key] = value if isinstance(value, bool) else None

    async def _prepare(self, verify):
        record = await self.store.async_load()
        if record is not None and not belongs_to(record, self.entry):
            raise CloudError(reason="receiver_identity")
        api = Notifications(self.coordinator.client, self.coordinator.vin)
        if record and record.get("registered") and not verify:
            self._restore_preferences(record)
            return record, api, None

        self._state("checking_gm")
        try:
            prefs = await api.lookup()
        except CloudError as error:
            # A temporary preference outage must not strand an existing listener.
            if (record and record.get("registered")
                    and (error.status == 429 or error.status >= 500 or error.reason == "transport")):
                self.attributes.update(gm_device_listed=None, charging_alerts=None)
                self.coordinator.record_retry(error)
                return record, None, None
            raise
        self.update_preferences(prefs)
        if not record:
            record = {"device": api.device, "account": self.entry.unique_id, "vehicle": self.vehicle}
            if prefs.present:
                # The standalone receiver was exported without an FCM token.
                try:
                    vehicle, creds = await self.hass.async_add_executor_job(
                        load_receiver, self.hass.config.path("chevy_push.local.json")
                    )
                except FileNotFoundError:
                    pass
                else:
                    if vehicle == self.vehicle:
                        record.update(credentials=creds, registered=True)
        if "credentials" not in record or (not prefs.present and not record["credentials"].get("token")):
            self._state("registering_google")
            record.update(credentials=await google_receiver(), registered=False)
            # Persist before POST. An interrupted enrollment must retry the same destination.
            await self.store.async_save(record.copy())
        if not record.get("registered") or not prefs.present:
            self._state("registering_gm")
            await api.register(record["credentials"]["token"])
            record["registered"] = True
            await self.store.async_save(record.copy())
            self._state("verifying_gm")
            try:
                prefs = await api.lookup()
                self.update_preferences(prefs)
            except Exception as err:
                if isinstance(err, CloudError):
                    self.coordinator.record_retry(err)
                api = prefs = None
                self.attributes.update(gm_device_listed=None, charging_alerts=None)
                _LOGGER.warning("GM accepted the Chevrolet receiver but preference verification failed")
        record["preferences"] = {key: self.attributes[key] for key in ("gm_device_listed", "charging_alerts")}
        await self.store.async_save(record)
        return record, api, prefs

    async def _enroll_garage(self, record, api, prefs):
        """Serialize preference checks. Secondary stores never hold FCM keys."""
        if needs_enrollment(record):
            await self.enrollment.run(record, api, prefs)
        for other in self._others():
            try:
                saved = await other.store.async_load() or {}
                if not needs_enrollment(saved):
                    other._restore_preferences(saved)
                    other.enrollment.restore(saved)
                    if other.notify:
                        other.notify()
                    continue
                client = other.coordinator.client
                await other.enrollment.run(saved, Notifications(client, other.coordinator.vin), None)
            except Exception:
                other.enrollment.set_status("unavailable")

    async def _run(self, verify):
        if {"chevy_push.binary_sensor", "binary_sensor.chevy_push"} & self.hass.config.components:
            self._state("standalone_listener_active")
            return
        self._state("loading")
        try:
            record, api, prefs = await self._prepare(verify)
        except Exception as err:
            # Never expose response bodies, notification contents or credentials in HA.
            step = self.attributes["registration"]
            self._state(f"{step}_failed")
            _LOGGER.warning("Chevrolet push failed at %s (%s). Vehicle reads remain available",
                            step, type(err).__name__)
            return
        # Enrollment must neither delay FCM startup nor survive an unload.
        enrollment = None
        if not needs_enrollment(record):
            self.enrollment.restore(record)
        if api is not None and (needs_enrollment(record) or self._others()):
            enrollment = self.entry.async_create_background_task(
                self.hass, self._enroll_garage(record, api, prefs), "Chevrolet notification enrollment"
            )
        elif api is None:
            if needs_enrollment(record):
                self.enrollment.set_status("unavailable")
            for other in self._others():
                other.enrollment.set_status("unavailable")
        del api, prefs
        try:
            await self._listen(record["credentials"])
        finally:
            if enrollment:
                enrollment.cancel()
                await asyncio.gather(enrollment, return_exceptions=True)

    async def _listen(self, credentials):
        while True:
            self._state("registered")
            client = ChevroletPushClient(
                self._receive, firebase_settings(), credentials, on_discard=self._discard
            )
            try:
                await client.start()
                while client.do_listen and client.tasks and not any(t.done() for t in client.tasks):
                    if self.connected != client.is_started():
                        self._state("registered", client.is_started())
                    await asyncio.sleep(2)
            except Exception:
                _LOGGER.warning("Chevrolet push listener disconnected")
            finally:
                # A remote TLS close may take 30 seconds. Bound shutdown on HA reload.
                writer = client.writer
                await client.stop()
                if client.tasks:
                    _, pending = await asyncio.wait(client.tasks, timeout=2)
                    if pending and writer:
                        writer.transport.abort()
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*client.tasks, return_exceptions=True)
            self._state("reconnecting")
            await asyncio.sleep(300)

    async def async_restore_history(self):
        await self.history.async_load()
        self._seen.extend(row.fingerprint for row in reversed(self.history.records) if row.fingerprint)

    def _refresh_plan(self, kind, match):
        if kind != "charging_hint" or self.coordinator.is_electric is False:
            return "not_applicable"
        if match != "matched":
            return "different_vehicle" if match == "other" else "unidentified_vehicle"
        if not self.entry.options.get(CONF_READ, True):
            return "disabled"
        if self.hass.is_stopping:
            return "stopping"
        if monotonic() < self._next_read:
            return "cooldown"
        return "pending"

    @callback
    def _discard(self, stage: str) -> None:
        """Expose skipped deliveries separately from successfully received alerts."""
        self.attributes["discarded_messages"] += 1
        self.attributes["last_discard_stage"] = stage
        self.attributes["last_discarded_at"] = dt_util.utcnow().isoformat()
        if self.attributes["discarded_messages"] == 1:
            _LOGGER.warning("Skipped an unreadable Chevrolet push message at %s", stage)
        if self.notify:
            self.notify()

    @callback
    def _receive(self, payload, persistent_id, context):
        """Process the original delivery and expose only metadata on the event bus."""
        garage = self.coordinator.garage
        if len(garage) > 1 or "storage_anchor" in self.entry.data:
            # Choose exactly one destination before capture, events, command
            # correlation or refresh. Never broadcast an ambiguous payload.
            if car := garage.get(delivery_vin(payload)):
                car.push._deliver(payload, persistent_id)
            return
        self._deliver(payload, persistent_id)

    def _deliver(self, payload, persistent_id):
        fingerprint = sha256(persistent_id.encode()).hexdigest() if persistent_id else None
        if fingerprint:
            if fingerprint in self._seen:
                return
            self._seen.append(fingerprint)
        kind, match = classify(payload, self.vehicle)
        # Subscription replies also cover non-EVs. Verify the original
        # message before any history filtering, even when capture is off.
        subscription = subscription_reply(payload, self.coordinator.vin) if match == "matched" else None
        if subscription:
            kind = "command_response"
        alert = notification_type(payload)
        now = dt_util.utcnow()
        stamp = now.isoformat()
        item = Notification(stamp, kind, alert, match, self._refresh_plan(kind, match), fingerprint)
        reply = None
        if subscription:
            self._handle_subscription(item, subscription)
        elif (self._enabled and not self.hass.is_stopping and self.coordinator.is_electric is not False
              and kind == "command_response" and match == "matched"):
            reply = self._handle_ev_reply(item, payload, now)
        self.history.add(item, payload)
        self.attributes.update(messages=self.attributes["messages"] + 1, last_kind=kind, vehicle_match=match,
                               last_alert_type=alert, last_received=stamp)
        if self.notify:
            self.notify()
        self.hass.bus.async_fire(EVENT, {"kind": kind, "vehicle_match": match, "alert_type": alert,
                                         "entity_id": self.entity_id, "config_entry_id": self.entry.entry_id})
        if reply and reply.fields is not None:
            task = self.entry.async_create_task(
                self.hass, self._apply_telemetry(item, reply.fields), "Chevrolet EV push update"
            )
            self._updates.add(task)
            task.add_done_callback(self._updates.discard)
        if item.refresh_result == "pending":
            self._next_read = monotonic() + 60
            self.entry.async_create_task(self.hass, self._read_stored(item), "Chevrolet alert data read")

    def _handle_ev_reply(self, item: Notification, payload: dict, now: datetime) -> EVResponse | None:
        """Read the original delivery before applying the optional capture policy."""
        vin = self.coordinator.vin
        reply = ev_response(payload, vin, self.coordinator.client.known_ev_id(vin), now)
        if not reply or not reply.ref:
            return reply

        # A rejection may arrive after an HTTP error ended tracking. Keep
        # its code, but only attach a command name on an exact live match.
        command = self.coordinator.confirm_push(reply)
        if command:
            item.command = command.value
        if command or reply.error_code:
            item.command_status = (CommandStatus.COMPLETED if reply.success else CommandStatus.FAILED).value
            item.gm_error_code = reply.error_code
        return reply

    def _handle_subscription(self, item: Notification, subscription: CommandReply) -> None:
        """Keep the reported outcome in history even if another client sent the command."""
        item.command_status = subscription.status.value
        command = None
        if self._enabled and not self.hass.is_stopping:
            command = self.coordinator.commands.confirm(subscription)
        # The exact pending request disambiguates a shared action. Without
        # it, label only actions with a unique name in our command catalog.
        if command is None and subscription.actions and len(subscription.actions) == 1:
            command = next(iter(subscription.actions))
        if command is not None:
            item.command = command.value

    async def _apply_telemetry(self, item, fields):
        try:
            result = await self.coordinator.async_apply_ev_push(fields, item.received_at)
        except (HomeAssistantError, OSError, ValueError, CloudError):
            _LOGGER.warning("Unable to apply Chevrolet EV telemetry")
            result = "failed"
        self.history.finish_telemetry(item, result)

    async def _read_stored(self, item):
        outcome = "failed"
        try:
            status = await self.coordinator.async_read_now()
            outcome = "partial" if status == "Partial" else "completed"
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        except HomeAssistantError:
            _LOGGER.warning("Chevrolet alert read unavailable, busy or rate limited")
        finally:
            self.history.finish(item, outcome)
