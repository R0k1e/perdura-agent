"""Resolve and clear the waits WorkItem owners declare with ``waiting_for``."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkWait, WorkWaitKind
from perdura.primitive.identities import MessageId, OperationId, WorkItemId


def work_wait_for(state: ContextState, target_id: str) -> WorkWait | None:
    """The wait one id of this Context names, or None when it names nothing here."""

    if state.communication.stores_message(MessageId(target_id)):
        return WorkWait(kind=WorkWaitKind.MESSAGE, target_id=target_id)
    if state.operations.get(OperationId(target_id)) is not None:
        return WorkWait(kind=WorkWaitKind.OPERATION, target_id=target_id)
    if (
        state.work.get(WorkItemId(target_id)) is not None
        or _delegated(state, target_id) is not None
    ):
        return WorkWait(kind=WorkWaitKind.WORK_ITEM, target_id=target_id)
    return None


def work_wait_ended(state: ContextState, wait: WorkWait) -> bool:
    """Whether what the wait names has already ended in this state."""

    if wait.kind is WorkWaitKind.MESSAGE:
        # Only the replies to the target are read, by their index.
        return any(
            _answers(state, posted) == wait.target_id
            for posted in state.communication.replies_to(MessageId(wait.target_id))
        )
    return _ended_by_state(state, wait)


def _ended_by_state(state: ContextState, wait: WorkWait) -> bool:
    if wait.kind is WorkWaitKind.OPERATION:
        operation = state.operations.get(OperationId(wait.target_id))
        return operation is None or operation.outcome is not None
    if wait.kind is WorkWaitKind.WORK_ITEM:
        item = state.work.get(WorkItemId(wait.target_id))
        if item is not None:
            return item.phase.is_terminal
        # A WorkItem this Agent delegated lives in its owner's store; the
        # delegator's ledger records when it ended.
        delegated = _delegated(state, wait.target_id)
        return delegated is None or delegated.outcome is not None
    return False


def _delegated(state: ContextState, work_item_id: str) -> DelegationRecord | None:
    """The ledger row of a WorkItem this Agent delegated, if it delegated it."""

    return next(
        (record for record in state.delegations if record.work_item_id == work_item_id),
        None,
    )


def _answers(state: ContextState, posted: PostedCommunicationMessage | None) -> str:
    """The message id a newly posted reply from someone else answers, if any."""

    if (
        posted is None
        or posted.reply_to is None
        or posted.sender_endpoint_id == context_endpoint_id(state.record.context_id)
    ):
        return ""
    return str(posted.reply_to)


def clear_ended_work_waits(state: ContextState, message: Message) -> ContextState:
    """Clear every declared wait whose target ended with this committed fact."""

    waiting = tuple(
        item
        for item in state.work.items
        if item.waiting_for is not None and not item.phase.is_terminal
    )
    if not waiting:
        return state
    answered = (
        _answers(state, message_by_id(state.communication, message.meta.id))
        if message.meta.name == MESSAGE_POSTED
        else ""
    )
    work = state.work
    for item in waiting:
        wait = item.waiting_for
        if wait is None:
            continue
        ended = (
            wait.target_id == answered
            if wait.kind is WorkWaitKind.MESSAGE
            else _ended_by_state(state, wait)
        )
        if ended:
            work = work.replace(item.model_copy(update={"waiting_for": None}))
    if work is state.work:
        return state
    return state.model_copy(update={"work": work})


__all__ = ["clear_ended_work_waits", "work_wait_ended", "work_wait_for"]
