"""Delegation: one message with a delegation identity plus the receiver's WorkItem.

The delegator records the whole request in its own store first, as one row that
``work.delegated`` names. The receiver's ContextActor then receives it: in one
transaction it posts the delegation message and creates the WorkItem it owns,
already active. The delegator reads that WorkItem's snapshot and never writes it. When the WorkItem
ends, the delegator records the outcome it received (``work.delegation_settled``),
which is one Inbox input: an awaiting coroutine claims it, otherwise it wakes
the delegator's model once. Every step is keyed by the delegation id, so a
retry or a Host restart repeats nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.context.delegation_records import (
    Delegation,
    DelegationOutcome,
)
from perdura.kernel.context.work.records import (
    WorkPhase,
)
from perdura.kernel.context.work.returns import require_return_schema
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    WorkItemId,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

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


def _may_be_asked(delegation: Delegation) -> Delegation:
    if delegation.receiver_context_id == delegation.delegator_context_id:
        raise ValueError("An Agent delegates to another Agent, not to itself")
    if (
        delegation.parent is not None
        and delegation.parent.context_id != delegation.delegator_context_id
    ):
        raise ValueError("parent names a WorkItem of the delegating Agent")
    if delegation.returns is not None:
        require_return_schema(delegation.returns)
    return delegation


# A delegation a Command may record or hand over.
AskedDelegation = Annotated[Delegation, AfterValidator(_may_be_asked)]


@dataclass(frozen=True)
class DelegationKey:
    """The ids of one delegation, derived from the call that makes it.

    The same call names the same delegation, so a repeated one repeats nothing.
    """

    digest: str

    @classmethod
    def of_call(cls, delegator_id: ContextId, call: str) -> DelegationKey:
        """The delegation an Agent's code makes with one call."""

        return cls(derive_intent_digest("work.delegate", str(delegator_id), call))

    @property
    def command_id(self) -> CommandId:
        return CommandId(self.digest)

    @property
    def delegation_id(self) -> MessageId:
        return derive_message_id(self.command_id, 0)

    @property
    def request_message_id(self) -> MessageId:
        return derive_message_id(self.command_id, 1)

    @property
    def work_item_id(self) -> WorkItemId:
        return WorkItemId(short_id_from_digest(ObjectKind.WORK_ITEM, self.digest))


class WorkDelegated(BaseModel):
    """An Agent delegated work. The delegation this fact is named by holds it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receiver_context_id: ContextId
    work_item_id: WorkItemId


class DelegationSettled(InputFact):
    """The delegator received the end of one delegated WorkItem."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation_id: MessageId
    receiver_context_id: ContextId
    work_item_id: WorkItemId
    outcome: DelegationOutcome

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(
            kind=RequestSourceKind.DELEGATION, key=str(self.delegation_id)
        )


class DelegationOwnerLost(InputFact):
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

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(
            kind=RequestSourceKind.DELEGATION, key=str(self.delegation_id)
        )


class DelegationOwnerStopped(InputFact):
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

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(
            kind=RequestSourceKind.DELEGATION, key=str(self.delegation_id)
        )


class WorkCancelRequested(InputFact):
    """A delegator asked the owner to stop one delegated WorkItem.

    It is an input to the owner, whose model decides what to stop and settles
    the item; the Runtime does not guess which code belongs to the work.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    requested_by_context_id: ContextId | None = None
    reason: str | None = None

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(
            kind=RequestSourceKind.WORK_ITEM, key=str(self.work_item_id)
        )


class RecordDelegation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation: AskedDelegation
    source: MessageSource


class ReceiveDelegation(BaseModel):
    """Receive one delegation into the receiver's store.

    An operator's delegation through the Public API has no delegator. It posts
    on the receiver's operator channel as the Dashboard.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    delegation: AskedDelegation
    created_message_id: MessageId
    started_message_id: MessageId


def receive_command(delegation: Delegation) -> Command:
    """Hand one delegation over. Repeated, it is the same Command."""

    command_id = CommandId(
        derive_intent_digest("work.receive_delegation", str(delegation.delegation_id))
    )
    return Command(
        command_id=command_id,
        name=RECEIVE_DELEGATION,
        data=ReceiveDelegation(
            delegation=delegation,
            created_message_id=derive_message_id(command_id, 0),
            started_message_id=derive_message_id(command_id, 1),
        ),
    )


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


class WorkIdleReminded(InputFact):
    """This Agent went idle while it still owns open WorkItems.

    Recorded once for each item, until it is taken up again or its owner
    declares a wait for it. ``after_run_id`` is the execution that ended before
    it, and a reminder's own execution is never followed by another one.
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

    @property
    def goes_on_from(self) -> RequestSource:
        if self.after_inference_id is None:
            return RequestSource(kind=RequestSourceKind.RUN, key=str(self.after_run_id))
        return RequestSource(
            kind=RequestSourceKind.INFERENCE, key=str(self.after_inference_id)
        )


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
    "DelegationKey",
    "DelegationOutcome",
    "DelegationOwnerLost",
    "DelegationOwnerStopped",
    "DelegationSettled",
    "ReceiveDelegation",
    "RecordDelegation",
    "RemindIdleWork",
    "ReportOwnerLost",
    "ReportOwnerStopped",
    "RequestWorkCancel",
    "SettleDelegation",
    "WorkCancelRequested",
    "WorkDelegated",
    "WorkIdleReminded",
    "delegation_channel",
    "receive_command",
]
