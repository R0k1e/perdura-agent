"""Typed observations used by decision tests before the batch is persisted."""

from collections.abc import Iterable

from perdura.abi.notice.message import Message
from perdura.kernel.context.change_views import context_change_views
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS, step_exit_receipt
from perdura.kernel.run.messages import StepStarted
from perdura.kernel.syscall.readiness import terminal_readiness


def observations(batch: Iterable[Message]) -> tuple[Message, ...]:
    ordered = []
    for message in batch:
        changes = context_change_views(message)
        if isinstance(message.data, StepStarted):
            ordered.extend(changes)
        ordered.append(message)
        if not isinstance(message.data, StepStarted):
            ordered.extend(changes)
        ready = terminal_readiness(message)
        if ready is not None:
            ordered.append(ready)
        ordered.extend(
            receipt
            for name in EXIT_RECEIPT_FIELDS
            if (receipt := step_exit_receipt(message, name)) is not None
        )
    return tuple(ordered)
