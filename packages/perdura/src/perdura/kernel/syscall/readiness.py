"""Readiness carried by the same-owner terminal that caused it."""

from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.notice.message import Message, RuntimeMessageSource
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.kernel.messaging.projected_identity import projected_id
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.syscall.messages import (
    SETTLEMENT_OUTCOME_BY_MESSAGE,
    SYSCALL_SUCCEEDED,
    SettledHandleReadiness,
    SyscallSettledInError,
    SyscallSucceeded,
)


def attach_terminal_readiness(
    facts: tuple[Message, ...], operation: OperationRecord
) -> tuple[Message, ...]:
    if len(facts) != 2:
        return facts
    terminal, notice = facts
    ready = notice.data
    data = terminal.data
    source = notice.meta.source
    if (
        notice.meta.name != HANDLE_READY
        or not isinstance(ready, HandleReady)
        or isinstance(ready.identity, ContextGoalIdentity)
        or not isinstance(data, SyscallSucceeded | SyscallSettledInError)
        or not isinstance(source, RuntimeMessageSource)
        or ready.context_id != operation.context_id
        or ready.owner_run_id != operation.run_id
        or ready.operation != operation.request.name
    ):
        return facts
    anchored = terminal.model_copy(
        update={
            "data": data.model_copy(
                update={
                    "handle_ready": SettledHandleReadiness(
                        identity=ready.identity,
                        context_id=ready.context_id,
                        owner_run_id=ready.owner_run_id,
                        operation=ready.operation,
                        content_authority=source.content_authority,
                    )
                }
            )
        }
    )
    view = terminal_readiness(anchored)
    return (anchored,) if view is not None and view.data == ready else facts


def terminal_readiness(anchor: Message) -> Message | None:
    if (
        anchor.meta.name not in SETTLEMENT_OUTCOME_BY_MESSAGE
        and anchor.meta.name != SYSCALL_SUCCEEDED
    ):
        return None
    payload = anchor.data
    if not isinstance(payload, SyscallSucceeded | SyscallSettledInError):
        return None
    ready = payload.handle_ready
    source = anchor.meta.source
    if ready is None or not isinstance(source, RuntimeMessageSource):
        return None
    succeeded = isinstance(payload, SyscallSucceeded)
    return Message(
        meta=anchor.meta.model_copy(
            update={
                "id": projected_id(anchor.meta.id, "handle_ready"),
                "name": HANDLE_READY,
                "source": source.model_copy(
                    update={"content_authority": ready.content_authority}
                ),
                "reply_to": None,
                "caused_by": anchor.meta.id,
            }
        ),
        data=HandleReady(
            operation_id=payload.operation_id,
            context_id=ready.context_id,
            owner_run_id=ready.owner_run_id,
            identity=ready.identity,
            operation=ready.operation,
            status=OperationOutcome.SUCCEEDED
            if succeeded
            else SETTLEMENT_OUTCOME_BY_MESSAGE[anchor.meta.name],
            error_summary=None if succeeded else payload.error.agent_sentence,
        ),
    )
