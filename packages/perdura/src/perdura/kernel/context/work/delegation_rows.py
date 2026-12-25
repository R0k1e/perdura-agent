"""The Commands of delegated work, in the delegator's and the owner's store.

The delegator records what it sent before the owner has it. The owner's store
then takes the request message and the WorkItem in one transaction. When the
item ends, the delegator records that end once, as an input: code that awaits
it takes it, otherwise it wakes the delegator's model. Each Command decides on
the row the delegation id names, so a retry or a restart repeats nothing.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.message_rows import write_post
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.change import (
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
    context_changed_messages,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_LOST,
    DELEGATION_OWNER_STOPPED,
    DELEGATION_SETTLED,
    RECEIVE_DELEGATION,
    RECORD_DELEGATION,
    REMIND_IDLE_WORK,
    REPORT_OWNER_LOST,
    REPORT_OWNER_STOPPED,
    REQUEST_WORK_CANCEL,
    SETTLE_DELEGATION,
    WORK_CANCEL_REQUESTED,
    WORK_DELEGATED,
    WORK_IDLE_REMINDED,
    ReceiveDelegation,
    RecordDelegation,
    RemindIdleWork,
    ReportOwnerLost,
    ReportOwnerStopped,
    RequestWorkCancel,
    SettleDelegation,
    delegation_channel,
)
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.rows import (
    DELEGATION,
    INPUT,
    MEMBERSHIP,
    WORK_ITEM,
    ContextTransaction,
    active_inference,
    last_ended_turn,
)
from perdura.kernel.context.work.item_rows import commit_fact, new_item
from perdura.kernel.context.work.messages import WORK_CREATED, WORK_STARTED
from perdura.kernel.context.work.models import CreateWorkItem, WorkStarted
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkDelegation, WorkRef, WorkWaitKind
from perdura.kernel.context.work.runtime_message import message
from perdura.kernel.context.work.wait_rows import end_waits
from perdura.kernel.inbox.claims import receive_own_fact
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName


def record_delegation(tx: ContextTransaction, data: RecordDelegation) -> None:
    """Record what this Agent delegates, before the owner is asked."""

    context, sent = tx.context, data.sent
    if sent.delegator_context_id != context.context_id:
        raise ContextCommandRefused("The command names another Context")
    if context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("A closed Agent cannot delegate")
    if tx.get(DELEGATION, str(sent.delegation_id)) is not None:
        raise ContextCommandRefused("This delegation is already recorded")
    if sent.parent is not None:
        parent = tx.get(WORK_ITEM, str(sent.parent.work_item_id))
        if parent is None or parent.phase.is_terminal:
            raise ContextCommandRefused(
                "parent must be an open WorkItem of the delegating Agent"
            )
    tx.put(
        DelegationRecord(
            delegation_id=sent.delegation_id,
            receiver_context_id=sent.receiver_context_id,
            work_item_id=sent.work_item_id,
            request_message_id=sent.request_message_id,
            task=sent.task,
            anchor_message_id=sent.anchor_message_id,
            parent=sent.parent,
            sent_at=data.occurred_at,
            code_run_id=sent.code_run_id,
        )
    )
    tx.fact(
        sent.delegation_id,
        WORK_DELEGATED,
        sent,
        at=data.occurred_at,
        source=data.source,
    )


def receive_delegation(tx: ContextTransaction, data: ReceiveDelegation) -> None:
    """Take the request and the WorkItem it asks for into the owner's store."""

    context = tx.context
    if data.receiver_context_id != context.context_id:
        raise ContextCommandRefused("The command names another Context")
    if context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("The receiving Agent is not open")
    if (
        data.delegator_context_id is not None
        and context.parent_context_id != data.delegator_context_id
    ):
        raise ContextCommandRefused(
            "An Agent delegates only to the Agents directly below it"
        )
    channel_id, sender = delegation_channel(
        data.receiver_context_id, data.delegator_context_id
    )
    if tx.get(MEMBERSHIP, str(channel_id), str(sender)) is None:
        raise ContextCommandRefused("The delegation channel is not open")
    item, created = new_item(
        tx,
        CreateWorkItem(
            work_item_id=data.work_item_id,
            context_id=data.receiver_context_id,
            goal=data.task,
            done_when=data.done_when,
            initial_refs=(data.request_message_id,),
            origin=WorkItemOrigin.RUNTIME,
            delegation=WorkDelegation(
                delegation_id=data.delegation_id,
                delegator_context_id=data.delegator_context_id,
                anchor_message_id=data.anchor_message_id,
                request_message_id=data.request_message_id,
                parent=data.parent,
                returns=data.returns,
                inputs=data.inputs,
            ),
            message_id=data.created_message_id,
            occurred_at=data.occurred_at,
        ),
        (WorkRef(message_id=data.request_message_id, channel_id=channel_id),),
    )
    facts = (
        message(WORK_CREATED, data.created_message_id, data.occurred_at, created),
        message(
            WORK_STARTED,
            data.started_message_id,
            data.occurred_at,
            WorkStarted(work_item_id=data.work_item_id),
        ),
    )
    lines = tuple(
        WorkChangeLine(
            transition=transition,
            goal=data.task,
            owner_context_id=data.receiver_context_id,
            cause=WorkChangeCause.RUNTIME,
        )
        for transition in (WorkChangeTransition.CREATED, WorkChangeTransition.STARTED)
    )
    for fact in facts:
        item = commit_fact(tx, item, fact)
    for changed in context_changed_messages(facts, lines):
        tx.append(changed)
    write_post(
        tx,
        PostCommunicationMessage(
            channel_id=channel_id,
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=data.task),
            attachments=data.attachments,
            message_id=data.request_message_id,
            occurred_at=data.occurred_at,
            caused_by=data.created_message_id,
            reply_to=None,
            origin=None,
            request_flags=data.request_flags,
        ),
        sends=False,
    )


def settle_delegation(tx: ContextTransaction, data: SettleDelegation) -> None:
    """Record how delegated work ended, once per end.

    A reopened item ends again, and that end is another outcome.
    """

    settled = data.settled
    record = tx.get(DELEGATION, str(settled.delegation_id))
    if record is None:
        raise ContextCommandRefused("This Agent did not make that delegation")
    if (record.receiver_context_id, record.work_item_id) != (
        settled.receiver_context_id,
        settled.work_item_id,
    ):
        raise ContextCommandRefused("The outcome belongs to another delegation")
    if record.outcome == settled.outcome:
        raise ContextCommandRefused("This outcome is already recorded")
    tx.put(record.model_copy(update={"outcome": settled.outcome}))
    tx.fact(
        data.message_id,
        DELEGATION_SETTLED,
        settled,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx)
    end_waits(tx, WorkWaitKind.WORK_ITEM, str(settled.work_item_id))


def report_owner_lost(tx: ContextTransaction, data: ReportOwnerLost) -> None:
    """Tell the delegator that the owner of open work is gone."""

    lost = data.lost
    record = tx.get(DELEGATION, str(lost.delegation_id))
    if (
        tx.context.lifecycle is not ContextLifecycle.OPEN
        or record is None
        or record.receiver_context_id != lost.receiver_context_id
        or record.work_item_id != lost.work_item_id
    ):
        raise ContextCommandRefused("This Agent holds no such delegation now")
    if tx.get(INPUT, str(data.message_id)) is not None:
        raise ContextCommandRefused("This loss is already reported")
    tx.fact(
        data.message_id,
        DELEGATION_OWNER_LOST,
        lost,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx)


def report_owner_stopped(tx: ContextTransaction, data: ReportOwnerStopped) -> None:
    """Tell the delegator that the owner stopped and left the work open."""

    stopped = data.stopped
    record = tx.get(DELEGATION, str(stopped.delegation_id))
    if (
        tx.context.lifecycle is not ContextLifecycle.OPEN
        or record is None
        or record.receiver_context_id != stopped.receiver_context_id
        or record.work_item_id != stopped.work_item_id
    ):
        raise ContextCommandRefused("This Agent holds no such delegation now")
    if tx.get(INPUT, str(data.message_id)) is not None:
        raise ContextCommandRefused("This stop is already reported")
    tx.fact(
        data.message_id,
        DELEGATION_OWNER_STOPPED,
        stopped,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx)


def request_cancel(tx: ContextTransaction, data: RequestWorkCancel) -> None:
    """Ask the owner to stop delegated work; the owner decides and ends it."""

    request = data.request
    item = tx.get(WORK_ITEM, str(request.work_item_id))
    if item is None or item.delegation is None:
        raise ContextCommandRefused("Only a delegated WorkItem takes a cancel request")
    if item.delegation.delegator_context_id != request.requested_by_context_id:
        raise ContextCommandRefused("Only the delegator asks to cancel its WorkItem")
    if item.phase.is_terminal:
        raise ContextCommandRefused("The WorkItem has already ended")
    tx.fact(
        data.message_id,
        WORK_CANCEL_REQUESTED,
        request,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx)


def remind_idle(tx: ContextTransaction, data: RemindIdleWork) -> None:
    """Remind an Agent that went idle of the work it still owns."""

    reminder, context = data.reminder, tx.context
    last = last_ended_turn(tx)
    if (
        reminder.context_id != context.context_id
        or context.lifecycle is not ContextLifecycle.OPEN
        or last is None
        or last.origin.operation_id != reminder.after_inference_id
        or active_inference(tx) is not None
    ):
        raise ContextCommandRefused("The idle reminder belongs to another moment")
    for work_item_id in reminder.open_work_item_ids:
        item = tx.get(WORK_ITEM, str(work_item_id))
        if item is None or item.phase.is_terminal:
            raise ContextCommandRefused("The reminded WorkItems are no longer open")
    tx.fact(
        data.message_id,
        WORK_IDLE_REMINDED,
        reminder,
        at=data.occurred_at,
        source=data.source,
    )
    receive_own_fact(tx)


DELEGATION_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    RECORD_DELEGATION: row_command(RecordDelegation, record_delegation),
    RECEIVE_DELEGATION: row_command(ReceiveDelegation, receive_delegation),
    SETTLE_DELEGATION: row_command(SettleDelegation, settle_delegation),
    REPORT_OWNER_LOST: row_command(ReportOwnerLost, report_owner_lost),
    REPORT_OWNER_STOPPED: row_command(ReportOwnerStopped, report_owner_stopped),
    REQUEST_WORK_CANCEL: row_command(RequestWorkCancel, request_cancel),
    REMIND_IDLE_WORK: row_command(RemindIdleWork, remind_idle),
}


__all__ = [
    "DELEGATION_COMMANDS",
    "receive_delegation",
    "record_delegation",
    "remind_idle",
    "report_owner_lost",
    "request_cancel",
    "settle_delegation",
]
