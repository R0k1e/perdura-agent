"""Project durable conversation admission over canonical Context facts."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationRecord,
)
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.operation.records import NativeOperationRecord


def awaited_message_id(operation: OperationRecord) -> str | None:
    """The message whose answer a CodeRun operation awaits, if it awaits one.

    Awaiting a sent message's response and awaiting a card both wait for the
    first answer someone else posts to one message of this Context.
    """

    if not isinstance(operation, NativeOperationRecord) or not isinstance(
        operation.origin, CodeRunOperationOrigin
    ):
        return None
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    if operation.request.name == AWAIT_MESSAGE_REPLY:
        anchor = arguments.get("message_id")
    elif operation.request.name == InteractionOperation.GET.value:
        anchor = arguments.get("request_message_id")
    else:
        return None
    return anchor if isinstance(anchor, str) else None
