"""Who an unsettled Operation acts for, and whether that source is still live.

Every authorization check of a call asks this one rule. An origin proves its
identity with its own evidence, a Step with its Run and a CodeRun with its
claim; the conditions on the Context, the Operation and the goal are shared.
An origin that has no such evidence is refused.
"""

from perdura.abi.execution.syscall import (
    OperationRecord,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.primitive.identities import ContextId, MessageId, OperationId
from pydantic import BaseModel, ConfigDict, Field


class CodeRunOperationSource(BaseModel):
    """One Operation of a CodeRun and the goal it was admitted under."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    claim_message_id: MessageId
    operation_id: OperationId
    goal_epoch: int = Field(ge=0)


def only_waits(operation: OperationRecord) -> bool:
    """Whether the call only waits, so an input it did not return is given back.

    The answer to the approval of any other call was for that call alone.
    """

    return (
        operation.request.name in WAIT_ONLY_SYSCALLS and operation.authorization is None
    )


class CodeRunCancelled(ContextCommandRefused):
    """A person or a new goal cancelled the code whose call asks."""


class DetachedCallCannotAsk(ContextCommandRefused):
    """A person decided on this call after its code ended; it asks no more."""


class NonInteractiveCallCannotAsk(ContextCommandRefused):
    """This run is non-interactive, so nobody can be asked for approval."""
