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

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
)
from perdura.kernel.context.work.records import (
    DelegatedObject,
    WorkParentRef,
    WorkPhase,
)
from perdura.kernel.context.work.returns import require_return_schema
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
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
]
