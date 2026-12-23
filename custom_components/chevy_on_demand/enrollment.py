"""One enrollment pass per registered receiver, independent of the FCM listener."""

from contextlib import suppress

from .http import CloudError
from .notification_preferences import CATEGORIES, STATES

OUTCOMES = (
    "verified", "no_changes", "unverified", "other_contacts_changed", "interrupted",
    "unavailable", "cooldown", "not_listed",
)


class Enrollment:
    """Keep only a fixed vocabulary in HA. Never persist a GM contact or patch."""

    def __init__(self, push):
        self.push = push
        self.notify = None
        self.status = "disabled"
        self.categories = {}
        self.confirmed = []

    def set_status(self, status):
        self.status = status
        if self.notify:
            self.notify()

    def restore(self, record):
        saved = record.get("enrollment")
        if not isinstance(saved, dict):
            self.set_status("interrupted")
            return
        states = saved.get("categories")
        confirmed = saved.get("confirmed")
        self.categories = {
            code: states[code] for code in CATEGORIES
            if isinstance(states, dict) and states.get(code) in STATES
        }
        self.confirmed = [code for code in CATEGORIES if isinstance(confirmed, list) and code in confirmed]
        status = saved.get("status")
        self.set_status(status if status in OUTCOMES else "interrupted")

    def summary(self):
        return {"categories": dict(self.categories), "confirmed": list(self.confirmed)}

    async def _save(self, record, status):
        record["enrollment"] = {"status": status, **self.summary()}
        await self.push.store.async_save(record.copy())

    def _observe(self, record, prefs):
        self.categories = prefs.states
        self.push.update_preferences(prefs)
        record["preferences"] = {"gm_device_listed": prefs.present, "charging_alerts": prefs.charging}
        if self.push.notify:
            self.push.notify()

    async def _apply(self, record, api, prefs):
        if self.push.coordinator.in_cooldown:
            return "cooldown"
        # An existing installation upgrading from 0.5.19 needs a fresh GET.
        # A new registration can reuse its post-registration lookup.
        if prefs is None:
            prefs = await api.lookup()
        self._observe(record, prefs)
        if not prefs.present:
            return "not_listed"
        for code in CATEGORIES:
            if prefs.states.get(code) != "disabled":
                continue
            if self.push.coordinator.in_cooldown:
                return "cooldown"
            # Record intent *before* sending. A timeout or restart must never
            # replay an uncertain write or override a later manual opt-out.
            await self._save(record, "interrupted")
            await api.enable_contact(prefs, code)
            if self.push.coordinator.in_cooldown:
                return "unverified"
            current = await api.lookup()
            if current.identity != prefs.identity:
                return "unverified"
            self._observe(record, current)
            if current.others != prefs.others:
                return "other_contacts_changed"
            # A second change (including an unrelated manual opt-out) makes
            # the original plan stale. Never pursue a newly disabled contact.
            expected = {**prefs.states, code: "enabled"}
            if current.states != expected or current.ids != prefs.ids:
                return "unverified"
            self.confirmed.append(code)
            prefs = current
        return "verified" if self.confirmed else "no_changes"

    async def run(self, record, api, prefs):
        """Stop on the first uncertainty. Do not disable push or try to roll back phones."""
        self.confirmed = []
        self.categories = {}
        self.set_status("checking")
        try:
            outcome = await self._apply(record, api, prefs)
        except Exception as err:
            if isinstance(err, CloudError):
                self.push.coordinator.record_retry(err)
            outcome = "unverified" if "enrollment" in record else "unavailable"
        # Without a verified receiver, only a read may be retried on next start.
        if outcome not in ("unavailable", "not_listed", "cooldown") or "enrollment" in record:
            with suppress(Exception):
                await self._save(record, outcome)
        self.set_status(outcome)
