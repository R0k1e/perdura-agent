"""Which kind of Inbox input a logged Message was, for reports on past wakes.

This names the wake table's vocabulary; it decides no wake
(`perdura.kernel.inbox.wakes`).
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunOutcome,
)
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DELIVERY_SUCCEEDED
from perdura.kernel.inbox.wake_table import InboxInputKind
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from pydantic import JsonValue

_IDLE_REMINDED = parse_message_name("work.idle_reminded")


def logged_input_kind(name: MessageName, body: Mapping[str, JsonValue]) -> str:
    """The wake table's kind of the input this committed Message was."""

    if name == CODE_RUN_SETTLED:
        return (
            InboxInputKind.DECISION_REQUESTED
            if body.get("outcome") == CodeRunOutcome.NEEDS_DECISION.value
            else InboxInputKind.CODE_RUN_SETTLED
        ).value
    if name in {CODE_RUN_STILL_RUNNING, _IDLE_REMINDED}:
        return InboxInputKind.PROGRESS_REMINDER.value
    if name in {DELIVERY_SUCCEEDED, DELIVERY_ABANDONED}:
        return InboxInputKind.DELIVERY_SETTLED.value
    if name in CALL_END_MESSAGE_NAMES:
        return InboxInputKind.UNAWAITED_RESULT.value
    if name == INFERENCE_CONTEXT_FULL:
        return InboxInputKind.CONTEXT_FULL.value
    if name == CONTEXT_METADATA_CHANGED:
        return InboxInputKind.INSTRUCTIONS_CHANGED.value
    return InboxInputKind.MESSAGE.value


__all__ = ["logged_input_kind"]
