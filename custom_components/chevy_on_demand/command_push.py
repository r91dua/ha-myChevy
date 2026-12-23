"""Validate silent command notifications independently of history capture."""

import re
from dataclasses import dataclass

from .http import GM_HOST
from .vehicle import CABIN_START_COMMAND, CHARGING_CONTROLS, COMMAND_NAMES, Command, CommandStatus

# The same GM action can serve multiple HA controls, notably horn and lights.
# An exact request ID is still required even when the action is unique.
_ACTIONS = {
    action: frozenset(command for command, names in COMMAND_NAMES.items() if action in names)
    for names in COMMAND_NAMES.values()
    for action in names
}
_ACTIONS[CABIN_START_COMMAND] = frozenset({Command.START})

_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_HISTORY_URL = re.compile(
    rf"https://{re.escape(GM_HOST)}(?::443)?/veh/(?P<service>cmd|ev)/v3/history/"
    rf"(?P<action>[A-Za-z0-9_-]+)/requests/(?P<request_id>{_REQUEST_ID.pattern})"
)
_FINAL_STATUS = {
    "SUCCESS": CommandStatus.COMPLETED,
    "COMPLETE": CommandStatus.COMPLETED,
    "COMPLETED": CommandStatus.COMPLETED,
    "PARTIAL_SUCCESS": CommandStatus.PARTIAL_SUCCESS,
    "PARTIALSUCCESS": CommandStatus.PARTIAL_SUCCESS,
    "FAILED": CommandStatus.FAILED,
    "FAILURE": CommandStatus.FAILED,
    "ERROR": CommandStatus.FAILED,
    "DENIED": CommandStatus.FAILED,
    "REJECTED": CommandStatus.FAILED,
    "CANCELED": CommandStatus.CANCELED,
    "CANCELLED": CommandStatus.CANCELED,
}


@dataclass(frozen=True, repr=False)
class CommandReply:
    """Transient correlation data. EV replies carry a reference but no action."""

    request_id: str
    status: CommandStatus
    actions: frozenset[Command] | None = None
    error_code: int | None = None

    @property
    def description(self) -> str:
        """Use fixed labels, never GM's free-form message or the request reference."""
        if self.status == CommandStatus.FAILED:
            if self.error_code == 403:
                return "failed (GM 403 Forbidden)"
            if self.error_code == 401:
                return "failed (GM 401 Unauthorized)"
        return self.status.value

    def matches(self, command: Command, request_id: str) -> bool:
        return self.request_id == request_id and (self.actions is None or command in self.actions)


def subscription_reply(payload: dict, vin: str) -> CommandReply | None:
    """Read a final SUBS_NOTFN outcome. Never request a URL supplied by push."""
    data = payload.get("data")
    if (
        not isinstance(data, dict)
        or data.get("eventCode") != "SUBS_NOTFN"
        or data.get("serviceCode") != "SILENT_PUSH"
        or data.get("vin") != vin
    ):
        return None

    action, status = data.get("type"), data.get("status")
    if not isinstance(action, str) or not isinstance(status, str):
        return None
    actions = _ACTIONS.get(action)
    outcome = _FINAL_STATUS.get(status.strip().upper())
    if not actions or outcome is None:
        return None
    if outcome == CommandStatus.COMPLETED and (data.get("error") or data.get("errors")):
        return None

    # The observed lock reply embeds the request ID as the last path segment.
    # Never match a substring, a transport message ID or an unrelated host.
    request_id = data.get("requestId")
    if "url" in data:
        url = data["url"]
        match = _HISTORY_URL.fullmatch(url) if isinstance(url, str) else None
        if not match or _ACTIONS.get(match["action"]) != actions:
            return None
        if match["service"] == "ev" and not actions.issubset(CHARGING_CONTROLS):
            return None
        if "requestId" in data and request_id != match["request_id"]:
            return None
        request_id = match["request_id"]
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        return None
    return CommandReply(request_id, outcome, actions)
