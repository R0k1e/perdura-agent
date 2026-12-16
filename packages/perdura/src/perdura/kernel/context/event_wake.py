"""Which deliveries may wake a Task: every declared wake, or messages only.

A run without event wakes keeps every delivery -- each still enters its
Task's inbox and is rendered on the next Step that Task runs -- and narrows
only which of them start that Step. What remains is what is not an event: a
message addressed to the Task, the Requester's goal revision, a change line,
the Task's own Step report and a source's refused, unavailable or restored
fact. A ready Handle, an event firing (a timer's
included) and every other runtime notice wakes nothing by itself.
"""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import WakeNever, WakePolicy
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.code_run_state import CODE_RUN_SETTLED
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.delivery_wake import (
    DeliveryWakeRule,
    keep_declared_wake,
)
from perdura.kernel.run.suspend_deadline import SUSPEND_DEADLINE_REACHED


@unique
class EventWakeMode(StrEnum):
    """Whether an event, or only a message, can wake a Task."""

    EVENTS_AND_MESSAGES = "events_and_messages"
    MESSAGES_ONLY = "messages_only"


# The deliveries whose declared wake is not an event's: a directed message,
# the Requester's goal revision, a change line (its Work lines exist only
# where the work lifecycle does), the Task's own Step report, its timed
# suspend's deadline, which is time, and a source's refused, unavailable or
# restored fact, which says whether messages can reach it at all.
_NOT_AN_EVENT: frozenset[MessageName] = frozenset(
    {
        MESSAGE_POSTED,
        CODE_RUN_SETTLED,
        CONTEXT_METADATA_CHANGED,
        CONTEXT_CHANGED,
        STEP_REPORT,
        SUSPEND_DEADLINE_REACHED,
        *SOURCE_FAILURE_MESSAGE_NAMES,
    }
)


def messages_only_wake(name: MessageName, declared: WakePolicy) -> WakePolicy:
    """The wake one delivery holds when only a message wakes a Task."""

    if name in _NOT_AN_EVENT:
        return declared
    return WakeNever()


def delivery_wake_rule(mode: EventWakeMode) -> DeliveryWakeRule:
    """The one wake rule a Context's message definitions resolve under."""

    if mode is EventWakeMode.EVENTS_AND_MESSAGES:
        return keep_declared_wake
    return messages_only_wake


__all__ = [
    "EventWakeMode",
    "delivery_wake_rule",
    "messages_only_wake",
]
