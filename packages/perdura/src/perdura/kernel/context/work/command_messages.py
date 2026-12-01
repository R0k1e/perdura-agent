"""Shared Message construction for canonical Work command decisions."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.context.change import ContextChanged, context_changed_messages
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkState,
)
from perdura.kernel.context.work.runtime_message import message
from perdura.kernel.context.work.transform import work_change_lines


def summarised(
    state_messages: tuple[Message, ...],
    work: WorkState,
) -> tuple[Message, ...]:
    """Record the historical Work change with the fact that caused it."""

    lines = work_change_lines(state_messages, work)
    if not lines:
        return state_messages
    if len(state_messages) == 1:
        anchor = state_messages[0]
        if isinstance(anchor.data, WorkCreated | WorkStarted | WorkCompleted):
            return (
                anchor.model_copy(
                    update={
                        "data": anchor.data.model_copy(
                            update={"context_change": ContextChanged(lines=lines)}
                        )
                    }
                ),
            )
    return (*state_messages, *context_changed_messages(state_messages, lines))


__all__ = ["message", "summarised"]
