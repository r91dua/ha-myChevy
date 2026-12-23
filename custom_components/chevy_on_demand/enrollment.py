"""One enrollment pass per registered receiver, independent of the FCM listener."""

from contextlib import suppress

from .ev_contacts import safe_checks
from .ev_notifications import AUTO_ALERTS, EV_ALERTS, EV_STATES, EVNotifications
from .http import CloudError
from .notification_diagnostics import ev_failure, safe_catalog_row, safe_ev_error
from .notification_preferences import CATEGORIES, SCOPES, STATES

OUTCOMES = (
    "verified", "no_changes", "unverified", "other_contacts_changed", "interrupted",
    "unavailable", "cooldown", "not_listed",
)

READ_ONLY_UPGRADES = (2, 3, 4)  # 0.5.21 through 0.5.23
POLICY = 5
EV_OUTCOMES = ("partial", "checked", "not_checked", "unavailable", "verified", "no_changes", "unverified", "interrupted")


def needs_enrollment(record):
    """A completed prior policy gets one read-only review."""
    if "enrollment" not in record:
        return True
    old = record["enrollment"]
    return (isinstance(old, dict) and ("policy" not in old or old["policy"] in READ_ONLY_UPGRADES)
            and old.get("status") in ("verified", "no_changes")
            and isinstance(old.get("categories"), dict))


def _labels(data, keys, allowed):
    return {key: data[key] for key in keys if isinstance(data, dict) and data.get(key) in allowed}


class Enrollment:
    """Keep only a fixed vocabulary in HA. Never persist a GM contact or patch."""

    def __init__(self, push):
        self.push = push
        self.notify = None
        self.status = "disabled"
        self._reset()

    def _reset(self):
        self.categories = {}
        self.scopes = {}
        self.contact_flags = {}
        self.confirmed = []
        self.ev_alerts = {}
        self.ev_contact_checks = {}
        self.ev_status = "not_checked"
        self.ev_confirmed = []
        self.catalog = "active_only"
        self._writing = False
        self.read_only = False
        self.catalog_details = {}
        self.ev_error = {}

    def set_status(self, status):
        self.status = status
        if self.notify:
            self.notify()

    def restore(self, record):
        self._reset()
        saved = record.get("enrollment")
        if not isinstance(saved, dict):
            self.set_status("interrupted")
            return
        self.categories = _labels(saved.get("categories"), CATEGORIES, STATES)
        self.read_only = saved.get("read_only") is True
        self.ev_error = safe_ev_error(saved.get("ev_error"))
        details = saved.get("catalog_details")
        if isinstance(details, dict):
            self.catalog_details = {key: safe_catalog_row(details[key]) for key in CATEGORIES if key in details}
        flags = saved.get("ha_contact_enabled")
        self.contact_flags = {
            code: flags[code] for code in CATEGORIES
            if isinstance(flags, dict) and type(flags.get(code)) is bool
        }
        self.scopes = _labels(saved.get("scopes"), CATEGORIES, SCOPES)
        self.ev_contact_checks = safe_checks(saved.get("ev_contact_checks"), EV_ALERTS)
        self.ev_alerts = _labels(saved.get("ev_alerts"), EV_ALERTS, EV_STATES)
        if saved.get("ev_status") in EV_OUTCOMES:
            self.ev_status = saved["ev_status"]
        if saved.get("catalog") in ("all", "active_only", "unavailable"):
            self.catalog = saved["catalog"]
        confirmed = saved.get("confirmed")
        self.confirmed = [code for code in CATEGORIES if isinstance(confirmed, list) and code in confirmed]
        ev = saved.get("ev_confirmed")
        self.ev_confirmed = [code for code in AUTO_ALERTS if isinstance(ev, list) and code in ev]
        status = saved.get("status")
        self.set_status(status if status in OUTCOMES else "interrupted")

    def summary(self):
        return {
            "read_only": self.read_only, "ev_error": dict(self.ev_error),
            "catalog_details": {code: dict(row) for code, row in self.catalog_details.items()},
            "categories": dict(self.categories), "confirmed": list(self.confirmed),
            "ha_contact_enabled": dict(self.contact_flags),
            "scopes": dict(self.scopes), "catalog": self.catalog,
            "ev_contact_checks": safe_checks(self.ev_contact_checks, EV_ALERTS),
            "ev_status": self.ev_status, "ev_alerts": dict(self.ev_alerts),
            "ev_confirmed": list(self.ev_confirmed),
        }

    async def _save(self, record, status):
        if status == "interrupted":
            self._writing = True
        record["enrollment"] = {"policy": POLICY, "status": status, **self.summary()}
        await self.push.store.async_save(record.copy())

    def _observe(self, record, prefs):
        self.categories = dict(prefs.states)
        self.scopes = dict(prefs.scopes)
        self.contact_flags = dict(prefs.contact_flags)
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
        if self.read_only:
            # No registration or preference changes during a diagnostic
            # upgrade. Check the wider catalog before an EV error can trigger cooldown.
            if "not_listed" in prefs.states.values():
                await self._check_missing(api, prefs)
            if self.push.coordinator.is_electric is True:
                await self._ev_pass(record, api, charging_id=prefs.ids.get("CHARGING"))
            return "no_changes"

        # A policy upgrade can address previously skipped types only. Never
        # undo a later manual opt-out of a previously enrolled destination.
        old = record.get("enrollment", {}).get("categories")
        for code in CATEGORIES:
            if old is not None and old.get(code) not in ("scope_unverified", "not_listed", "no_ha_contact"):
                continue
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
            if (current.states != expected or current.ids != prefs.ids or current.scopes != prefs.scopes
                    or (prefs.contact_flags and current.contact_flags != {**prefs.contact_flags, code: True})):
                return "unverified"
            self.confirmed.append(code)
            prefs = current
        if (prefs.contact_flags.get("CHARGING") is True
                and prefs.states.get("CHARGING") in ("enabled", "scope_unverified", "category_unknown")
                and self.push.coordinator.is_electric is True):
            await self._ev_pass(record, api)
            if self.ev_status == "unverified":
                return "unverified"
        if "not_listed" in prefs.states.values() and not self.push.coordinator.in_cooldown:
            await self._check_missing(api, prefs)
        return "verified" if self.confirmed or self.ev_confirmed else "no_changes"

    async def _check_missing(self, api, active):
        """Use the client's ALL filter for diagnosis only. Never activate an inactive type."""
        try:
            listing = await api.lookup(include_inactive=True)
            if listing.identity != active.identity or not listing.present:
                raise CloudError(reason="unverified_catalog")
        except Exception as err:
            if isinstance(err, CloudError):
                self.push.coordinator.record_retry(err)
            self.catalog = "unavailable"
            return
        self.catalog = "all"
        for code, state in active.states.items():
            if state == "not_listed" and listing.states.get(code, "not_listed") != "not_listed":
                self.categories[code] = "inactive" if listing.states[code] == "inactive" else "outside_active_list"
                if code in listing.details:
                    self.catalog_details[code] = safe_catalog_row(listing.details[code])

    def _review_result(self, checks):
        self.ev_contact_checks = safe_checks(checks, EV_ALERTS)
        issue = next((row["issue"] for row in self.ev_contact_checks.values() if "issue" in row), None)
        if not issue:
            self.ev_status = "checked"
            return
        self.ev_error = {"stage": "contacts", "reason": issue}
        if any(state in ("enabled", "disabled") for state in self.ev_alerts.values()):
            self.ev_status = "partial"
        else:
            self.ev_alerts = {}
            self.ev_status = "unavailable"

    async def _ev_pass(self, record, api, *, charging_id=None):
        coordinator = self.push.coordinator
        alerts = EVNotifications(api, read_only=self.read_only, charging_id=charging_id)
        self.ev_status = "unavailable"
        try:
            # Serialize each read or write/readback pair with vehicle commands.
            # Release the lock between alerts so other HA requests can proceed.
            async with coordinator.request_lock:
                if coordinator.in_cooldown:
                    self.ev_error = {"stage": "cooldown", "reason": "cooldown"}
                    return
                self.ev_alerts = await alerts.lookup()
            if self.read_only:
                self._review_result(alerts.checks)
                return
            for code in AUTO_ALERTS:
                if self.ev_alerts.get(code) != "disabled":
                    continue
                async with coordinator.request_lock:
                    if coordinator.in_cooldown:
                        self.ev_error = {"stage": "cooldown", "reason": "cooldown"}
                        self.ev_status = "unavailable"
                        return
                    self.ev_status = "interrupted"
                    await self._save(record, "interrupted")
                    await alerts.enable(code)
                    self.ev_status = "unverified"
                    if coordinator.in_cooldown:
                        self.ev_error = {"stage": "readback", "reason": "cooldown"}
                        return
                    expected = {**self.ev_alerts, code: "enabled"}
                    self.ev_alerts = await alerts.lookup()
                    if self.ev_alerts != expected:
                        self.ev_error = {"stage": "readback", "reason": "readback_mismatch"}
                        return
                    self.ev_confirmed.append(code)
            self.ev_status = "verified" if self.ev_confirmed else "no_changes"
        except Exception as err:
            self.ev_error = ev_failure(alerts.stage, err)
            if isinstance(err, CloudError):
                coordinator.record_retry(err)
            if self.ev_status == "interrupted":
                self.ev_status = "unverified"

    async def run(self, record, api, prefs):
        """Stop on the first uncertainty. Do not disable push or try to roll back phones."""
        self._reset()
        self.read_only = record.get("enrollment", {}).get("policy") in READ_ONLY_UPGRADES
        self.set_status("checking")
        try:
            outcome = await self._apply(record, api, prefs)
        except Exception as err:
            if isinstance(err, CloudError):
                self.push.coordinator.record_retry(err)
            outcome = "unverified" if self._writing else "unavailable"
        # Without a verified receiver, only a read may be retried on next start.
        if outcome not in ("unavailable", "not_listed", "cooldown") or self._writing:
            with suppress(Exception):
                await self._save(record, outcome)
        self.set_status(outcome)
