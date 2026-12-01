"""The names a change reader sees for committed Messages.

A change names the kinds of record a commit appended, never their content. A
Message name says enough except for a Step exit: one that continues the Run
changes only execution evidence, while a return, failure or wait also settles
the goal, an answer or a request. The refinement exists only on that
notification and is never recorded.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.change_views import context_change_views
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.commands import RunTransitionKind
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.syscall.messages import SyscallSettledInError, SyscallSucceeded

STEP_EXIT_CONTINUED = parse_message_name("step.exit_recorded.continued")


def projected_change_names(message: Message) -> tuple[MessageName, ...]:
    payload = message.data
    if isinstance(payload, StepExitRecorded):
        return tuple(
            name
            for name, field in EXIT_RECEIPT_FIELDS.items()
            if getattr(payload, field) is not None
        )
    if (
        isinstance(payload, SyscallSucceeded | SyscallSettledInError)
        and payload.handle_ready is not None
    ):
        return (HANDLE_READY,)
    if context_change_views(message):
        return (CONTEXT_CHANGED,)
    return ()


def committed_change_names(messages: Iterable[Message]) -> frozenset[MessageName]:
    names: set[MessageName] = set()
    for message in messages:
        payload = message.data
        names.update(projected_change_names(message))
        if (
            message.meta.name == STEP_EXIT_RECORDED
            and isinstance(payload, StepExitRecorded)
            and payload.transition.kind is RunTransitionKind.CONTINUE
        ):
            names.add(STEP_EXIT_CONTINUED)
        else:
            names.add(message.meta.name)
    return frozenset(names)


__all__ = ["STEP_EXIT_CONTINUED", "committed_change_names", "projected_change_names"]
