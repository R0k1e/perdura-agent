"""Delegation between Agents and the routing of messages that follow it.

Every step here reads the snapshots of the Contexts involved and submits one
idempotent command to the one Context it changes, so running a step again,
after a retry or a Host restart, repeats nothing:

- a delegation is recorded by the delegator, then received by the receiver,
  which creates the WorkItem it owns in the receiving transaction;
- the end of a delegated WorkItem is recorded by the delegator once, and for
  Personal a receipt is posted under the person's original request;
- cancelling a WorkItem asks every open delegation made for it to stop;
- a message the person posts in reply to a delegated request is routed to the
  Agent that owns the delegation, without waking Personal;
- a received message a message-source subscription matches is claimed by it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from time import time
from typing import Protocol

from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextDelegateRequest
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    MessageEventSource,
    MessageEventValue,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_command_admission import (
    ContextCommandActorPort,
    ContextCommandAdmission,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import CodeRunId, InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_LOST,
    RECEIVE_DELEGATION,
    RECORD_DELEGATION,
    REMIND_IDLE_WORK,
    REPORT_OWNER_LOST,
    REQUEST_WORK_CANCEL,
    SETTLE_DELEGATION,
    WORK_IDLE_REMINDED,
    DelegationOwnerLost,
    DelegationSent,
    DelegationSettled,
    ReceiveDelegation,
    RecordDelegation,
    RemindIdleWork,
    ReportOwnerLost,
    RequestWorkCancel,
    SettleDelegation,
    WorkCancelRequested,
    WorkIdleReminded,
    delegation_channel,
)
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
    DelegationRecord,
)
from perdura.kernel.context.lifecycle_commands import close_open_revision
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.received_message import (
    RECEIVE_CONTEXT_MESSAGE,
    ContextMessageReceived,
    ReceiveContextMessage,
)
from perdura.kernel.context.routing import (
    CLAIM_MESSAGE_FOR_SUBSCRIPTION,
    ROUTE_INPUT,
    ClaimMessageForSubscription,
    DeliveryBasis,
    DeliveryRouting,
    InputRouted,
    RouteInput,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkParentRef,
    WorkPhase,
)
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.context.work.returns import require_return_schema
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    WorkItemId,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-delegation"),
)

OWNER_CLOSED_REASON = (
    "The Agent that owns this WorkItem was closed before ending it. The WorkItem "
    "is still open: reopen() the Agent to let it go on."
)
_OWNER_DELETED_REASON = (
    "The Agent that owns this WorkItem was deleted before ending it; nothing "
    "will end the WorkItem."
)
# A delegation whose other side cannot take part now: refused, gone or unable
# to serve. One of them never ends the reconciliation of the rest.
_COUNTERPART_UNAVAILABLE = (
    ContextAccessDenied,
    ContextNotFoundError,
    ContextDeletedError,
    ContextRuntimeUnavailableError,
    ContextCommandRefused,
)

Attach = Callable[[CommandId, OccurredAt], Awaitable[tuple[ResourceAttachment, ...]]]


class DelegationRefused(PermissionError):
    """A delegation the caller may not make; nothing was delegated."""


def delegation_result(item: WorkItemRecord) -> JsonObject:
    """How a delegated WorkItem ended, as its delegator reads it."""

    outcome: str | None
    if item.phase is WorkPhase.COMPLETED:
        outcome = "completed"
    elif item.phase is WorkPhase.CANCELLED:
        outcome = (
            "abandoned"
            if item.cancellation_outcome is None
            else item.cancellation_outcome.value
        )
    else:
        outcome = None
    return {
        "outcome": outcome,
        "returned": None
        if item.returned is None
        else item.returned.model_dump(mode="json"),
        "note": item.cancellation_note,
        "progress": item.progress,
        "files": [] if not item.results else list(item.results[-1].files),
    }


def terminal_result(ended: WorkTerminal) -> JsonObject:
    """How a WorkItem ended at one committed transition, reopened since or not."""

    if ended.cancellation is not None:
        return {
            "outcome": ended.cancellation.value,
            "returned": None,
            "note": ended.cancellation_note,
        }
    return {
        "outcome": "completed",
        "returned": None
        if ended.returned is None
        else ended.returned.model_dump(mode="json"),
        "note": None,
    }


def operator_delegation(
    receiver_id: ContextId,
    *,
    task: str,
    done_when: tuple[str, ...] | None,
    returns: JsonObject | None,
    inputs: JsonObject | None,
    idempotency_key: IdempotencyKey,
    occurred_at: OccurredAt,
) -> Command:
    """The command that delegates one task an operator gave to a Context.

    The same key names the same WorkItem, so a retried request repeats
    nothing.
    """

    if returns is not None:
        require_return_schema(returns)
    digest = derive_intent_digest(
        "work.delegate.operator", str(receiver_id), str(idempotency_key)
    )
    command_id = CommandId(digest)
    return Command(
        command_id=command_id,
        name=RECEIVE_DELEGATION,
        data=ReceiveDelegation(
            receiver_context_id=receiver_id,
            delegation_id=derive_message_id(command_id, 2),
            delegator_context_id=None,
            work_item_id=WorkItemId(short_id_from_digest(ObjectKind.WORK_ITEM, digest)),
            request_message_id=derive_message_id(command_id, 3),
            task=task,
            done_when=done_when,
            returns=returns,
            inputs=inputs,
            created_message_id=derive_message_id(command_id, 0),
            started_message_id=derive_message_id(command_id, 1),
            occurred_at=occurred_at,
        ),
    )


def idle_work_reminder(state: ContextState) -> Command | None:
    """Remind an Agent once when it goes idle still owning open WorkItems.

    Idle means its last execution has ended and no CodeRun runs or waits.
    A WorkItem that waits for something is not forgotten and reminds
    nothing. The reminder is keyed by the execution that ended, and the
    execution it wakes is never followed by another one.
    """

    if (
        state.record.lifecycle is not ContextLifecycle.OPEN
        or state.record.paused
        or state.code_runs.pending
    ):
        return None
    after_run_id = None
    after_inference_id = None
    if state.code_runs.admissions:
        last_admission = state.code_runs.admissions[-1]
        lifecycle = last_admission.lifecycle
        if (
            lifecycle is None
            or lifecycle.phase is InferencePhase.QUEUED
            or lifecycle.settled_at is None
        ):
            return None
        after_inference_id = last_admission.origin.operation_id
        after_id = after_inference_id
        settled_at = lifecycle.settled_at
        woken_by = last_admission.request_message_id
    elif legacy_runs.retained_runs(state):
        last = legacy_runs.retained_runs(state)[-1]
        if (
            last.phase not in SETTLED_RUN_PHASES
            or last.step_ids
            or last.transitioned_at is None
        ):
            return None
        after_run_id = last.invocation.run_id
        after_id = after_run_id
        settled_at = last.transitioned_at
        woken_by = last.invocation.wake_message_id
    else:
        return None
    if woken_by is not None and state.inbox.name_of(woken_by) == WORK_IDLE_REMINDED:
        return None
    forgotten = tuple(
        item.work_item_id
        for item in state.work.open_items(state.record.context_id)
        if item.waiting_for is None
    )
    if not forgotten:
        return None
    command_id = CommandId(
        derive_intent_digest(
            "work.remind_idle",
            str(state.record.context_id),
            str(after_id),
        )
    )
    return Command(
        command_id=command_id,
        name=REMIND_IDLE_WORK,
        data=RemindIdleWork(
            reminder=WorkIdleReminded(
                context_id=state.record.context_id,
                after_run_id=after_run_id,
                after_inference_id=after_inference_id,
                open_work_item_ids=forgotten,
            ),
            message_id=derive_message_id(command_id, 0),
            occurred_at=settled_at,
            source=_SOURCE,
        ),
    )


class ContextDelegationActorPort(ContextCommandActorPort, Protocol):
    async def read_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PostedCommunicationMessage | None: ...

    async def read_routing_metadata(self, context_id: ContextId) -> ContextMetadata: ...

    async def read_work_end(
        self, context_id: ContextId, work_item_id: WorkItemId
    ) -> MessageId | None: ...

    async def first_work_terminal_after(
        self,
        context_id: ContextId,
        work_item_id: WorkItemId,
        *,
        after: LogPosition,
        through: LogPosition,
    ) -> WorkTerminal | None: ...

    async def read_work_terminal(
        self,
        context_id: ContextId,
        work_item_id: WorkItemId,
        terminal_message_id: MessageId,
        *,
        through: LogPosition,
    ) -> WorkTerminal | None: ...


class ContextDelegations:
    def __init__(
        self,
        *,
        contexts: ContextDelegationActorPort,
        commands: ContextCommandAdmission,
        configurations: ContextRuntimeQueries,
        deadline: Callable[[], LocalDeadline],
        resources: Callable[[ContextId], ResourceApplicationService],
    ) -> None:
        self._contexts = contexts
        self._commands = commands
        self._configurations = configurations
        self._deadline = deadline
        self._resources = resources
        # Settled delegations of an owner that is not open with no later end to
        # record: such an owner commits none until its metadata changes.
        self._drained: set[tuple[MessageId, MessageId, int]] = set()
        # Delegations whose delegator was found to have a loss of the owner.
        self._loss_told: set[MessageId] = set()

    # -- delegation -------------------------------------------------------

    async def delegate_held(
        self,
        delegator: ContextState,
        request: ContextDelegateRequest,
        *,
        intent: str,
        anchor_message_id: MessageId | None,
        occurred_at: OccurredAt,
        attach: Attach | None,
        code_run_id: CodeRunId | None = None,
        request_flags: RequestFlags | None = None,
    ) -> WorkItemRecord:
        """Record and deliver one delegation; return the receiver's WorkItem."""

        delegator_id = delegator.record.context_id
        if delegator.record.lifecycle is not ContextLifecycle.OPEN:
            raise DelegationRefused("A closed Agent cannot delegate")
        try:
            receiver = await self._contexts.current(request.context_id)
        except ContextNotFoundError:
            raise DelegationRefused("No such Agent below you") from None
        if receiver.record.parent_context_id != delegator_id:
            raise DelegationRefused(
                "delegate reaches only the Agents directly below you"
            )
        await self._configurations.require_context_access_held(request.context_id)
        if receiver.record.lifecycle is not ContextLifecycle.OPEN:
            raise DelegationRefused(
                "That Agent is closed: reopen() it before delegating to it"
            )
        parent = None
        if request.parent is not None:
            if request.parent.context_id != delegator_id:
                raise DelegationRefused("parent names one of your own WorkItems")
            own = delegator.work.get(request.parent.work_item_id)
            if own is None or own.phase.is_terminal:
                raise DelegationRefused("parent must be one of your open WorkItems")
            parent = WorkParentRef(
                context_id=delegator_id, work_item_id=own.work_item_id
            )
        if request.returns is not None:
            require_return_schema(request.returns)
        digest = derive_intent_digest("work.delegate", str(delegator_id), intent)
        command_id = CommandId(digest)
        delegation_id = derive_message_id(command_id, 0)
        sent = DelegationSent(
            delegation_id=delegation_id,
            delegator_context_id=delegator_id,
            receiver_context_id=request.context_id,
            work_item_id=WorkItemId(short_id_from_digest(ObjectKind.WORK_ITEM, digest)),
            request_message_id=derive_message_id(command_id, 1),
            task=request.task,
            done_when=request.done_when,
            returns=request.returns,
            inputs=request.inputs,
            parent=parent,
            anchor_message_id=anchor_message_id,
            attachments=() if attach is None else await attach(command_id, occurred_at),
            code_run_id=code_run_id,
            request_flags=request_flags
            if receiver.record.layer is AgentRole.CHILD
            else None,
        )
        await self._commands.submit_held(
            delegator_id,
            Command(
                command_id=command_id,
                name=RECORD_DELEGATION,
                data=RecordDelegation(
                    sent=sent, occurred_at=occurred_at, source=_SOURCE
                ),
            ),
            deadline=self._deadline(),
        )
        await self._deliver_held(sent, occurred_at)
        current = await self._contexts.current(request.context_id)
        return current.work.require(sent.work_item_id)

    async def _deliver_held(self, sent: DelegationSent, at: OccurredAt) -> None:
        receiver = await self._contexts.current(sent.receiver_context_id)
        if receiver.work.get(sent.work_item_id) is not None:
            return
        command_id = CommandId(
            derive_intent_digest("work.receive_delegation", str(sent.delegation_id))
        )
        await self._commands.submit_held(
            sent.receiver_context_id,
            Command(
                command_id=command_id,
                name=RECEIVE_DELEGATION,
                data=ReceiveDelegation.of_sent(
                    sent,
                    created_message_id=derive_message_id(command_id, 0),
                    started_message_id=derive_message_id(command_id, 1),
                    occurred_at=at,
                ),
            ),
            deadline=self._deadline(),
        )

    async def request_cancel_held(
        self,
        delegator_id: ContextId,
        receiver_id: ContextId,
        work_item_id: WorkItemId,
        *,
        intent: str,
        reason: str | None,
        occurred_at: OccurredAt,
    ) -> WorkItemRecord:
        """Ask the owner of a WorkItem this Agent delegated to stop it."""

        receiver = await self._contexts.current(receiver_id)
        item = receiver.work.get(work_item_id)
        if (
            item is None
            or item.delegation is None
            or item.delegation.delegator_context_id != delegator_id
        ):
            raise DelegationRefused("That WorkItem was not delegated by you")
        if not item.phase.is_terminal:
            command_id = CommandId(
                derive_intent_digest(
                    "work.request_cancel", str(receiver_id), str(work_item_id), intent
                )
            )
            await self._commands.submit_held(
                receiver_id,
                Command(
                    command_id=command_id,
                    name=REQUEST_WORK_CANCEL,
                    data=RequestWorkCancel(
                        request=WorkCancelRequested(
                            work_item_id=work_item_id,
                            requested_by_context_id=delegator_id,
                            reason=reason,
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=occurred_at,
                        source=_SOURCE,
                    ),
                ),
                deadline=self._deadline(),
            )
        return (await self._contexts.current(receiver_id)).work.require(work_item_id)

    # -- reconciliation on every advance ----------------------------------

    async def reconcile_held(self, state: ContextState) -> None:
        """Bring every delegation this Context takes part in up to date."""

        for record in state.delegations:
            try:
                await self._reconcile_sent(state, record)
            except _COUNTERPART_UNAVAILABLE as error:
                logger.debug(
                    "Delegation {} is not reconciled now: {}",
                    record.delegation_id,
                    type(error).__name__,
                )
                await self._report_unreadable_owner(state, record, error)
        for item in state.work.items:
            delegation = item.delegation
            if delegation is None or delegation.delegator_context_id is None:
                continue
            try:
                delegator = await self._contexts.current(
                    delegation.delegator_context_id
                )
                record = delegator.delegation(delegation.delegation_id)
                if record is not None:
                    await self._settle(delegator, record, state, item)
            except _COUNTERPART_UNAVAILABLE as error:
                logger.debug(
                    "Delegation {} result is not delivered now: {}",
                    delegation.delegation_id,
                    type(error).__name__,
                )

    async def _reconcile_sent(
        self, delegator: ContextState, record: DelegationRecord
    ) -> None:
        drained = None
        if record.outcome is not None:
            metadata = await self._contexts.read_routing_metadata(
                record.receiver_context_id
            )
            if metadata.lifecycle is not ContextLifecycle.OPEN:
                drained = (
                    record.delegation_id,
                    record.outcome.terminal_message_id,
                    metadata.revision,
                )
                if drained in self._drained:
                    return
                if (
                    await self._contexts.read_work_end(
                        record.receiver_context_id, record.work_item_id
                    )
                    == record.outcome.terminal_message_id
                ):
                    self._drained.add(drained)
                    return
        receiver = await self._contexts.current(record.receiver_context_id)
        item = receiver.work.get(record.work_item_id)
        if item is None:
            if record.outcome is not None:
                return
            positioned = await self._contexts.get_message(
                delegator.record.context_id, record.delegation_id
            )
            if positioned is not None and isinstance(
                sent := positioned[2].data, DelegationSent
            ):
                await self._deliver_held(sent, positioned[2].meta.at)
            return
        ended = await self._settle(delegator, record, receiver, item)
        if not ended and drained is not None:
            self._drained.add(drained)
        open_revision = close_open_revision(receiver.record)
        if (
            receiver.record.lifecycle is ContextLifecycle.CLOSED
            and not item.phase.is_terminal
        ):
            await self._report_owner_lost(
                delegator.record.context_id,
                record,
                OWNER_CLOSED_REASON,
                episode=f"closed:{open_revision}",
                last_progress=item.progress,
            )
            return
        parent = record.parent
        if parent is None or item.phase.is_terminal:
            return
        own = delegator.work.get(parent.work_item_id)
        if (
            own is None
            or own.phase is not WorkPhase.CANCELLED
            or own.terminal_message_id is None
        ):
            return
        cancelled = await self._contexts.read_work_terminal(
            delegator.record.context_id,
            own.work_item_id,
            own.terminal_message_id,
            through=delegator.log_position,
        )
        if cancelled is None:
            raise ValueError("Cancelled WorkItem has no committed terminal projection")
        await self.request_cancel_held(
            delegator.record.context_id,
            record.receiver_context_id,
            record.work_item_id,
            intent=f"parent-cancelled:{own.terminal_message_id}",
            reason="The WorkItem this delegation was for was cancelled",
            occurred_at=cancelled.occurred_at,
        )

    async def _settle(
        self,
        delegator: ContextState,
        record: DelegationRecord,
        receiver: ContextState,
        item: WorkItemRecord,
    ) -> bool:
        """Record the next end the delegator has not seen; say whether there was one."""

        delegation = item.delegation
        if delegation is None or (
            delegation.delegation_id != record.delegation_id
            or delegation.delegator_context_id != delegator.record.context_id
            or delegation.request_message_id != record.request_message_id
            or record.receiver_context_id != receiver.record.context_id
            or item.work_item_id != record.work_item_id
        ):
            raise DelegationRefused("WorkItem delegation has another owner or request")
        after = LogPosition(0)
        if record.outcome is not None:
            delivered = await self._contexts.read_work_terminal(
                receiver.record.context_id,
                item.work_item_id,
                record.outcome.terminal_message_id,
                through=receiver.log_position,
            )
            if delivered is None:
                raise ValueError("Delegation outcome has no committed owner terminal")
            after = delivered.position
        terminal = await self._contexts.first_work_terminal_after(
            receiver.record.context_id,
            item.work_item_id,
            after=after,
            through=receiver.log_position,
        )
        if terminal is None:
            if item.phase.is_terminal and (
                record.outcome is None
                or record.outcome.phase is not item.phase
                or item.terminal_message_id
                not in {None, record.outcome.terminal_message_id}
            ):
                raise ValueError(
                    "Current delegated WorkItem has no committed owner terminal"
                )
            return False
        if (
            terminal.publication is not None
            and delegator.record.lifecycle is not ContextLifecycle.OPEN
        ):
            # A closed Agent takes no files; it hears this end when it reopens.
            return True
        # Each source settlement advances its ledger and schedules the next
        # reconciliation. Reopened items cannot skip an earlier terminal.
        outcome = DelegationOutcome(
            terminal_message_id=terminal.terminal_message_id,
            phase=terminal.phase,
            cancellation=terminal.cancellation,
            attachments=await self._take_files(
                delegator.record.context_id, record, receiver, terminal
            ),
        )
        at = terminal.occurred_at
        delegator_id = delegator.record.context_id
        command_id = CommandId(
            derive_intent_digest(
                "work.settle_delegation",
                str(record.delegation_id),
                str(outcome.terminal_message_id),
            )
        )
        await self._post_receipt(delegator, record, item, terminal, outcome.attachments)
        await self._commands.submit_held(
            delegator_id,
            Command(
                command_id=command_id,
                name=SETTLE_DELEGATION,
                data=SettleDelegation(
                    settled=DelegationSettled(
                        delegation_id=record.delegation_id,
                        receiver_context_id=record.receiver_context_id,
                        work_item_id=record.work_item_id,
                        outcome=outcome,
                    ),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=at,
                    source=_SOURCE,
                ),
            ),
            deadline=self._deadline(),
        )
        return True

    async def _report_unreadable_owner(
        self, delegator: ContextState, record: DelegationRecord, error: Exception
    ) -> None:
        """Tell the delegator an owner it waits for was deleted or is quarantined."""

        if record.outcome is not None:
            return
        if isinstance(error, ContextDeletedError):
            reason = _OWNER_DELETED_REASON
        elif (
            isinstance(error, ContextRuntimeUnavailableError)
            # Without a cause the owner may serve again at once.
            and error.cause is not None
            and error.context_id != delegator.record.context_id
        ):
            reason = error.agent_sentence
        else:
            return
        await self._report_owner_lost(
            delegator.record.context_id,
            record,
            reason,
            episode=None,
            last_progress=None,
        )

    async def _report_owner_lost(
        self,
        delegator_id: ContextId,
        record: DelegationRecord,
        reason: str,
        *,
        episode: str | None,
        last_progress: str | None,
    ) -> None:
        """Give the delegator one input per loss of an open delegation's owner.

        `episode` names one close of the owner. A deletion or a quarantine has
        none and is reported only when no loss of this delegation was. An idle
        delegator, or one just opened, holds only the ids and names of the
        inputs it read, so what an earlier loss said is read from its log.
        """

        delegator = await self._contexts.current(delegator_id)
        if delegator.record.lifecycle is not ContextLifecycle.OPEN:
            return
        command_id = CommandId(
            derive_intent_digest(
                "work.report_owner_lost",
                str(record.delegation_id),
                episode or "unreadable",
            )
        )
        message_id = derive_message_id(command_id, 0)
        if delegator.inbox.name_of(message_id) is not None or (
            episode is None and await self._was_told_of_a_loss(delegator, record)
        ):
            return
        try:
            await self._commands.submit_held(
                delegator_id,
                Command(
                    command_id=command_id,
                    name=REPORT_OWNER_LOST,
                    data=ReportOwnerLost(
                        lost=DelegationOwnerLost(
                            delegation_id=record.delegation_id,
                            receiver_context_id=record.receiver_context_id,
                            work_item_id=record.work_item_id,
                            reason=reason,
                            last_progress=last_progress,
                        ),
                        message_id=message_id,
                        occurred_at=OccurredAt(time()),
                        source=_SOURCE,
                    ),
                ),
                deadline=self._deadline(),
            )
        except ContextCommandRefused:
            logger.debug("Delegation {} loss was not recorded", record.delegation_id)

    async def _was_told_of_a_loss(
        self, delegator: ContextState, record: DelegationRecord
    ) -> bool:
        if record.delegation_id in self._loss_told:
            return True
        for input_id in delegator.inbox.ids_named(DELEGATION_OWNER_LOST):
            positioned = await self._contexts.get_message(
                delegator.record.context_id, input_id
            )
            if (
                positioned is not None
                and isinstance(lost := positioned[2].data, DelegationOwnerLost)
                and lost.delegation_id == record.delegation_id
            ):
                self._loss_told.add(record.delegation_id)
                return True
        return False

    async def _take_files(
        self,
        delegator_id: ContextId,
        record: DelegationRecord,
        receiver: ContextState,
        terminal: WorkTerminal,
    ) -> tuple[ResourceAttachment, ...]:
        """Register the files this end delivered among the delegator's own."""

        if terminal.publication is None:
            return ()
        source = self._resources(receiver.record.context_id)
        target = self._resources(delegator_id)
        attachments = []
        for ref in terminal.publication.refs:
            resource = work_results(receiver).resolve(ref).file.resource
            resource_id = await target.register(
                idempotency_key=IdempotencyKey(
                    derive_intent_digest(
                        "work.settle_delegation.file",
                        str(record.delegation_id),
                        str(terminal.terminal_message_id),
                        str(ref.version_id),
                    )
                ),
                data=source.read(resource.resource_id),
                media_type=source.resolve_record(resource.resource_id).media_type,
                occurred_at=terminal.occurred_at,
            )
            attachments.append(
                ResourceAttachment(resource_id=resource_id, name=resource.name)
            )
        return tuple(attachments)

    async def _post_receipt(
        self,
        personal: ContextState,
        record: DelegationRecord,
        item: WorkItemRecord,
        terminal: WorkTerminal,
        attachments: tuple[ResourceAttachment, ...],
    ) -> None:
        """Post what a delegation brought back under the person's request.

        The conversation already lists the task and its state there, so a
        completion that returned neither words nor files posts nothing.
        """

        personal_id = personal.record.context_id
        anchor = (
            None
            if record.anchor_message_id is None
            else message_by_id(personal.communication, record.anchor_message_id)
        )
        if (
            personal.record.layer is not AgentRole.PERSONAL
            or anchor is None
            or anchor.channel_id != operator_channel_id(personal_id)
        ):
            return
        command_id = CommandId(
            derive_intent_digest(
                "work.delegation_receipt",
                str(record.delegation_id),
                str(terminal.terminal_message_id),
            )
        )
        message_id = derive_message_id(command_id, 0)
        if personal.communication.stores_message(message_id):
            return
        at = terminal.occurred_at
        text = item.goal
        publication = terminal.publication
        if terminal.phase is WorkPhase.COMPLETED and publication is not None:
            text = publication.title or text
        elif terminal.phase is WorkPhase.CANCELLED:
            ended = (
                "abandoned"
                if terminal.cancellation is None
                else terminal.cancellation.value
            )
            text = f"{text} ({ended})"
            if terminal.cancellation_note:
                text = f"{text}: {terminal.cancellation_note}"
        if terminal.phase is WorkPhase.COMPLETED:
            said = None if terminal.returned is None else terminal.returned.value
            if isinstance(said, str) and said.strip():
                text = said
            elif not attachments:
                return
        await self._commands.submit_held(
            personal_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=operator_channel_id(personal_id),
                    sender_endpoint_id=context_endpoint_id(personal_id),
                    content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
                    attachments=attachments,
                    message_id=message_id,
                    occurred_at=at,
                    reply_to=anchor.message_id,
                    origin=None,
                ),
            ),
            deadline=self._deadline(),
        )

    # -- layer 1: routing between Agents ----------------------------------

    def _route_of(
        self, personal: ContextState, posted: PostedCommunicationMessage
    ) -> DelegationRecord | None:
        """The one delegation a reply chain reaches, if exactly one."""

        seen: set[MessageId] = set()
        cursor = posted.reply_to
        while cursor is not None and cursor not in seen:
            seen.add(cursor)
            anchored = [
                record
                for record in personal.delegations
                if record.anchor_message_id == cursor
            ]
            if anchored:
                return anchored[0] if len(anchored) == 1 else None
            parent = message_by_id(personal.communication, cursor)
            cursor = None if parent is None else parent.reply_to
        return None

    async def route_inputs_held(self, personal: ContextState) -> None:
        """Route the person's replies under delegated requests to their owners."""

        personal_id = personal.record.context_id
        if personal.record.layer is not AgentRole.PERSONAL or not personal.delegations:
            return
        operator = operator_channel_id(personal_id)
        person = dashboard_endpoint_id(personal_id)
        for pending in personal.inbox.entries:
            if pending.channel_id != operator or not pending.unowned:
                continue
            posted = personal.communication.posted_message(pending.source_message_id)
            if posted.sender_endpoint_id != person or posted.reply_to is None:
                continue
            record = self._route_of(personal, posted)
            if record is None:
                continue
            refused = await self._deliver_routed(personal, pending, posted, record)
            command_id = CommandId(
                derive_intent_digest(
                    "context.route_input", str(personal_id), str(pending.message_id)
                )
            )
            try:
                await self._commands.submit_held(
                    personal_id,
                    Command(
                        command_id=command_id,
                        name=ROUTE_INPUT,
                        data=RouteInput(
                            routed=InputRouted(
                                input_message_id=pending.source_message_id,
                                target_context_id=record.receiver_context_id,
                                basis=DeliveryBasis.REPLY_CHAIN,
                                delegation_id=record.delegation_id,
                                refused=refused,
                            ),
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=posted.occurred_at,
                            source=_SOURCE,
                        ),
                    ),
                    deadline=self._deadline(),
                )
            except ContextCommandRefused:
                logger.debug("Input {} was taken before routing", pending.message_id)
            personal = await self._contexts.current(personal_id)

    async def _deliver_routed(
        self,
        personal: ContextState,
        pending: InboxEntry,
        posted: PostedCommunicationMessage,
        record: DelegationRecord,
    ) -> str | None:
        """Deliver one routed message; return why it could not be, if it could not."""

        personal_id = personal.record.context_id
        receiver_id = record.receiver_context_id
        try:
            await self._configurations.require_context_access_held(receiver_id)
            receiver = await self._contexts.current(receiver_id)
        except (ContextAccessDenied, ContextNotFoundError):
            return "The Agent that owns this request is no longer reachable"
        except ContextDeletedError:
            return "The Agent that owns this request was deleted"
        except ContextRuntimeUnavailableError:
            return "The Agent that owns this request is unavailable"
        if receiver.record.lifecycle is not ContextLifecycle.OPEN:
            return "The Agent that owns this request is closed"
        item = receiver.work.get(record.work_item_id)
        if item is None or item.delegation is None:
            return "The delegated WorkItem this request names is gone"
        channel_id, _sender = delegation_channel(receiver_id, personal_id)
        if not receiver.communication.is_member(
            channel_id, context_endpoint_id(receiver_id)
        ):
            return "The Agent that owns this request no longer shares its channel"
        if receiver.inbox.received_from(personal_id, posted.message_id):
            return None
        positioned = await self._contexts.get_message(personal_id, posted.message_id)
        if positioned is None or positioned[2].meta.name != MESSAGE_POSTED:
            return "The message to route is not in Personal's log"
        _, version, source_message = positioned
        members = tuple(
            member.endpoint_id
            for member in receiver.communication.memberships
            if member.channel_id == channel_id
        )
        endpoints = (
            *(receiver.communication.endpoint(member).endpoint for member in members),
            personal.communication.endpoint(posted.sender_endpoint_id).endpoint,
        )
        command_id = CommandId(
            derive_intent_digest(
                "context.message_routed",
                str(personal_id),
                str(posted.message_id),
                str(receiver_id),
            )
        )
        attachments = await self._copy_attachments(
            posted, personal_id, receiver_id, command_id, posted.occurred_at
        )
        await self._commands.submit_held(
            receiver_id,
            Command(
                command_id=command_id,
                name=RECEIVE_CONTEXT_MESSAGE,
                data=ReceiveContextMessage(
                    payload=ContextMessageReceived(
                        context_id=receiver_id,
                        source_context_id=personal_id,
                        source_message_id=posted.message_id,
                        source_frame=RunInboxFrame(
                            message_id=posted.message_id,
                            schema_version=version,
                            meta=source_message.meta,
                            payload=source_message.data.model_dump(mode="json"),
                        ),
                        channel=receiver.communication.channel(channel_id).definition,
                        endpoints=endpoints,
                        members=members,
                        attachments=attachments,
                        routing=DeliveryRouting(
                            source_context_id=personal_id,
                            source_message_id=posted.message_id,
                            target_context_id=receiver_id,
                            basis=DeliveryBasis.REPLY_CHAIN,
                            delegation_id=record.delegation_id,
                            reply_to=item.delegation.request_message_id,
                        ),
                    ),
                    # The receipt takes the routed message's own id, so the
                    # receiver's reply to it names a message of its own log.
                    message_id=posted.message_id,
                    occurred_at=posted.occurred_at,
                    source=_SOURCE,
                ),
            ),
            deadline=self._deadline(),
        )
        return None

    async def _copy_attachments(
        self,
        posted: PostedCommunicationMessage,
        source_id: ContextId,
        target_id: ContextId,
        command_id: CommandId,
        occurred_at: OccurredAt,
    ) -> tuple[ResourceAttachment, ...]:
        attachments = []
        for attachment in posted.attachments:
            source = self._resources(source_id)
            stored = source.resolve_record(attachment.resource_id)
            resource_id = await self._resources(target_id).register(
                idempotency_key=IdempotencyKey(
                    derive_intent_digest(
                        "context.routed.file",
                        str(command_id),
                        str(attachment.resource_id),
                    )
                ),
                data=source.read(attachment.resource_id),
                media_type=stored.media_type,
                occurred_at=occurred_at,
            )
            attachments.append(
                ResourceAttachment(resource_id=resource_id, name=attachment.name)
            )
        return tuple(attachments)

    # -- layer 2: a message-source subscription claims its message --------

    async def claim_for_subscriptions_held(self, state: ContextState) -> None:
        context_id = state.record.context_id
        subscriptions = tuple(
            record
            for record in state.events.subscriptions
            if isinstance(record.subscription.source, MessageEventSource)
            and record.status is EventSubscriptionStatus.ACTIVE
            and record.subscription.origin is EventSubscriptionOrigin.AGENT
            and record.subscription.owner_context_id == context_id
        )
        if not subscriptions or state.record.paused:
            return
        own = context_endpoint_id(context_id)
        for pending in state.inbox.entries:
            if pending.channel_id is None or not pending.unowned:
                continue
            posted = state.communication.posted_message(pending.source_message_id)
            if posted.sender_endpoint_id == own:
                continue
            value = MessageEventValue(
                id=posted.message_id,
                channel=str(posted.channel_id),
                sender=str(posted.sender_endpoint_id),
                reply_to=posted.reply_to,
                text=posted.content.text
                if isinstance(posted.content, TextMessageContent)
                else "",
                attachments=tuple(item.name for item in posted.attachments),
                occurred_at=posted.occurred_at,
            )
            claimant = next(
                (
                    record
                    for record in subscriptions
                    if isinstance(
                        source := record.subscription.source, MessageEventSource
                    )
                    and source.matches(
                        channel=value.channel,
                        sender=value.sender,
                        reply_to=value.reply_to,
                    )
                ),
                None,
            )
            if claimant is None:
                continue
            subscription_id = claimant.subscription.subscription_id
            command_id = CommandId(
                derive_intent_digest(
                    "events.claim_message",
                    str(pending.message_id),
                    str(subscription_id),
                )
            )
            try:
                await self._commands.submit_held(
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CLAIM_MESSAGE_FOR_SUBSCRIPTION,
                        data=ClaimMessageForSubscription(
                            subscription_id=subscription_id,
                            input_message_id=pending.message_id,
                            value=value,
                            event_message_id=derive_message_id(command_id, 0),
                            occurred_at=posted.occurred_at,
                            source=_SOURCE,
                        ),
                    ),
                    deadline=self._deadline(),
                )
            except ContextCommandRefused:
                logger.debug(
                    "Input {} was taken before its subscription", pending.message_id
                )


__all__ = [
    "OWNER_CLOSED_REASON",
    "Attach",
    "ContextDelegations",
    "DelegationRefused",
    "delegation_result",
    "idle_work_reminder",
    "operator_delegation",
    "terminal_result",
]
