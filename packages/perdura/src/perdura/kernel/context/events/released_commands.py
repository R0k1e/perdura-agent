"""How the commands ended that a released build ran for its firings.

A released `spawn` action ran a command, not code. The Operation that ran it is
claimed by the fact of its firing; no CodeRun states it.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.events import EventFunctionAction, SubscriptionId
from perdura.kernel.context.events.models import EventActionId, HeldSubscription
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.registration import readable_action
from perdura.kernel.context.events.subscription_reads import sound_subscription
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    EVENT_OCCURRENCE,
    OPERATION,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId

# The end of a failed command's error output that is shown.
_STDERR_CHARS = 2000
# How the function is named that the upgrade writes for a released command.
RELEASED_COMMAND_FUNCTION = "released_command_"
COMMAND_FAILURE_LIMIT = 3
# A release kept one selected command waiting at a time.
_NEWEST = 2


def is_released_command(rows: RowReader, action_id: EventActionId | None) -> bool:
    action = readable_action(rows, action_id)
    return isinstance(action, EventFunctionAction) and action.name.startswith(
        RELEASED_COMMAND_FUNCTION
    )


def scheduled_command(rows: RowReader, claim_id: MessageId) -> HeldSubscription | None:
    """The subscription this firing's command acts for."""
    claim = rows.get(CODE_RUN_CLAIM, str(claim_id))
    if claim is None:
        return None
    code = rows.get(CODE_RUN, str(claim.code_run_id))
    if (
        code is None
        or code.subscription_id is None
        or not is_released_command(rows, code.event_action)
    ):
        return None
    record = sound_subscription(rows, code.subscription_id)
    if (
        record is None
        or record.cancelled
        or record.subscription.action != code.event_action
    ):
        return None
    return record.subscription


def released_command(
    rows: RowReader, occurrence: EventOccurrence
) -> NativeOperationRecord | None:
    """The Operation that ran the command of a released firing, if one did."""

    return next(iter(rows.where(OPERATION, "claim", str(occurrence.message_id))), None)


def command_end(
    command: NativeOperationRecord,
) -> tuple[OperationOutcome | None, str | None]:
    """How a command ended; one that exits with another status than 0 failed."""

    if command.error is not None:
        return command.outcome, command.error.developer.summary
    value = None if command.result is None else command.result.value
    exit_code = value.get("exit_code") if isinstance(value, dict) else None
    if not isinstance(value, dict) or exit_code in (None, 0):
        return command.outcome, None
    stderr = str(value.get("stderr") or "").strip()[-_STDERR_CHARS:]
    return OperationOutcome.FAILED, f"The command exited with {exit_code}" + (
        f": {stderr}" if stderr else ""
    )


def last_command_error(rows: RowReader, subscription_id: SubscriptionId) -> str | None:
    """How the newest command that ran for a subscription failed, if it did."""

    newest = RowPage(
        lookup=("released_command", str(subscription_id)),
        limit=_NEWEST,
        newest_first=True,
    )
    for _number, occurrence in rows.page(EVENT_OCCURRENCE, newest):
        if (command := released_command(rows, occurrence)) is not None:
            return command_end(command)[1]
    return None


__all__ = [
    "COMMAND_FAILURE_LIMIT",
    "RELEASED_COMMAND_FUNCTION",
    "command_end",
    "is_released_command",
    "last_command_error",
    "released_command",
    "scheduled_command",
]
