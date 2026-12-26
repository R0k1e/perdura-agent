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
from perdura.app.message_copies import ROUTED_FILE, copy_files, receive_copy
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.channel_rows import (
    channel_members,
    endpoint_row,
    message_row,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    new_post,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.shared_channels import is_a_copy
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_LOST,
    RECORD_DELEGATION,
    REMIND_IDLE_WORK,
    REPORT_OWNER_LOST,
    REPORT_OWNER_STOPPED,
    REQUEST_WORK_CANCEL,
    SETTLE_DELEGATION,
    DelegationKey,
    DelegationOwnerLost,
    DelegationOwnerStopped,
    DelegationSettled,
    RecordDelegation,
    RemindIdleWork,
    ReportOwnerLost,
    ReportOwnerStopped,
    RequestWorkCancel,
    SettleDelegation,
    WorkCancelRequested,
    WorkIdleReminded,
    delegation_channel,
    receive_command,
)
from perdura.kernel.context.delegation_records import (
    Delegation,
    DelegationOutcome,
)
from perdura.kernel.context.events.subscription_reads import sound_subscriptions
from perdura.kernel.context.lifecycle_commands import close_open_revision
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows, StandingQuestion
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
    INFERENCE,
    INPUT,
    MESSAGE,
    WORK_ITEM,
)
from perdura.kernel.context.work.end_rows import next_end, read_end
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkParentRef,
    WorkPhase,
)
from perdura.kernel.context.work.result_rows import result_version
from perdura.kernel.context.work.returns import require_return_schema
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.next_inference import StoppedAgent, left_open, stopped_agent
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, StoredKind
from perdura.kernel.run.failure import RunFailure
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
from pydantic import BaseModel

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-delegation"),
)

OWNER_CLOSED_REASON = (
    "The Agent that owns this WorkItem was closed before ending it. The WorkItem "
    "is still open: reopen() the Agent to let it go on."
)
_OWNER_FAILED_REASON = (
    "The Agent that owns this WorkItem failed and left it open. Nothing it "
    "started will end the WorkItem: send() it what it needs to go on, or cancel "
    "the WorkItem. Its failure: "
)
_OWNER_DELETED_REASON = (
    "The Agent that owns this WorkItem was deleted, and no end of the WorkItem "
    "arrived; none will."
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


def owner_failed_reason(failure: RunFailure) -> str:
    """What code that awaits delegated work reads when its owner cannot go on."""

    return _OWNER_FAILED_REASON + failure.agent_sentence


Attach = Callable[[CommandId, OccurredAt], Awaitable[tuple[ResourceAttachment, ...]]]


class DelegationRefused(PermissionError):
    """A delegation the caller may not make; nothing was delegated."""


def operator_delegation(
    receiver_id: ContextId,
    *,
    task: str,
    done_when: tuple[str, ...] | None,
    returns: JsonObject | None,
    inputs: JsonObject | None,
    idempotency_key: IdempotencyKey,
    occurred_at: OccurredAt,
) -> Delegation:
    """One task an operator gave to a Context.

    The same key names the same WorkItem, so a retried request repeats
    nothing.
    """

    if returns is not None:
        require_return_schema(returns)
    key = DelegationKey(
        derive_intent_digest(
            "work.delegate.operator", str(receiver_id), str(idempotency_key)
        )
    )
    return Delegation(
        delegation_id=key.delegation_id,
        receiver_context_id=receiver_id,
        work_item_id=key.work_item_id,
        request_message_id=key.request_message_id,
        task=task,
        done_when=done_when,
        returns=returns,
        inputs=inputs,
        sent_at=occurred_at,
    )


def _readable[RowT: BaseModel](
    rows: ContextRows, *, kind: StoredKind[RowT], lookups: tuple[str, ...]
) -> tuple[tuple[RowT, ...], tuple[StoredRowInvalid, ...]]:
    """The rows found by these flags, or all without one; the damaged apart."""

    pages = [RowPage(lookup=(name, "1")) for name in lookups] or [RowPage()]
    found = [row for page in pages for _number, row in rows.readable(kind, page)]
    return (
        tuple(row for row in found if not isinstance(row, StoredRowInvalid)),
        tuple(row for row in found if isinstance(row, StoredRowInvalid)),
    )


def _sound_delegation(rows: ContextRows, key: MessageId) -> Delegation | None:
    """This delegation; None also for a damaged one, which its Agent names."""

    try:
        return rows.get(DELEGATION, str(key))
    except StoredRowInvalid:
        return None


@dataclass(frozen=True)
class _Owner:
    """An Agent that owns delegated WorkItems, with those items, at one position."""

    context: ContextMetadata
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
        items=items,
        stopped=None
        if all(item.phase.is_terminal for item in items.values())
        else stopped_agent(rows, definitions),
    )


def _end_to_take(
    rows: ContextRows, *, work_item_id: WorkItemId, known: DelegationOutcome | None
) -> WorkTerminal | None:
    """The first end after the one the delegator knows, so that it skips none."""

    if known is None:
        return next_end(rows, work_item_id, after=LogPosition(0))
    delivered = read_end(rows, work_item_id, known.terminal_message_id)
    if delivered is None:
        raise ValueError("Delegation outcome has no committed owner terminal")
    return next_end(rows, work_item_id, after=delivered.position)


def _knows_the_end(record: Delegation, item: WorkItemRecord) -> bool:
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
    record: Delegation


def _asked_for(item: WorkItemRecord) -> bool:
    """Whether another Context delegated this work."""

    return (
        item.delegation is not None and item.delegation.delegator_context_id is not None
    )


@StandingQuestion
def _takes_part(rows: ContextRows) -> bool:
    """Whether it delegated or was asked, also where a row of that is damaged."""

    return bool(rows.readable(DELEGATION, RowPage(limit=1))) or any(
        isinstance(item, StoredRowInvalid) or _asked_for(item)
        for _number, item in rows.readable(WORK_ITEM, RowPage())
    )


@StandingQuestion
def _replies_to_route(rows: ContextRows) -> tuple[_Reply, ...]:
    context_id = rows.context.context_id
    if rows.context.layer is not AgentRole.PERSONAL:
        return ()
    operator = operator_channel_id(context_id)
    person = dashboard_endpoint_id(context_id)
    replies = [
        (entry, posted)
        for entry in sound_inputs(rows, "unclaimed")
        if entry.channel_id == operator
        and (posted := message_row(rows, entry.source_message_id)).sender_endpoint_id
        == person
        and posted.reply_to is not None
    ]
    if not replies:
        return ()
    anchored: dict[MessageId, list[Delegation]] = {}
    for _number, record in rows.readable(DELEGATION, RowPage()):
        # A reply under a damaged one stays with this Agent.
        if (
            not isinstance(record, StoredRowInvalid)
            and record.anchor_message_id is not None
        ):
            anchored.setdefault(record.anchor_message_id, []).append(record)
    return tuple(
        _Reply(entry, posted, endpoint_row(rows, person).endpoint, record)
        for entry, posted in replies
        if (record := _route_of(rows, posted, anchored)) is not None
    )


def _route_of(
    rows: ContextRows,
    posted: PostedCommunicationMessage,
    anchored: dict[MessageId, list[Delegation]],
) -> Delegation | None:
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


@StandingQuestion
def _messages_for_subscriptions(
    rows: ContextRows,
) -> tuple[tuple[InboxEntry, MessageEventValue, SubscriptionId], ...]:
    """Each waiting message that a subscription of the Agent takes."""

    context_id = rows.context.context_id
    subscriptions = [
        (record.subscription.subscription_id, source)
        for record in sound_subscriptions(
            rows, RowPage(lookup=("source", EventSourceKind.MESSAGE.value))
        )
        if isinstance(source := record.subscription.source, MessageEventSource)
        and record.status is EventSubscriptionStatus.ACTIVE
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
        and record.subscription.owner_context_id == context_id
    ]
    if not subscriptions or rows.context.paused:
        return ()
    taken = []
    for entry in sound_inputs(rows, "unclaimed"):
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
        # The revision at which every later end of an Agent's settled delegations
        # was taken and none is open again. Afterwards the owner's own commits
        # bring the next one; an Agent that reopens, or a Host that starts, looks
        # once more.
        self._caught_up: dict[ContextId, int] = {}
        # The damaged rows the log already names.
        self._named_damage: set[tuple[ContextId, str, str]] = set()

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
        key = DelegationKey.of_call(delegator_id, intent)
        delegation = Delegation(
            delegation_id=key.delegation_id,
            delegator_context_id=delegator_id,
            receiver_context_id=request.context_id,
            work_item_id=key.work_item_id,
            request_message_id=key.request_message_id,
            task=request.task,
            done_when=request.done_when,
            returns=request.returns,
            inputs=request.inputs,
            parent=parent,
            anchor_message_id=anchor_message_id,
            attachments=()
            if attach is None
            else await attach(key.command_id, occurred_at),
            sent_at=occurred_at,
            code_run_id=code_run_id,
            request_flags=request_flags
            if receiver.record.layer is AgentRole.CHILD
            else None,
        )
        # What the receiver cannot work on is refused before either side has it.
        await self._commands.require_workable_held(
            request.context_id, receive_command(delegation)
        )
        await self._commands.submit_held(
            delegator_id,
            Command(
                command_id=key.command_id,
                name=RECORD_DELEGATION,
                data=RecordDelegation(delegation=delegation, source=_SOURCE),
            ),
            deadline=self._deadline(),
        )
        await self._deliver_held(delegation)
        item = await self._item(request.context_id, delegation.work_item_id)
        if item is None:
            raise LookupError("The delegated WorkItem was not received")
        return item

    async def _item(
        self, owner_id: ContextId, work_item_id: WorkItemId
    ) -> WorkItemRecord | None:
        return await self._contexts.read(
            owner_id, lambda rows: rows.get(WORK_ITEM, str(work_item_id))
        )

    async def _deliver_held(self, delegation: Delegation) -> None:
        receiver_id = delegation.receiver_context_id
        if await self._item(receiver_id, delegation.work_item_id) is not None:
            return
        await self._commands.submit_held(
            receiver_id, receive_command(delegation), deadline=self._deadline()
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

        if not await self._contexts.read(context_id, _takes_part):
            return
        definitions = self._definitions(context_id)
        state = (await self._contexts.now(context_id)).record
        catching_up = self._caught_up.get(context_id) != state.revision
        sent, damage = await self._contexts.read(
            context_id,
            partial(
                _readable,
                kind=DELEGATION,
                lookups=() if catching_up else ("live",),
            ),
        )
        self.name_damage(context_id, damage)
        by_owner: dict[ContextId, list[Delegation]] = {}
        for record in sent:
            by_owner.setdefault(record.receiver_context_id, []).append(record)
        rests = True
        for owner_id, records in by_owner.items():
            rests &= await self._reconcile_sent(context_id, owner_id, tuple(records))
        if catching_up and rests:
            self._caught_up[context_id] = state.revision
        # An item that ended once is still open in its delegator's record until
        # that end is delivered; the delegator is always the parent.
        awaited = await self._awaited_items(state.parent_context_id, context_id)
        held, damage = await self._contexts.read(
            context_id,
            partial(_readable, kind=WORK_ITEM, lookups=("live", "ended_again")),
        )
        self.name_damage(context_id, damage)
        item_ids = awaited | {item.work_item_id for item in held if _asked_for(item)}
        if not item_ids:
            return
        received = await self._contexts.read(
            context_id,
            partial(_owner, item_ids=item_ids, definitions=definitions),
        )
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

    async def _awaited_items(
        self, delegator_id: ContextId | None, owner_id: ContextId
    ) -> frozenset[WorkItemId]:
        """What the Agent above still waits for from this one."""

        if delegator_id is None:
            return frozenset()
        try:
            sent, _damage = await self._contexts.read(
                delegator_id, partial(_readable, kind=DELEGATION, lookups=("live",))
            )
        except _COUNTERPART_UNAVAILABLE as error:
            # It reads the ends itself when it is available again.
            logger.debug("Results wait: {}", type(error).__name__)
            return frozenset()
        return frozenset(
            record.work_item_id
            for record in sent
            if record.receiver_context_id == owner_id
        )

    def name_damage(
        self, context_id: ContextId, damage: tuple[StoredRowInvalid, ...]
    ) -> None:
        """Say once of each damaged row what is left alone without it."""

        for row in damage:
            named = (context_id, row.kind, row.key)
            if named in self._named_damage:
                continue
            self._named_damage.add(named)
            logger.warning(
                "An input of {} is left out, and nothing answers it: its stored "
                "row does not read; kind={} key={}"
                if row.kind == INPUT.name
                else "An Inference of {} is lost, and what it did not answer goes to "
                "the next one: its stored row does not read; kind={} key={}"
                if row.kind == INFERENCE.name
                else "Delegated work of {} is left alone, and no input of it runs: a "
                "stored row does not read; "
                "kind={} key={}",
                *named,
            )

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
                lambda rows: [_sound_delegation(rows, key) for key, _ in items],
            )
        except _COUNTERPART_UNAVAILABLE as error:
            logger.debug("Results wait: {}", type(error).__name__)
            self._caught_up.pop(delegator_id, None)
            return
        for record, (delegation_id, item) in zip(records, items, strict=True):
            if record is None or _knows_the_end(record, item):
                continue
            if record.outcome is not None and not item.phase.is_terminal:
                # Taken up again: its delegator follows it beside its open ones.
                self._caught_up.pop(delegator_id, None)
            try:
                if not await self._settle(delegator_id, record, owner, item):
                    await self._report_owner_stopped(delegator_id, record, owner, item)
            except _COUNTERPART_UNAVAILABLE as error:
                self._caught_up.pop(delegator_id, None)
                logger.debug(
                    "Delegation {} result is not delivered now: {}",
                    delegation_id,
                    type(error).__name__,
                )

    async def _reconcile_sent(
        self,
        delegator_id: ContextId,
        owner_id: ContextId,
        records: tuple[Delegation, ...],
    ) -> bool:
        """Bring what one Agent was asked to do up to date.

        Whether every settled record among these stays as it is until the owner
        commits something about it.
        """

        rests = True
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
                more = await self._reconcile_one(delegator_id, record, owner)
                rests &= record.outcome is None or not more
            except _COUNTERPART_UNAVAILABLE as error:
                rests &= record.outcome is None or isinstance(
                    error, (ContextNotFoundError, ContextDeletedError)
                )
                logger.debug(
                    "Delegation {} is not reconciled now: {}",
                    record.delegation_id,
                    type(error).__name__,
                )
                await self._report_unreadable_owner(delegator_id, record, error)
        return rests

    async def _reconcile_one(
        self, delegator_id: ContextId, record: Delegation, owner: _Owner
    ) -> bool:
        """Bring one delegation up to date; say whether more may follow.

        More does after an end that was taken now and while the item is open.
        """

        item = owner.items.get(record.work_item_id)
        if item is None:
            if record.outcome is None:
                await self._deliver_held(record)
            return False
        if _knows_the_end(record, item):
            return False
        ended = await self._settle(delegator_id, record, owner, item)
        more = ended or not item.phase.is_terminal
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
            return more
        if not ended:
            await self._report_owner_stopped(delegator_id, record, owner, item)
        parent = record.parent
        if parent is None or item.phase.is_terminal:
            return more
        own = await self._contexts.read(
            delegator_id, lambda rows: rows.get(WORK_ITEM, str(parent.work_item_id))
        )
        if (
            own is None
            or own.phase is not WorkPhase.CANCELLED
            or own.terminal_message_id is None
        ):
            return more
        cancelled = await self._contexts.read(
            delegator_id,
            partial(
                read_end,
                work_item_id=own.work_item_id,
                terminal_message_id=own.terminal_message_id,
            ),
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
        return more

    async def _settle(
        self,
        delegator_id: ContextId,
        record: Delegation,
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
        terminal = await self._contexts.read(
            record.receiver_context_id,
            partial(_end_to_take, work_item_id=item.work_item_id, known=record.outcome),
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
        record: Delegation,
        owner: _Owner,
        item: WorkItemRecord,
    ) -> None:
        """Tell the delegator, once per stop, that its work is open and at rest.

        An item that waits for something its owner declared is not at rest.
        """

        stop = owner.stopped
        if stop is None or not left_open(item):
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
                or rows.number(INPUT, str(message_id)) is not None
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
        self, delegator_id: ContextId, record: Delegation, error: Exception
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
        record: Delegation,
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
                or rows.number(INPUT, str(message_id)) is not None
                or (
                    episode is None
                    and any(
                        DelegationOwnerLost.model_validate(entry.body).delegation_id
                        == record.delegation_id
                        for entry in sound_inputs(
                            rows, "name", str(DELEGATION_OWNER_LOST)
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
        record: Delegation,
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
        record: Delegation,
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
                data=new_post(
                    message_id,
                    channel_id=operator_channel_id(personal_id),
                    sender=context_endpoint_id(personal_id),
                    says=text,
                    at=at,
                    reply_to=anchor.message_id,
                    attachments=attachments,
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
                    is_a_copy(rows, posted.message_id),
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
        command_id = CommandId(
            derive_intent_digest(
                "context.message_routed",
                str(personal_id),
                str(posted.message_id),
                str(receiver_id),
            )
        )
        request_id = item.delegation.request_message_id
        await self._commands.submit_held(
            receiver_id,
            receive_copy(
                command_id,
                # It answers the receiver's own request, in the receiver's Channel.
                posted.model_copy(
                    update={
                        "channel_id": channel_id,
                        "reply_to": request_id,
                        "attachments": await copy_files(
                            self._resources,
                            posted,
                            source_id=personal_id,
                            target_id=receiver_id,
                            command_id=command_id,
                            intent=ROUTED_FILE,
                        ),
                    }
                ),
                # The receipt takes the routed message's own id, so the
                # receiver's reply to it names a message of its own log.
                received_as=posted.message_id,
                routing=DeliveryRouting(
                    source_context_id=personal_id,
                    source_message_id=posted.message_id,
                    target_context_id=receiver_id,
                    basis=DeliveryBasis.REPLY_CHAIN,
                    delegation_id=record.delegation_id,
                    reply_to=request_id,
                ),
                channel=channel.definition,
                endpoints=(*members, reply.sender),
                members=tuple(member.endpoint_id for member in members),
                source=_SOURCE,
            ),
            deadline=self._deadline(),
        )
        return None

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
    "operator_delegation",
    "owner_failed_reason",
]
