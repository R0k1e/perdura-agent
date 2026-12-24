"""The one evaluation of a delivery's wake."""

from __future__ import annotations

from typing import assert_never

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_visibility import (
    MessageVisibilityContext,
    WakeAlways,
    WakeNever,
    WakeWhen,
)


def wake_admits(
    wake: WakeAlways | WakeNever | WakeWhen,
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    """Whether one wake policy wakes for this Message in this context."""

    match wake:
        case WakeAlways():
            return True
        case WakeNever():
            return False
        case WakeWhen():
            return wake.condition.predicate(message, context)
        case _:
            assert_never(wake)


__all__ = ["wake_admits"]
