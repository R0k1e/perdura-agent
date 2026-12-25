"""Delegation: one message with a delegation identity plus the receiver's WorkItem.

The delegator records what it sent in its own store first (``work.delegated``).
The receiver's ContextActor then receives it: in one transaction it posts the
delegation message and creates the WorkItem it owns, already active. The
delegator reads that WorkItem's snapshot and never writes it. When the WorkItem
ends, the delegator records the outcome it received (``work.delegation_settled``),
which is one Inbox input: an awaiting coroutine claims it, otherwise it wakes
the delegator's model once. Every step is keyed by the delegation id, so a
retry or a Host restart repeats nothing.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.policy import validate_registered_context_resources
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.code_run_state import CodeRunId, InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
    DelegationRecord,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.command_messages import message as work_message
from perdura.kernel.context.work.command_messages import summarised
from perdura.kernel.context.work.decisions import decide_create_work_item
from perdura.kernel.context.work.messages import WORK_CREATED, WORK_STARTED
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    WorkItemOrigin,
    WorkStarted,
)
from perdura.kernel.context.work.records import (
    DelegatedObject,
    WorkDelegation,
    WorkParentRef,
    WorkPhase,
)
from perdura.kernel.context.work.returns import require_return_schema
from perdura.kernel.inbox.entries import inbox_entry
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

RECORD_DELEGATION = CommandName("work.record_delegation")
RECEIVE_DELEGATION = CommandName("work.receive_delegation")
SETTLE_DELEGATION = CommandName("work.settle_delegation")
REQUEST_WORK_CANCEL = CommandName("work.request_cancel")
REPORT_OWNER_LOST = CommandName("work.report_owner_lost")
REPORT_OWNER_STOPPED = CommandName("work.report_owner_stopped")

WORK_DELEGATED = parse_message_name("work.delegated")
DELEGATION_SETTLED = parse_message_name("work.delegation_settled")
WORK_CANCEL_REQUESTED = parse_message_name("work.cancel_requested")
DELEGATION_OWNER_LOST = parse_message_name("work.delegation_owner_lost")
DELEGATION_OWNER_STOPPED = parse_message_name("work.delegation_owner_stopped")
REMIND_IDLE_WORK = CommandName("work.remind_idle")
WORK_IDLE_REMINDED = parse_message_name("work.idle_reminded")
# The CodeRun syscall that awaits one WorkItem's end.
AWAIT_WORK_COMPLETION = "work.await_completion"

# The text a delegation names its task with, bounded like a WorkItem goal.
DELEGATION_TASK_MAX_CHARS = 4000


class DelegationSent(BaseModel):
    """The delegator's own record of one delegation, before the receiver has it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation_id: MessageId
    delegator_context_id: ContextId
    receiver_context_id: ContextId
    work_item_id: WorkItemId
    request_message_id: MessageId
    task: str = Field(min_length=1, max_length=DELEGATION_TASK_MAX_CHARS)
    done_when: tuple[str, ...] | None = None
    returns: DelegatedObject = None
    inputs: DelegatedObject = None
    parent: WorkParentRef | None = None
    anchor_message_id: MessageId | None = None
    attachments: tuple[ResourceAttachment, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # The CodeRun that delegates, and what its narrower work lets a child do.
    code_run_id: CodeRunId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _check(self) -> DelegationSent:
        if self.receiver_context_id == self.delegator_context_id:
            raise ValueError("An Agent delegates to another Agent, not to itself")
        if (
            self.parent is not None
            and self.parent.context_id != self.delegator_context_id
        ):
            raise ValueError("parent names a WorkItem of the delegating Agent")
        if self.returns is not None:
            require_return_schema(self.returns)
        return self


class DelegationSettled(BaseModel):
    """The delegator received the end of one delegated WorkItem."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation_id: MessageId
    receiver_context_id: ContextId
    work_item_id: WorkItemId
    outcome: DelegationOutcome


class DelegationOwnerLost(BaseModel):
    """The owner of one open delegated WorkItem was closed, deleted or cannot serve.

    It is an input to the delegator. The WorkItem keeps its phase: only its
    owner ends it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation_id: MessageId
    receiver_context_id: ContextId
    work_item_id: WorkItemId
    reason: str = Field(min_length=1)
    # Absent when the owner's state cannot be read.
    last_progress: str | None = None


class DelegationOwnerStopped(BaseModel):
    """The owner of one open delegated WorkItem stopped working without ending it.

    It is an input to the delegator, which decides what follows. The owner was
    reminded of the item, and nothing it runs or waits for is left. The
    WorkItem keeps its phase.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation_id: MessageId
    receiver_context_id: ContextId
    work_item_id: WorkItemId
    phase: WorkPhase
    # The owner's last Inference, which names this stop.
    after_inference_id: OperationId
    # What the owner said last since it got the work; absent when it said nothing.
    last_reply: str | None = None


class WorkCancelRequested(BaseModel):
    """A delegator asked the owner to stop one delegated WorkItem.

    It is an input to the owner, whose model decides what to stop and settles
    the item; the Runtime does not guess which code belongs to the work.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    requested_by_context_id: ContextId | None = None
    reason: str | None = None


class RecordDelegation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sent: DelegationSent
    occurred_at: OccurredAt
    source: MessageSource


class ReceiveDelegation(BaseModel):
    """Receive one delegation into the receiver's store.

    ``delegator_context_id`` is absent for an operator's delegation through
    the Public API, which posts on the receiver's operator channel as the
    Dashboard.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    receiver_context_id: ContextId
    delegation_id: MessageId
    delegator_context_id: ContextId | None
    work_item_id: WorkItemId
    request_message_id: MessageId
    task: str = Field(min_length=1, max_length=DELEGATION_TASK_MAX_CHARS)
    done_when: tuple[str, ...] | None = None
    returns: DelegatedObject = None
    inputs: DelegatedObject = None
    parent: WorkParentRef | None = None
    anchor_message_id: MessageId | None = None
    attachments: tuple[ResourceAttachment, ...] = ()
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    created_message_id: MessageId
    started_message_id: MessageId
    occurred_at: OccurredAt

    @classmethod
    def of_sent(
        cls,
        sent: DelegationSent,
        *,
        created_message_id: MessageId,
        started_message_id: MessageId,
        occurred_at: OccurredAt,
    ) -> ReceiveDelegation:
        return cls(
            receiver_context_id=sent.receiver_context_id,
            delegation_id=sent.delegation_id,
            delegator_context_id=sent.delegator_context_id,
            work_item_id=sent.work_item_id,
            request_message_id=sent.request_message_id,
            task=sent.task,
            done_when=sent.done_when,
            returns=sent.returns,
            inputs=sent.inputs,
            parent=sent.parent,
            anchor_message_id=sent.anchor_message_id,
            attachments=sent.attachments,
            request_flags=sent.request_flags,
            created_message_id=created_message_id,
            started_message_id=started_message_id,
            occurred_at=occurred_at,
        )

    @model_validator(mode="after")
    def _check(self) -> ReceiveDelegation:
        if self.returns is not None:
            require_return_schema(self.returns)
        return self


class SettleDelegation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    settled: DelegationSettled
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ReportOwnerLost(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    lost: DelegationOwnerLost
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ReportOwnerStopped(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    stopped: DelegationOwnerStopped
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class RequestWorkCancel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request: WorkCancelRequested
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def delegation_channel(
    receiver_context_id: ContextId, delegator_context_id: ContextId | None
) -> tuple[ChannelId, EndpointId]:
    """The receiver's channel a delegation is posted on, and its sender."""

    if delegator_context_id is None:
        return (
            operator_channel_id(receiver_context_id),
            dashboard_endpoint_id(receiver_context_id),
        )
    return (
        parent_context_channel_id(receiver_context_id, delegator_context_id),
        context_endpoint_id(delegator_context_id),
    )


class WorkIdleReminded(BaseModel):
    """This Agent went idle while it still owns open WorkItems.

    Recorded once per idle period: ``after_run_id`` is the execution that
    ended before it, and a reminder's own execution is never followed by
    another one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    after_run_id: RunId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    after_inference_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    open_work_item_ids: tuple[WorkItemId, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_execution(self) -> WorkIdleReminded:
        if (self.after_run_id is None) == (self.after_inference_id is None):
            raise ValueError("Idle reminder requires one execution identity")
        return self


class RemindIdleWork(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reminder: WorkIdleReminded
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _state(state: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="delegation.state"
    )


def _fact(
    name: MessageName,
    message_id: MessageId,
    occurred_at: OccurredAt,
    source: MessageSource,
    data: BaseModel,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=source,
            at=occurred_at,
        ),
        data=data,
    )


def _authorize_record(data: BaseModel, state: BaseModel) -> bool:
    return (
        isinstance(data, RecordDelegation)
        and isinstance(state, ContextState)
        and state.record.context_id == data.sent.delegator_context_id
    )


def _decide_record(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=RecordDelegation, location="delegation.record"
    )
    context = _state(state)
    if context.record.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("A closed Agent cannot delegate")
    sent = command.sent
    if context.delegation(sent.delegation_id) is not None:
        raise ContextCommandRefused("This delegation is already recorded")
    if sent.parent is not None:
        parent = context.work.get(sent.parent.work_item_id)
        if parent is None or parent.phase.is_terminal:
            raise ContextCommandRefused(
                "parent must be an open WorkItem of the delegating Agent"
            )
    return (
        _fact(
            WORK_DELEGATED,
            sent.delegation_id,
            command.occurred_at,
            command.source,
            sent,
        ),
    )


def _authorize_receive(data: BaseModel, state: BaseModel) -> bool:
    return (
        isinstance(data, ReceiveDelegation)
        and isinstance(state, ContextState)
        and state.record.context_id == data.receiver_context_id
    )


def _decide_receive(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=ReceiveDelegation, location="delegation.receive"
    )
    context = _state(state)
    record = context.record
    if record.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("The receiving Agent is not open")
    if (
        command.delegator_context_id is not None
        and record.parent_context_id != command.delegator_context_id
    ):
        raise ContextCommandRefused(
            "An Agent delegates only to the Agents directly below it"
        )
    channel_id, sender = delegation_channel(
        command.receiver_context_id, command.delegator_context_id
    )
    if not context.communication.is_member(channel_id, sender):
        raise ContextCommandRefused("The delegation channel is not open")
    posted = decide_post_message(
        PostCommunicationMessage(
            channel_id=channel_id,
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=command.task),
            attachments=command.attachments,
            message_id=command.request_message_id,
            occurred_at=command.occurred_at,
            caused_by=command.created_message_id,
            reply_to=None,
            origin=None,
            request_flags=command.request_flags,
        ),
        context.communication,
        resources=context.resources,
        resource_validator=validate_registered_context_resources,
    )
    created = decide_create_work_item(
        CreateWorkItem(
            work_item_id=command.work_item_id,
            context_id=command.receiver_context_id,
            goal=command.task,
            done_when=command.done_when,
            initial_refs=(command.request_message_id,),
            origin=WorkItemOrigin.RUNTIME,
            delegation=WorkDelegation(
                delegation_id=command.delegation_id,
                delegator_context_id=command.delegator_context_id,
                anchor_message_id=command.anchor_message_id,
                request_message_id=command.request_message_id,
                parent=command.parent,
                returns=command.returns,
                inputs=command.inputs,
            ),
            message_id=command.created_message_id,
            occurred_at=command.occurred_at,
        ),
        context.work,
    )
    work = summarised(
        (
            work_message(
                WORK_CREATED,
                command.created_message_id,
                command.occurred_at,
                created,
            ),
            work_message(
                WORK_STARTED,
                command.started_message_id,
                command.occurred_at,
                WorkStarted(work_item_id=command.work_item_id),
            ),
        ),
        context.work,
    )
    # The WorkItem is created before the message that cites it is posted, in
    # the same batch.
    return (*work, posted)


def _authorize_settle(data: BaseModel, state: BaseModel) -> bool:
    return isinstance(data, SettleDelegation) and isinstance(state, ContextState)


def _decide_settle(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=SettleDelegation, location="delegation.settle"
    )
    context = _state(state)
    record = context.delegation(command.settled.delegation_id)
    if record is None:
        raise ContextCommandRefused("This Agent did not make that delegation")
    if (
        record.receiver_context_id != command.settled.receiver_context_id
        or record.work_item_id != command.settled.work_item_id
    ):
        raise ContextCommandRefused("The outcome belongs to another delegation")
    if record.outcome == command.settled.outcome:
        raise ContextCommandRefused("This outcome is already recorded")
    return (
        _fact(
            DELEGATION_SETTLED,
            command.message_id,
            command.occurred_at,
            command.source,
            command.settled,
        ),
    )


def _authorize_owner_lost(data: BaseModel, state: BaseModel) -> bool:
    return isinstance(data, ReportOwnerLost) and isinstance(state, ContextState)


def _decide_owner_lost(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=ReportOwnerLost, location="delegation.report_owner_lost"
    )
    context = _state(state)
    record = context.delegation(command.lost.delegation_id)
    if (
        context.record.lifecycle is not ContextLifecycle.OPEN
        or record is None
        or record.receiver_context_id != command.lost.receiver_context_id
        or record.work_item_id != command.lost.work_item_id
    ):
        raise ContextCommandRefused("This Agent holds no such delegation now")
    if inbox_entry(context, command.message_id) is not None:
        raise ContextCommandRefused("This loss is already reported")
    return (
        _fact(
            DELEGATION_OWNER_LOST,
            command.message_id,
            command.occurred_at,
            command.source,
            command.lost,
        ),
    )


def _authorize_cancel_request(data: BaseModel, state: BaseModel) -> bool:
    return isinstance(data, RequestWorkCancel) and isinstance(state, ContextState)


def _decide_cancel_request(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=RequestWorkCancel, location="delegation.cancel_request"
    )
    context = _state(state)
    item = context.work.get(command.request.work_item_id)
    if item is None or item.delegation is None:
        raise ContextCommandRefused("Only a delegated WorkItem takes a cancel request")
    if item.delegation.delegator_context_id != command.request.requested_by_context_id:
        raise ContextCommandRefused("Only the delegator asks to cancel its WorkItem")
    if item.phase.is_terminal:
        raise ContextCommandRefused("The WorkItem has already ended")
    return (
        _fact(
            WORK_CANCEL_REQUESTED,
            command.message_id,
            command.occurred_at,
            command.source,
            command.request,
        ),
    )


def _authorize_idle(data: BaseModel, state: BaseModel) -> bool:
    return isinstance(data, RemindIdleWork) and isinstance(state, ContextState)


def _decide_idle(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=RemindIdleWork, location="delegation.idle_reminder"
    )
    context = _state(state)
    reminder = command.reminder
    if context.code_runs.admissions:
        admission = context.code_runs.admissions[-1]
        valid = (
            (
                reminder.after_inference_id == admission.origin.operation_id
                if reminder.after_inference_id is not None
                else reminder.after_run_id is not None
                and admission.origin.run_id == reminder.after_run_id
            )
            and admission.lifecycle is not None
            and admission.lifecycle.phase is not InferencePhase.QUEUED
        )
    else:
        valid = bool(
            reminder.after_inference_id is None
            and reminder.after_run_id is not None
            and legacy_runs.retained_runs(context)
            and legacy_runs.retained_runs(context)[-1].invocation.run_id
            == reminder.after_run_id
        )
    if (
        reminder.context_id != context.record.context_id
        or context.record.lifecycle is not ContextLifecycle.OPEN
        or not valid
    ):
        raise ContextCommandRefused("The idle reminder belongs to another moment")
    open_items = {
        item.work_item_id for item in context.work.open_items(context.record.context_id)
    }
    if not set(reminder.open_work_item_ids) <= open_items:
        raise ContextCommandRefused("The reminded WorkItems are no longer open")
    return (
        _fact(
            WORK_IDLE_REMINDED,
            command.message_id,
            command.occurred_at,
            command.source,
            reminder,
        ),
    )


def reduce_delegation_message(state: BaseModel, message: Message) -> BaseModel:
    context = _state(state)
    if message.meta.name == WORK_DELEGATED:
        sent = require_closed_frozen_model_instance(
            message.data, model_type=DelegationSent, location="delegation.sent"
        )
        return context.model_copy(
            update={
                "delegations": (
                    *context.delegations,
                    DelegationRecord(
                        delegation_id=sent.delegation_id,
                        receiver_context_id=sent.receiver_context_id,
                        work_item_id=sent.work_item_id,
                        request_message_id=sent.request_message_id,
                        task=sent.task,
                        anchor_message_id=sent.anchor_message_id,
                        parent=sent.parent,
                        sent_at=message.meta.at,
                        code_run_id=sent.code_run_id,
                    ),
                )
            }
        )
    if message.meta.name == DELEGATION_SETTLED:
        settled = require_closed_frozen_model_instance(
            message.data, model_type=DelegationSettled, location="delegation.settled"
        )
        return context.model_copy(
            update={
                "delegations": tuple(
                    record.model_copy(update={"outcome": settled.outcome})
                    if record.delegation_id == settled.delegation_id
                    else record
                    for record in context.delegations
                )
            }
        )
    return context


def _retained(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def delegation_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=WORK_DELEGATED,
            scope=MessageScope.CONTEXT,
            payload=DelegationSent,
            schema_version=SchemaVersion(1),
            reducer=reduce_delegation_message,
        ),
        MessageDefinition(
            name=DELEGATION_SETTLED,
            scope=MessageScope.CONTEXT,
            payload=DelegationSettled,
            schema_version=SchemaVersion(1),
            reducer=reduce_delegation_message,
        ),
        MessageDefinition(
            name=DELEGATION_OWNER_LOST,
            scope=MessageScope.CONTEXT,
            payload=DelegationOwnerLost,
            schema_version=SchemaVersion(1),
            reducer=_retained,
        ),
        MessageDefinition(
            name=DELEGATION_OWNER_STOPPED,
            scope=MessageScope.CONTEXT,
            payload=DelegationOwnerStopped,
            schema_version=SchemaVersion(1),
            reducer=_retained,
        ),
        MessageDefinition(
            name=WORK_CANCEL_REQUESTED,
            scope=MessageScope.CONTEXT,
            payload=WorkCancelRequested,
            schema_version=SchemaVersion(1),
            reducer=_retained,
        ),
        MessageDefinition(
            name=WORK_IDLE_REMINDED,
            scope=MessageScope.CONTEXT,
            payload=WorkIdleReminded,
            schema_version=SchemaVersion(1),
            reducer=_retained,
        ),
    )


def delegation_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=RECORD_DELEGATION,
            actor_scope=ActorScope.CONTEXT,
            input_model=RecordDelegation,
            fingerprint_projector=default_fingerprint_projector(RecordDelegation),
            authorizer=_authorize_record,
            decision=_decide_record,
            emitted_message_names=(WORK_DELEGATED,),
        ),
        CommandDefinition(
            name=RECEIVE_DELEGATION,
            actor_scope=ActorScope.CONTEXT,
            input_model=ReceiveDelegation,
            fingerprint_projector=default_fingerprint_projector(ReceiveDelegation),
            authorizer=_authorize_receive,
            decision=_decide_receive,
            emitted_message_names=(
                WORK_CREATED,
                WORK_STARTED,
                CONTEXT_CHANGED,
                MESSAGE_POSTED,
            ),
        ),
        CommandDefinition(
            name=SETTLE_DELEGATION,
            actor_scope=ActorScope.CONTEXT,
            input_model=SettleDelegation,
            fingerprint_projector=default_fingerprint_projector(SettleDelegation),
            authorizer=_authorize_settle,
            decision=_decide_settle,
            emitted_message_names=(DELEGATION_SETTLED,),
        ),
        CommandDefinition(
            name=REPORT_OWNER_LOST,
            actor_scope=ActorScope.CONTEXT,
            input_model=ReportOwnerLost,
            fingerprint_projector=default_fingerprint_projector(ReportOwnerLost),
            authorizer=_authorize_owner_lost,
            decision=_decide_owner_lost,
            emitted_message_names=(DELEGATION_OWNER_LOST,),
        ),
        CommandDefinition(
            name=REQUEST_WORK_CANCEL,
            actor_scope=ActorScope.CONTEXT,
            input_model=RequestWorkCancel,
            fingerprint_projector=default_fingerprint_projector(RequestWorkCancel),
            authorizer=_authorize_cancel_request,
            decision=_decide_cancel_request,
            emitted_message_names=(WORK_CANCEL_REQUESTED,),
        ),
        CommandDefinition(
            name=REMIND_IDLE_WORK,
            actor_scope=ActorScope.CONTEXT,
            input_model=RemindIdleWork,
            fingerprint_projector=default_fingerprint_projector(RemindIdleWork),
            authorizer=_authorize_idle,
            decision=_decide_idle,
            emitted_message_names=(WORK_IDLE_REMINDED,),
        ),
    )


__all__ = [
    "AWAIT_WORK_COMPLETION",
    "DELEGATION_OWNER_LOST",
    "DELEGATION_OWNER_STOPPED",
    "DELEGATION_SETTLED",
    "RECEIVE_DELEGATION",
    "RECORD_DELEGATION",
    "REMIND_IDLE_WORK",
    "REPORT_OWNER_LOST",
    "REPORT_OWNER_STOPPED",
    "REQUEST_WORK_CANCEL",
    "SETTLE_DELEGATION",
    "WORK_CANCEL_REQUESTED",
    "WORK_DELEGATED",
    "WORK_IDLE_REMINDED",
    "DelegationOutcome",
    "DelegationOwnerLost",
    "DelegationOwnerStopped",
    "DelegationRecord",
    "DelegationSent",
    "DelegationSettled",
    "ReceiveDelegation",
    "RecordDelegation",
    "RemindIdleWork",
    "ReportOwnerLost",
    "ReportOwnerStopped",
    "RequestWorkCancel",
    "SettleDelegation",
    "WorkCancelRequested",
    "WorkIdleReminded",
    "delegation_channel",
    "delegation_command_definitions",
    "delegation_message_definitions",
]
