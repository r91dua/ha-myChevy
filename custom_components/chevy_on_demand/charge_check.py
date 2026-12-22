"""Compare fresh, observed charging readings with the user's last request."""

from dataclasses import dataclass, field
from time import monotonic

from homeassistant.util import dt as dt_util

from .ev_metrics import CHARGE_STATES, reported_time
from .telemetry import number


@dataclass
class ChargeCheck:
    """Observe a target or a one-time override without inferring a physical state."""

    target: int | None
    deadline: float
    started: float = field(default_factory=lambda: dt_util.utcnow().timestamp())
    observed: float | str | None = None
    matched: bool = False

    def observe(self, fields: dict) -> None:
        # Only examine this sample. A merged snapshot could inherit an old
        # target or charging state alongside an unrelated, newer reading.
        stamp = reported_time(fields)
        if self.matched or monotonic() >= self.deadline or stamp is None or stamp < self.started:
            return
        if self.target is not None:
            target = number(fields.get("tcl"))
            if target is not None and 0 < target <= 100:
                self.observed = target
                self.matched = target == self.target
        else:
            state = CHARGE_STATES.get(str(fields.get("cstate")).strip().lower())
            if state is not None:
                self.observed = state
                self.matched = state == "charging"

    def attributes(self) -> dict:
        result = {"verification": "awaiting fresh telemetry"}
        if self.target is not None:
            result["requested_target"] = self.target
        if self.observed is not None:
            result["reported_target" if self.target is not None else "reported_charging_state"] = self.observed
            result["verification"] = "different reading"
        if self.matched:
            result["verification"] = "observed"
        elif monotonic() >= self.deadline:
            result["verification"] = "unconfirmed"
        return result
