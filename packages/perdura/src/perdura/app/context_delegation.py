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
from dataclasses import dataclass
from functools import partial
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
    EventSourceKind,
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
    ContextCommandAdmission,
)
from perdura.app.context_runtime_queries import ContextQuestions, ContextRuntimeQueries
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.channel_rows import (
    channel_members,
    endpoint_row,
    message_row,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_LOST,
    RECEIVE_DELEGATION,
    RECORD_DELEGATION,
    REMIND_IDLE_WORK,
    REPORT_OWNER_LOST,
    REPORT_OWNER_STOPPED,
    REQUEST_WORK_CANCEL,
    SETTLE_DELEGATION,
    DelegationOwnerLost,
    DelegationOwnerStopped,
    DelegationSent,
    DelegationSettled,
    ReceiveDelegation,
    RecordDelegation,
    RemindIdleWork,
    ReportOwnerLost,
    ReportOwnerStopped,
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
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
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
from perdura.kernel.context.rows import (
    CHANNEL,
    DELEGATION,
    INPUT,
    MESSAGE,
    SUBSCRIPTION,
    WORK_ITEM,
)
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkParentRef,
    WorkPhase,
)
from perdura.kernel.context.work.result_rows import result_version
from perdura.kernel.context.work.returns import require_return_schema
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.next_inference import StoppedAgent, stopped_agent
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SubscriptionId,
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


def _receive_command(sent: DelegationSent, at: OccurredAt) -> Command:
    command_id = CommandId(
        derive_intent_digest("work.receive_delegation", str(sent.delegation_id))
    )
    return Command(
        command_id=command_id,
        name=RECEIVE_DELEGATION,
        data=ReceiveDelegation.of_sent(
            sent,
            created_message_id=derive_message_id(command_id, 0),
            started_message_id=derive_message_id(command_id, 1),
            occurred_at=at,
        ),
    )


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


@dataclass(frozen=True)
class _Owner:
    """An Agent that owns delegated WorkItems, with those items, at one position."""

    context: ContextMetadata
    position: LogPosition
    items: dict[WorkItemId, WorkItemRecord]
    # Set when it stopped and left at least one of these items open.
    stopped: StoppedAgent | None


def _owner(
    rows: ContextRows,
    *,
    item_ids: frozenset[WorkItemId],
    definitions: EffectiveMessageDefinitionRegistry,
) -> _Owner:
    held = (rows.get(WORK_ITEM, str(item_id)) for item_id in item_ids)
    items = {item.work_item_id: item for item in held if item is not None}
    return _Owner(
        context=rows.context,
        position=rows.position,
        items=items,
        stopped=None
        if all(item.phase.is_terminal for item in items.values())
        else stopped_agent(rows, definitions),
    )


def _knows_the_end(record: DelegationRecord, item: WorkItemRecord) -> bool:
    """Whether the delegator recorded how the item ended last."""

    return (
        record.outcome is not None
        and item.phase.is_terminal
        and item.terminal_message_id == record.outcome.terminal_message_id
    )


@dataclass(frozen=True)
class _Reply:
    """A message of the person under a request that another Agent works on."""

    pending: InboxEntry
    posted: PostedCommunicationMessage
    sender: CommunicationEndpoint
    record: DelegationRecord


def _replies_to_route(rows: ContextRows) -> tuple[_Reply, ...]:
    context_id = rows.context.context_id
    if rows.context.layer is not AgentRole.PERSONAL:
        return ()
    operator = operator_channel_id(context_id)
    person = dashboard_endpoint_id(context_id)
    replies = [
        (entry, posted)
        for entry in rows.where(INPUT, "unclaimed", "1")
        if entry.channel_id == operator
        and (posted := message_row(rows, entry.source_message_id)).sender_endpoint_id
        == person
        and posted.reply_to is not None
    ]
    if not replies:
        return ()
    anchored: dict[MessageId, list[DelegationRecord]] = {}
    for record in rows.all(DELEGATION):
        if record.anchor_message_id is not None:
            anchored.setdefault(record.anchor_message_id, []).append(record)
    return tuple(
        _Reply(entry, posted, endpoint_row(rows, person).endpoint, record)
        for entry, posted in replies
        if (record := _route_of(rows, posted, anchored)) is not None
    )


def _route_of(
    rows: ContextRows,
    posted: PostedCommunicationMessage,
    anchored: dict[MessageId, list[DelegationRecord]],
) -> DelegationRecord | None:
    """The one delegation a reply chain reaches, if exactly one."""

    seen: set[MessageId] = set()
    cursor = posted.reply_to
    while cursor is not None and cursor not in seen:
        seen.add(cursor)
        if (records := anchored.get(cursor)) is not None:
            return records[0] if len(records) == 1 else None
        parent = rows.get(MESSAGE, str(cursor))
        cursor = None if parent is None else parent.reply_to
    return None


def _messages_for_subscriptions(
    rows: ContextRows,
) -> tuple[tuple[InboxEntry, MessageEventValue, SubscriptionId], ...]:
    """Each waiting message that a subscription of the Agent takes."""

    context_id = rows.context.context_id
    subscriptions = [
        (record.subscription.subscription_id, source)
        for record in rows.where(SUBSCRIPTION, "source", EventSourceKind.MESSAGE.value)
        if isinstance(source := record.subscription.source, MessageEventSource)
        and record.status is EventSubscriptionStatus.ACTIVE
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
        and record.subscription.owner_context_id == context_id
    ]
    if not subscriptions or rows.context.paused:
        return ()
    taken = []
    for entry in rows.where(INPUT, "unclaimed", "1"):
        if entry.channel_id is None:
            continue
        posted = message_row(rows, entry.source_message_id)
        if posted.sender_endpoint_id == context_endpoint_id(context_id):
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
                subscription_id
                for subscription_id, source in subscriptions
                if source.matches(
                    channel=value.channel, sender=value.sender, reply_to=value.reply_to
                )
            ),
            None,
        )
        if claimant is not None:
            taken.append((entry, value, claimant))
    return tuple(taken)


class ContextDelegationActorPort(ContextQuestions, Protocol):
    def require_available(self, context_id: ContextId) -> None: ...

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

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
        definitions: Callable[[ContextId], EffectiveMessageDefinitionRegistry],
    ) -> None:
        self._contexts = contexts
        self._definitions = definitions
        self._commands = commands
        self._configurations = configurations
        self._deadline = deadline
        self._resources = resources
        # Settled delegations of an owner that is not open with no later end to
        # record: such an owner commits none until its metadata changes.
        self._drained: set[tuple[MessageId, MessageId, int]] = set()

    # -- delegation -------------------------------------------------------

    async def delegate_held(
        self,
        delegator: ContextNow,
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
            receiver = await self._contexts.now(request.context_id)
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
            parent_id = str(request.parent.work_item_id)
            own = await self._contexts.read(
                delegator_id, lambda rows: rows.get(WORK_ITEM, parent_id)
            )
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
        # What the receiver cannot work on is refused before either side has it.
        await self._commands.require_workable_held(
            request.context_id, _receive_command(sent, occurred_at)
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
        item = await self._item(request.context_id, sent.work_item_id)
        if item is None:
            raise LookupError("The delegated WorkItem was not received")
        return item

    async def _item(
        self, owner_id: ContextId, work_item_id: WorkItemId
    ) -> WorkItemRecord | None:
        return await self._contexts.read(
            owner_id, lambda rows: rows.get(WORK_ITEM, str(work_item_id))
        )

    async def _deliver_held(self, sent: DelegationSent, at: OccurredAt) -> None:
        if await self._item(sent.receiver_context_id, sent.work_item_id) is not None:
            return
        await self._commands.submit_held(
            sent.receiver_context_id,
            _receive_command(sent, at),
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

        item = await self._item(receiver_id, work_item_id)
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
        return await self._item(receiver_id, work_item_id) or item

    # -- reconciliation on every advance ----------------------------------

    async def remind_held(self, reminder: WorkIdleReminded, at: OccurredAt) -> None:
        """Remind an Agent, once per Inference that ended, of its open work."""

        command_id = CommandId(
            derive_intent_digest(
                "work.remind_idle",
                str(reminder.context_id),
                str(reminder.after_inference_id),
            )
        )
        await self._commands.submit_held(
            reminder.context_id,
            Command(
                command_id=command_id,
                name=REMIND_IDLE_WORK,
                data=RemindIdleWork(
                    reminder=reminder,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=at,
                    source=_SOURCE,
                ),
            ),
            deadline=self._deadline(),
        )

    async def reconcile_held(self, context_id: ContextId) -> None:
        """Bring every delegation this Context takes part in up to date."""

        definitions = self._definitions(context_id)
        sent, received = await self._contexts.read(
            context_id,
            lambda rows: (
                rows.all(DELEGATION),
                _owner(
                    rows,
                    item_ids=frozenset(
                        item.work_item_id
                        for item in rows.all(WORK_ITEM)
                        if item.delegation is not None
                        and item.delegation.delegator_context_id is not None
                    ),
                    definitions=definitions,
                ),
            ),
        )
        by_owner: dict[ContextId, list[DelegationRecord]] = {}
        for record in sent:
            by_owner.setdefault(record.receiver_context_id, []).append(record)
        for owner_id, records in by_owner.items():
            await self._reconcile_sent(context_id, owner_id, tuple(records))
        by_delegator: dict[ContextId, list[tuple[MessageId, WorkItemRecord]]] = {}
        for item in received.items.values():
            delegation = item.delegation
            if (
                delegation is not None
                and (delegator := delegation.delegator_context_id) is not None
            ):
                by_delegator.setdefault(delegator, []).append(
                    (delegation.delegation_id, item)
                )
        for delegator_id, items in by_delegator.items():
            await self._deliver_ends(delegator_id, received, tuple(items))

    async def _deliver_ends(
        self,
        delegator_id: ContextId,
        owner: _Owner,
        items: tuple[tuple[MessageId, WorkItemRecord], ...],
    ) -> None:
        """Tell a delegator each end of its work that it has not recorded."""

        try:
            records = await self._contexts.read(
                delegator_id,
                lambda rows: [rows.get(DELEGATION, str(key)) for key, _ in items],
            )
        except _COUNTERPART_UNAVAILABLE as error:
            logger.debug("Results wait: {}", type(error).__name__)
            return
        for record, (delegation_id, item) in zip(records, items, strict=True):
            if record is None or _knows_the_end(record, item):
                continue
            try:
                if not await self._settle(delegator_id, record, owner, item):
                    await self._report_owner_stopped(delegator_id, record, owner, item)
            except _COUNTERPART_UNAVAILABLE as error:
                logger.debug(
                    "Delegation {} result is not delivered now: {}",
                    delegation_id,
                    type(error).__name__,
                )

    async def _reconcile_sent(
        self,
        delegator_id: ContextId,
        owner_id: ContextId,
        records: tuple[DelegationRecord, ...],
    ) -> None:
        """Bring what one Agent was asked to do up to date."""

        item_ids = frozenset(record.work_item_id for record in records)
        owner: _Owner | None = None
        failure: Exception | None = None
        try:
            owner = await self._contexts.read(
                owner_id,
                partial(
                    _owner,
                    item_ids=item_ids,
                    definitions=self._definitions(owner_id),
                ),
            )
            if any(record.outcome is None for record in records):
                # An owner that failed never ends the item; its rows would not
                # say so.
                self._contexts.require_available(owner_id)
        except _COUNTERPART_UNAVAILABLE as error:
            failure = error
        for record in records:
            try:
                if owner is None or (failure is not None and record.outcome is None):
                    if failure is not None:
                        raise failure
                    continue
                await self._reconcile_one(delegator_id, record, owner)
            except _COUNTERPART_UNAVAILABLE as error:
                logger.debug(
                    "Delegation {} is not reconciled now: {}",
                    record.delegation_id,
                    type(error).__name__,
                )
                await self._report_unreadable_owner(delegator_id, record, error)

    async def _reconcile_one(
        self, delegator_id: ContextId, record: DelegationRecord, owner: _Owner
    ) -> None:
        item = owner.items.get(record.work_item_id)
        if item is None:
            if record.outcome is not None:
                return
            positioned = await self._contexts.get_message(
                delegator_id, record.delegation_id
            )
            if positioned is not None and isinstance(
                sent := positioned[2].data, DelegationSent
            ):
                await self._deliver_held(sent, positioned[2].meta.at)
            return
        if _knows_the_end(record, item):
            return
        drained = None
        if (
            record.outcome is not None
            and owner.context.lifecycle is not ContextLifecycle.OPEN
        ):
            drained = (
                record.delegation_id,
                record.outcome.terminal_message_id,
                owner.context.revision,
            )
            if drained in self._drained:
                return
        ended = await self._settle(delegator_id, record, owner, item)
        if not ended and drained is not None:
            self._drained.add(drained)
        if (
            owner.context.lifecycle is ContextLifecycle.CLOSED
            and not item.phase.is_terminal
        ):
            await self._report_owner_lost(
                delegator_id,
                record,
                OWNER_CLOSED_REASON,
                episode=f"closed:{close_open_revision(owner.context)}",
                last_progress=item.progress,
            )
            return
        if not ended:
            await self._report_owner_stopped(delegator_id, record, owner, item)
        parent = record.parent
        if parent is None or item.phase.is_terminal:
            return
        position, own = await self._contexts.read(
            delegator_id,
            lambda rows: (
                rows.position,
                rows.get(WORK_ITEM, str(parent.work_item_id)),
            ),
        )
        if (
            own is None
            or own.phase is not WorkPhase.CANCELLED
            or own.terminal_message_id is None
        ):
            return
        cancelled = await self._contexts.read_work_terminal(
            delegator_id,
            own.work_item_id,
            own.terminal_message_id,
            through=position,
        )
        if cancelled is None:
            raise ValueError("Cancelled WorkItem has no committed terminal projection")
        await self.request_cancel_held(
            delegator_id,
            record.receiver_context_id,
            record.work_item_id,
            intent=f"parent-cancelled:{own.terminal_message_id}",
            reason="The WorkItem this delegation was for was cancelled",
            occurred_at=cancelled.occurred_at,
        )

    async def _settle(
        self,
        delegator_id: ContextId,
        record: DelegationRecord,
        owner: _Owner,
        item: WorkItemRecord,
    ) -> bool:
        """Record the next end the delegator has not seen; say whether there was one."""

        delegation = item.delegation
        if delegation is None or (
            delegation.delegation_id != record.delegation_id
            or delegation.delegator_context_id != delegator_id
            or delegation.request_message_id != record.request_message_id
            or record.receiver_context_id != owner.context.context_id
            or item.work_item_id != record.work_item_id
        ):
            raise DelegationRefused("WorkItem delegation has another owner or request")
        after = LogPosition(0)
        if record.outcome is not None:
            delivered = await self._contexts.read_work_terminal(
                record.receiver_context_id,
                item.work_item_id,
                record.outcome.terminal_message_id,
                through=owner.position,
            )
            if delivered is None:
                raise ValueError("Delegation outcome has no committed owner terminal")
            after = delivered.position
        terminal = await self._contexts.first_work_terminal_after(
            record.receiver_context_id,
            item.work_item_id,
            after=after,
            through=owner.position,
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
        if terminal.publication is not None:
            lifecycle = await self._contexts.read(
                delegator_id, lambda rows: rows.context.lifecycle
            )
            if lifecycle is not ContextLifecycle.OPEN:
                # A closed Agent takes no files; it hears this end when it reopens.
                return True
        # Each source settlement advances its ledger and schedules the next
        # reconciliation. Reopened items cannot skip an earlier terminal.
        outcome = DelegationOutcome(
            terminal_message_id=terminal.terminal_message_id,
            phase=terminal.phase,
            cancellation=terminal.cancellation,
            attachments=await self._take_files(delegator_id, record, terminal),
        )
        at = terminal.occurred_at
        command_id = CommandId(
            derive_intent_digest(
                "work.settle_delegation",
                str(record.delegation_id),
                str(outcome.terminal_message_id),
            )
        )
        await self._post_receipt(
            delegator_id, record, item, terminal, outcome.attachments
        )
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

    async def _report_owner_stopped(
        self,
        delegator_id: ContextId,
        record: DelegationRecord,
        owner: _Owner,
        item: WorkItemRecord,
    ) -> None:
        """Tell the delegator, once per stop, that its work is open and at rest.

        An item that waits for something its owner declared is not at rest.
        """

        stop = owner.stopped
        if stop is None or item.phase.is_terminal or item.waiting_for is not None:
            return
        command_id = CommandId(
            derive_intent_digest(
                "work.report_owner_stopped",
                str(record.delegation_id),
                str(stop.after_inference_id),
            )
        )
        message_id = derive_message_id(command_id, 0)
        if await self._contexts.read(
            delegator_id,
            lambda rows: (
                rows.context.lifecycle is not ContextLifecycle.OPEN
                or rows.get(INPUT, str(message_id)) is not None
            ),
        ):
            return
        reply = stop.reply
        await self._commands.submit_held(
            delegator_id,
            Command(
                command_id=command_id,
                name=REPORT_OWNER_STOPPED,
                data=ReportOwnerStopped(
                    stopped=DelegationOwnerStopped(
                        delegation_id=record.delegation_id,
                        receiver_context_id=record.receiver_context_id,
                        work_item_id=record.work_item_id,
                        phase=item.phase,
                        after_inference_id=stop.after_inference_id,
                        # What it said before it got this work is about other work.
                        last_reply=None
                        if reply is None or reply.at < record.sent_at
                        else reply.text,
                    ),
                    message_id=message_id,
                    occurred_at=stop.at,
                    source=_SOURCE,
                ),
            ),
            deadline=self._deadline(),
        )

    async def _report_unreadable_owner(
        self, delegator_id: ContextId, record: DelegationRecord, error: Exception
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
            and error.context_id != delegator_id
        ):
            reason = error.agent_sentence
        else:
            return
        await self._report_owner_lost(
            delegator_id,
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
        none and is reported only when no loss of this delegation was.
        """

        command_id = CommandId(
            derive_intent_digest(
                "work.report_owner_lost",
                str(record.delegation_id),
                episode or "unreadable",
            )
        )
        message_id = derive_message_id(command_id, 0)

        def is_told(rows: ContextRows) -> bool:
            return (
                rows.context.lifecycle is not ContextLifecycle.OPEN
                or rows.get(INPUT, str(message_id)) is not None
                or (
                    episode is None
                    and any(
                        DelegationOwnerLost.model_validate(entry.body).delegation_id
                        == record.delegation_id
                        for entry in rows.where(
                            INPUT, "name", str(DELEGATION_OWNER_LOST)
                        )
                    )
                )
            )

        if await self._contexts.read(delegator_id, is_told):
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

    async def _take_files(
        self,
        delegator_id: ContextId,
        record: DelegationRecord,
        terminal: WorkTerminal,
    ) -> tuple[ResourceAttachment, ...]:
        """Register the files this end delivered among the delegator's own."""

        publication = terminal.publication
        if publication is None:
            return ()
        source = self._resources(record.receiver_context_id)
        target = self._resources(delegator_id)
        versions = await self._contexts.read(
            record.receiver_context_id,
            lambda rows: [
                (ref, result_version(rows, ref.version_id)) for ref in publication.refs
            ],
        )
        attachments = []
        for ref, version in versions:
            if version is None:
                raise ValueError("A published result has no recorded version")
            resource = version.version.file.resource
            stored = await source.resolve_record(resource.resource_id)
            resource_id = await target.register(
                idempotency_key=IdempotencyKey(
                    derive_intent_digest(
                        "work.settle_delegation.file",
                        str(record.delegation_id),
                        str(terminal.terminal_message_id),
                        str(ref.version_id),
                    )
                ),
                data=source.content(stored),
                media_type=stored.media_type,
                occurred_at=terminal.occurred_at,
            )
            attachments.append(
                ResourceAttachment(resource_id=resource_id, name=resource.name)
            )
        return tuple(attachments)

    async def _post_receipt(
        self,
        personal_id: ContextId,
        record: DelegationRecord,
        item: WorkItemRecord,
        terminal: WorkTerminal,
        attachments: tuple[ResourceAttachment, ...],
    ) -> None:
        """Post what a delegation brought back under the person's request.

        The conversation already lists the task and its state there, so a
        completion that returned neither words nor files posts nothing.
        """

        command_id = CommandId(
            derive_intent_digest(
                "work.delegation_receipt",
                str(record.delegation_id),
                str(terminal.terminal_message_id),
            )
        )
        message_id = derive_message_id(command_id, 0)
        layer, anchor, posted = await self._contexts.read(
            personal_id,
            lambda rows: (
                rows.context.layer,
                rows.get(MESSAGE, str(record.anchor_message_id)),
                rows.get(MESSAGE, str(message_id)),
            ),
        )
        if (
            layer is not AgentRole.PERSONAL
            or anchor is None
            or anchor.channel_id != operator_channel_id(personal_id)
            or posted is not None
        ):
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

    async def route_inputs_held(self, personal_id: ContextId) -> None:
        """Route the person's replies under delegated requests to their owners."""

        for reply in await self._contexts.read(personal_id, _replies_to_route):
            refused = await self._deliver_routed(personal_id, reply)
            command_id = CommandId(
                derive_intent_digest(
                    "context.route_input",
                    str(personal_id),
                    str(reply.pending.message_id),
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
                                input_message_id=reply.pending.source_message_id,
                                target_context_id=reply.record.receiver_context_id,
                                basis=DeliveryBasis.REPLY_CHAIN,
                                delegation_id=reply.record.delegation_id,
                                refused=refused,
                            ),
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=reply.posted.occurred_at,
                            source=_SOURCE,
                        ),
                    ),
                    deadline=self._deadline(),
                )
            except ContextCommandRefused:
                logger.debug(
                    "Input {} was taken before routing", reply.pending.message_id
                )

    async def _deliver_routed(
        self, personal_id: ContextId, reply: _Reply
    ) -> str | None:
        """Deliver one routed message; return why it could not be, if it could not."""

        posted, record = reply.posted, reply.record
        receiver_id = record.receiver_context_id
        channel_id, _sender = delegation_channel(receiver_id, personal_id)
        try:
            await self._configurations.require_context_access_held(receiver_id)
            self._contexts.require_available(receiver_id)
            receiver, item, received, channel, members = await self._contexts.read(
                receiver_id,
                lambda rows: (
                    rows.context,
                    rows.get(WORK_ITEM, str(record.work_item_id)),
                    any(
                        entry.source_context_id == personal_id
                        for entry in rows.where(INPUT, "source", str(posted.message_id))
                    ),
                    rows.get(CHANNEL, str(channel_id)),
                    channel_members(rows, channel_id),
                ),
            )
        except (ContextAccessDenied, ContextNotFoundError):
            return "The Agent that owns this request is no longer reachable"
        except ContextDeletedError:
            return "The Agent that owns this request was deleted"
        except ContextRuntimeUnavailableError:
            return "The Agent that owns this request is unavailable"
        if receiver.lifecycle is not ContextLifecycle.OPEN:
            return "The Agent that owns this request is closed"
        if item is None or item.delegation is None:
            return "The delegated WorkItem this request names is gone"
        if channel is None or all(
            member.endpoint_id != context_endpoint_id(receiver_id) for member in members
        ):
            return "The Agent that owns this request no longer shares its channel"
        if received:
            return None
        positioned = await self._contexts.get_message(personal_id, posted.message_id)
        if positioned is None or positioned[2].meta.name != MESSAGE_POSTED:
            return "The message to route is not in Personal's log"
        _, version, source_message = positioned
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
                        channel=channel.definition,
                        endpoints=(*members, reply.sender),
                        members=tuple(member.endpoint_id for member in members),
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
            stored = await source.resolve_record(attachment.resource_id)
            resource_id = await self._resources(target_id).register(
                idempotency_key=IdempotencyKey(
                    derive_intent_digest(
                        "context.routed.file",
                        str(command_id),
                        str(attachment.resource_id),
                    )
                ),
                data=source.content(stored),
                media_type=stored.media_type,
                occurred_at=occurred_at,
            )
            attachments.append(
                ResourceAttachment(resource_id=resource_id, name=attachment.name)
            )
        return tuple(attachments)

    # -- layer 2: a message-source subscription claims its message --------

    async def claim_for_subscriptions_held(self, context_id: ContextId) -> None:
        for pending, value, subscription_id in await self._contexts.read(
            context_id, _messages_for_subscriptions
        ):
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
                            occurred_at=value.occurred_at,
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
    "operator_delegation",
    "terminal_result",
]
