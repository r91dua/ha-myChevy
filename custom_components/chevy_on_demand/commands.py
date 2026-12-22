"""Submit a single vehicle command and track GM's response across push outages."""

import asyncio
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError

from .command_push import CommandReply
from .http import AuthError, CloudError
from .storage import DOMAIN
from .vehicle import (
    CABIN_START_COMMAND,
    ROUTE_NOT_IMPLEMENTED,
    Command,
    CommandPoll,
    CommandReceipt,
    CommandStatus,
)

if TYPE_CHECKING:
    from .coordinator import OnDemandCoordinator

COMMAND_STATUS_INTERVAL = 6
COMMAND_STATUS_TIMEOUT = 90
_MAX_EARLY_REPLIES = 8

_STAGE_LABELS = {
    "command_eligibility": "Checking eligibility",
    "ev_session": "Opening the EV session",
    "ev_command": "Submitting the EV command",
    "vehicle_command": "Submitting the command",
    "gm_token_exchange": "Opening the GM vehicle session",
    "microsoft_token": "Refreshing the GM account session",
}


@dataclass(frozen=True, repr=False)
class PendingCommand:
    """Correlation lives only in memory, for the lifetime of the original request."""

    command: Command
    request_id: str
    deadline: float


class CommandManager:
    """Share a single pending command and result across all controls for this vehicle."""

    def __init__(self, coordinator: "OnDemandCoordinator") -> None:
        self.coordinator = coordinator
        self.result: str | None = None
        self.pending: PendingCommand | None = None
        self.monitor: asyncio.Task[None] | None = None
        self._early_replies: list[CommandReply] | None = None

    def _publish(self, command: Command, status: str) -> None:
        self.result = f"{command}: {status}"
        self.coordinator.async_update_listeners()

    def cancel(self) -> None:
        """Stop local tracking on unload, confirmation or replacement by a new command."""
        self.pending = None
        if self.monitor is not None:
            self.monitor.cancel()
            self.monitor = None

    async def async_send(self, command: Command, level: int | None = None) -> None:
        owner = self.coordinator
        if not owner.command_available(command):
            raise HomeAssistantError(
                "GM has not reported that this control is eligible. Read vehicle data first."
            )
        if owner.request_lock.locked():
            raise HomeAssistantError("A Chevrolet request is already in progress.")
        async with owner.request_lock:
            if owner.in_cooldown:
                raise HomeAssistantError("GM asked us to wait before sending a request.")
            self.cancel()
            # Submission and every disconnect share one budget, even if push flaps.
            deadline = monotonic() + COMMAND_STATUS_TIMEOUT
            early: list[CommandReply] = []
            self._early_replies = early
            try:
                receipt = await self._submit(command, level)
            finally:
                self._early_replies = None
            self._accept_receipt(command, receipt, early, deadline)

    async def _submit(self, command: Command, level: int | None) -> CommandReceipt:
        owner = self.coordinator
        try:
            if command == Command.START and owner.cabin_temperature_available:
                temperature = owner.cabin_temperature_c
                if temperature is not None:
                    return await owner.client.send(
                        owner.vin, command, level, cabin_temperature_c=temperature
                    )
            return await owner.client.send(owner.vin, command, level)
        except AuthError:
            owner.config_entry.async_start_reauth_if_available(owner.hass)
            self._publish(command, "sign in to Chevrolet again")
            raise HomeAssistantError("Sign in to Chevrolet again.") from None
        except CloudError as err:
            owner.record_retry(err)
            status = await self._submission_error(command, err)
        except OSError:
            status = "GM session unavailable"
        self._publish(command, status)
        raise HomeAssistantError(f"{status}. Vehicle execution was not verified.")

    async def _submission_error(self, command: Command, err: CloudError) -> str:
        """Only explicit eligibility or route changes should disable controls."""
        support = self.coordinator.data.capability
        match err.reason:
            case "command_not_eligible":
                support.controls[command] = "eligibility changed"
                status = "GM no longer reports eligibility"
            case "command_route_not_implemented":
                support.controls[command] = ROUTE_NOT_IMPLEMENTED
                status = "GM advertises a command route this integration has not implemented"
            case "cabin_temperature_not_eligible":
                support.advertised[CABIN_START_COMMAND] = "eligibility changed"
                status = "GM no longer reports eligibility for cabin preconditioning"
            case "cabin_temperature_route_not_implemented":
                support.unsupported_routes = (*support.unsupported_routes, CABIN_START_COMMAND)
                status = "GM advertises a cabin preconditioning route this integration has not implemented"
            case _:
                stage = _STAGE_LABELS.get(err.stage)
                status = f"{stage} returned {err}" if stage else str(err)
                if err.gm_error_code is not None:
                    status = f"{status} (GM code {err.gm_error_code})"
                return status
        await self.coordinator.async_save_controls()
        return status

    def _accept_receipt(
        self, command: Command, receipt: CommandReceipt, early: list[CommandReply], deadline: float
    ) -> None:
        status = receipt.status
        if status in {CommandStatus.SUBMITTED, CommandStatus.IN_PROGRESS}:
            request_id = receipt.request_id
            reply = next((r for r in early if request_id and r.matches(command, request_id)), None)
            if reply is None or monotonic() > deadline:
                self._track(command, receipt, deadline)
                return
            status = reply.status
        self._publish(command, status)
        if status in {CommandStatus.FAILED, CommandStatus.CANCELED}:
            raise HomeAssistantError(f"Command {status}.")

    def _track(self, command: Command, receipt: CommandReceipt, deadline: float) -> None:
        # A reference is enough for a future push. Only the trusted URL in a
        # pending receipt also allows a read-only status check.
        if receipt.request_id and monotonic() < deadline:
            self.pending = PendingCommand(command, receipt.request_id, deadline)
            if receipt.status == CommandStatus.IN_PROGRESS and receipt.status_url:
                owner = self.coordinator
                self.monitor = owner.config_entry.async_create_background_task(
                    owner.hass, self._monitor(self.pending, receipt), f"{DOMAIN} command status"
                )
                self._publish(command, CommandStatus.IN_PROGRESS)
                return
        self._publish(command, "accepted, completion unconfirmed")

    def confirm(self, reply: CommandReply) -> Command | None:
        """Resolve only the live request. An acknowledgement is not a physical state."""
        if self._early_replies is not None:
            # Push can beat the POST receipt. Keep a bounded, ordered buffer so
            # a different action with the same ID cannot mask the first valid reply.
            if len(self._early_replies) < _MAX_EARLY_REPLIES and reply not in self._early_replies:
                self._early_replies.append(reply)
            return None
        pending = self.pending
        if pending is None:
            return None
        if monotonic() > pending.deadline:
            self.pending = None
            return None
        if not reply.matches(pending.command, pending.request_id):
            return None
        self.cancel()
        self._publish(pending.command, reply.status)
        return pending.command

    async def _monitor(self, pending: PendingCommand, receipt: CommandReceipt) -> None:
        owner = self.coordinator
        command = pending.command
        try:
            async with asyncio.timeout(max(0, pending.deadline - monotonic())):
                poll = await self._wait_for_status(receipt, pending.deadline)
        except TimeoutError:
            self.pending = None
            self._publish(command, "timed out, completion unconfirmed")
        except AuthError:
            owner.config_entry.async_start_reauth_if_available(owner.hass)
            self._publish(command, "status unavailable, sign in to Chevrolet again")
        except CloudError as err:
            owner.record_retry(err)
            self._publish(command, f"status unavailable ({err})")
        except OSError:
            self._publish(command, "status unavailable (GM session unavailable)")
        else:
            if poll is None:
                self._publish(command, "status check stopped during GM cooldown")
                return
            status = await owner.async_apply_status_poll(command, poll)
            # An inconclusive HTTP response still leaves time for a matching push.
            if status != CommandStatus.SUBMITTED:
                self.pending = None
            self._publish(command, status)

    async def _wait_for_status(self, receipt: CommandReceipt, deadline: float) -> CommandPoll | None:
        """Wait for push while connected. Never resubmit a command to check its status."""
        owner = self.coordinator
        push = owner.push
        while True:
            await push.disconnected.wait()
            await asyncio.sleep(COMMAND_STATUS_INTERVAL)
            if push.connected:
                continue
            async with owner.request_lock:
                # A refresh may have held the lock through a reconnect. The
                # client checks again after token renewal, just before the GET.
                if push.connected:
                    continue
                if monotonic() >= deadline:
                    raise TimeoutError
                if owner.in_cooldown:
                    return None
                poll = await owner.client.command_status(
                    owner.vin, receipt, can_check=push.disconnected.is_set
                )
                if poll.status != CommandStatus.IN_PROGRESS:
                    return poll
