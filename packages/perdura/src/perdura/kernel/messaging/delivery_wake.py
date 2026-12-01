"""The one evaluation of a delivery's wake, and the rule a run resolves it under."""

from __future__ import annotations

from collections.abc import Callable
from typing import assert_never

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_visibility import (
    MessageVisibilityContext,
    WakeAlways,
    WakeNever,
    WakePolicy,
    WakeWhen,
)

type DeliveryWakeRule = Callable[[MessageName, WakePolicy], WakePolicy]
"""The wake a run holds for one Message name, given the wake it declared."""


def keep_declared_wake(name: MessageName, declared: WakePolicy) -> WakePolicy:
    """The complete runtime's rule: every registration's own wake."""

    del name
    return declared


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


__all__ = ["DeliveryWakeRule", "keep_declared_wake", "wake_admits"]
