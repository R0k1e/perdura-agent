"""Bounded activity reads over authorized immutable Context facts."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from math import isfinite
from typing import Protocol

from anyio import to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.execution.syscall import (
    EventOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.events import (
    EventSourceKind,
    FileEventSource,
    SpawnActionSpec,
    SpawnHoldReason,
    SubscriptionId,
    TimerEventSource,
)
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_activity_cursor import (
    ActivityCursor,
    ActivityCursorPhase,
    ActivityTimeKey,
    decode_activity_cursor,
    encode_activity_cursor,
)
from perdura.app.context_activity_projection import (
    activity_work_message_names,
    project_activity_fact,
)
from perdura.app.interaction_use_cases import interaction_request_lifecycle
from perdura.app.step_projection import operation_work_item_transitions
from perdura.contracts.dashboard.activity import (
    DashboardActivityPosition,
    DashboardActivitySource,
    DashboardGlobalActivityCursor,
    DashboardGlobalActivityPage,
    DashboardSpawnActivity,
    DashboardSpawnActivityStatus,
    DashboardWorkActivityCategory,
    DashboardWorkActivityCreationEvidence,
    DashboardWorkActivityEventFired,
    DashboardWorkActivityEventSourceRejected,
    DashboardWorkActivityFilter,
    DashboardWorkActivityGoalReturned,
    DashboardWorkActivityItem,
    DashboardWorkActivityKind,
    DashboardWorkActivityPage,
    DashboardWorkActivityStepOutcome,
    DashboardWorkActivityTrigger,
    DashboardWorkActivityWorkChange,
    validate_activity_time_bounds,
)
from perdura.kernel.communication.interaction_commands import approval_still_applies
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import EventFired, SpawnFireReference
from perdura.kernel.context.events.spawn import spawn_operation_id
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    ContextOpened,
)
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
)
from perdura.kernel.context.work.models import WorkCompleted
from perdura.kernel.context.work.publications import (
    RESULT_VERSION_PUBLISHED,
    PublishedResult,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.admission_wait_facts import admission_wait_messages
from perdura.kernel.run.display_name import run_displays
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, STEP_STARTED
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.syscall.commands import RECORD_SYSCALL_EXECUTION_STARTED
from perdura.kernel.syscall.messages import (
    SYSCALL_SUCCEEDED,
    SyscallSettledInError,
    SyscallSucceeded,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    StepId,
    WorkItemId,
)


class ContextActivityReadPort(Protocol):
    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

    async def named_time_page(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        name: MessageName,
        high_water: LogPosition,
        before: tuple[OccurredAt, LogPosition] | None,
        not_before: OccurredAt | None,
        limit: int,
        only_admission_wait_anchors: bool = False,
    ) -> tuple[PositionedMessage, ...]: ...


@dataclass(frozen=True)
class _MergedPage:
    items: tuple[DashboardWorkActivityItem, ...]
    before: DashboardActivityPosition | None
    more: bool


@dataclass
class _SpawnFold:
    latest: PositionedMessage
    count: int = 0
    attempted: int = 0
    coalesced: int = 0
    executing: float = 0
    status: DashboardSpawnActivityStatus = DashboardSpawnActivityStatus.PENDING
    hold: SpawnHoldReason | None = None


class ContextActivityQueries:
    def __init__(
        self, port: ContextActivityReadPort, *, candidate_budget: int = 256
    ) -> None:
        if type(candidate_budget) is not int or candidate_budget < 1:
            raise RuntimeError("Activity candidate budget must be a positive integer")
        self._port = port
        self._candidate_budget = candidate_budget

    async def receipt_work_facts(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[PositionedMessage, ...]:
        """Read Work and goal history by their registered names."""
        names = (*activity_work_message_names(), CONTEXT_METADATA_CHANGED, STEP_STARTED)
        facts: list[PositionedMessage] = []
        for name in names:
            before = None
            while True:
                page = await self._port.named_time_page(
                    call,
                    state.record.context_id,
                    name=name,
                    high_water=state.log_position,
                    before=before,
                    not_before=None,
                    limit=self._candidate_budget,
                    only_admission_wait_anchors=name == STEP_STARTED,
                )
                if name == STEP_STARTED:
                    facts.extend(
                        (position, schema, resolution)
                        for position, schema, anchor in page
                        for resolution in admission_wait_messages(anchor)
                    )
                else:
                    facts.extend(page)
                if len(page) < self._candidate_budget:
                    break
                position, _, message = page[-1]
                before = (message.meta.at, position)
        return tuple(sorted(facts, key=lambda fact: fact[0]))

    async def receipt_fact_position(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> LogPosition | None:
        located = await self._port.message(call, context_id, message_id)
        return located[0] if located is not None else None

    async def receipt_facts(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        identities: tuple[MessageId, ...],
        spawn_subscriptions: frozenset[SubscriptionId],
        *,
        kept: tuple[PositionedMessage, ...] = (),
        read_operation: Callable[
            [BoundaryCallContext, ContextId, OperationId],
            Awaitable[NativeOperationRecord | None],
        ]
        | None = None,
    ) -> tuple[DashboardWorkActivityItem, ...]:
        """Project the receipt's exact evidence, with identity-indexed reads."""
        context_id = state.record.context_id
        facts = _ScopedFacts(self._port, call, context_id, state, read_operation)
        items: list[DashboardWorkActivityItem] = []
        by_id = {positioned[2].meta.id: positioned for positioned in kept}
        for identity in dict.fromkeys((*by_id, *identities)):
            message = by_id.get(identity)
            if message is None:
                message = await facts.message(context_id, identity)
            if message is None:
                continue
            item = await project_activity_fact(
                message,
                context_id=context_id,
                high_water=state.log_position,
                facts=facts,
            )
            if item is not None:
                items.append(item)
        if spawn_subscriptions:
            source = DashboardActivitySource(
                context_id=context_id, high_water=state.log_position
            )
            fires, summaries = await self._fold_event_stream(
                call,
                state,
                source,
                before=None,
                since=None,
                until=None,
                subscriptions=spawn_subscriptions,
            )
            for fire in fires:
                item = await project_activity_fact(
                    fire,
                    context_id=context_id,
                    high_water=state.log_position,
                    facts=facts,
                )
                if isinstance(item, DashboardWorkActivityEventFired):
                    items.append(
                        item.model_copy(
                            update={"spawn": summaries[context_id, item.message_id]}
                        )
                    )
        return tuple(
            sorted(items, key=lambda item: (item.recorded_at, item.source_seq))
        )

    async def page(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK,
        work_item_id: WorkItemId | None = None,
        event_id: SubscriptionId | None = None,
        since: float | None = None,
        until: float | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> DashboardWorkActivityPage:
        _validate_query(filter, limit, work_item_id, event_id)
        validate_activity_time_bounds(since, until)
        state = await self._port.snapshot(call, context_id)
        _validate_snapshot(state, context_id)
        continuation = (
            None
            if cursor is None
            else decode_activity_cursor(
                cursor,
                context_id=context_id,
                filter=filter,
                work_item_id=work_item_id,
                event_id=event_id,
                actual_high_water=state.log_position,
                since=since,
                until=until,
            )
        )
        high_water = (
            state.log_position
            if continuation is None
            else LogPosition(continuation.source_high_water)
        )
        before = None if continuation is None else continuation.before
        creation = await self._creation(call, state, high_water)
        shows_creation = (
            filter
            in (DashboardWorkActivityFilter.ALL, DashboardWorkActivityFilter.WORK)
            and work_item_id is None
            and event_id is None
        )
        creation_evidence = (
            DashboardWorkActivityCreationEvidence.NOT_APPLICABLE
            if not shows_creation
            else DashboardWorkActivityCreationEvidence.AVAILABLE
            if creation is not None
            else DashboardWorkActivityCreationEvidence.UNAVAILABLE
        )
        merged = _MergedPage((), None, False)
        if (
            continuation is None
            or continuation.phase is not ActivityCursorPhase.CREATION
        ):
            merged = await self._merge(
                call,
                (
                    DashboardActivitySource(
                        context_id=context_id, high_water=int(high_water)
                    ),
                ),
                states={context_id: state},
                filter=filter,
                work_item_id=work_item_id,
                event_id=event_id,
                before=None
                if before is None
                else DashboardActivityPosition(
                    recorded_at=before.recorded_at,
                    context_id=context_id,
                    source_seq=before.source_seq,
                    source_subposition=before.source_subposition or None,
                ),
                limit=limit,
                creation_owners=frozenset(),
                since=since,
                until=until,
            )
        items = list(merged.items)
        has_anchor = (
            shows_creation
            and creation is not None
            and _within(creation.recorded_at, since, until)
        )
        anchor_pending = not merged.more and has_anchor and len(items) == limit
        if not merged.more and has_anchor and not anchor_pending:
            if creation is None:
                raise RuntimeError("Activity creation projection disappeared")
            items.append(creation)
        next_cursor = None
        if merged.more or anchor_pending:
            consumed = merged.before
            if consumed is None:
                raise RuntimeError(
                    "Activity continuation requires a consumed candidate"
                )
            next_cursor = encode_activity_cursor(
                ActivityCursor(
                    context_id=context_id,
                    filter=filter,
                    work_item_id=work_item_id,
                    event_id=event_id,
                    since=since,
                    until=until,
                    source_high_water=int(high_water),
                    before=ActivityTimeKey(
                        recorded_at=consumed.recorded_at,
                        source_seq=consumed.source_seq,
                        source_subposition=consumed.source_subposition or 0,
                    ),
                    phase=ActivityCursorPhase.MERGE
                    if merged.more
                    else ActivityCursorPhase.CREATION,
                )
            )
        return DashboardWorkActivityPage(
            context_id=context_id,
            filter=filter,
            work_item_id=work_item_id,
            event_id=event_id,
            creation_evidence=creation_evidence,
            source_high_water=int(high_water),
            items=tuple(items),
            next_cursor=next_cursor,
        )

    async def global_page(
        self,
        call: BoundaryCallContext,
        *,
        filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.WORK,
        since: float | None = None,
        until: float | None = None,
        workspace_id: ContextId | None = None,
        cursor: DashboardGlobalActivityCursor | None = None,
        limit: int = 50,
    ) -> DashboardGlobalActivityPage:
        _validate_query(filter, limit, None, None)
        validate_activity_time_bounds(since, until)
        directory = await self._port.directory(call)
        eligible = {
            entry.intent.context_id
            for entry in directory.entries
            if entry.phase is ContextProvisioningPhase.READY
        }
        if workspace_id is not None:
            eligible.intersection_update(
                (workspace_id, *directory.descendant_context_ids(workspace_id))
            )
        if cursor is not None and (
            cursor.workspace_id != workspace_id
            or cursor.filter is not filter
            or (cursor.since, cursor.until) != (since, until)
        ):
            raise ValueError(
                "Activity cursor belongs to another filter; refresh the timeline"
            )
        requested = (
            tuple(sorted(eligible))
            if cursor is None
            else tuple(source.context_id for source in cursor.sources)
        )
        if any(owner not in eligible for owner in requested):
            raise ValueError(
                "A frozen activity owner is no longer available; refresh the timeline"
            )
        sources = []
        states = {}
        frozen = (
            {}
            if cursor is None
            else {source.context_id: source.high_water for source in cursor.sources}
        )
        for owner in requested:
            state = await self._port.snapshot(call, owner)
            _validate_snapshot(state, owner)
            states[owner] = state
            high_water = int(state.log_position) if cursor is None else frozen[owner]
            if high_water > state.log_position:
                raise ValueError(
                    "Activity cursor exceeds its authorized high-water; refresh the timeline"
                )
            sources.append(
                DashboardActivitySource(context_id=owner, high_water=high_water)
            )
        source_vector = tuple(sources)
        merged = await self._merge(
            call,
            source_vector,
            states=states,
            filter=filter,
            before=None if cursor is None else cursor.before,
            work_item_id=None,
            event_id=None,
            limit=limit,
            # The Personal Agent exists with the Instance; its opening is not news.
            creation_owners=frozenset(eligible - {directory.personal_context_id}),
            since=since,
            until=until,
        )
        next_cursor = None
        if merged.more:
            if merged.before is None:
                raise RuntimeError("Global activity continuation did not advance")
            next_cursor = DashboardGlobalActivityCursor(
                workspace_id=workspace_id,
                filter=filter,
                since=since,
                until=until,
                sources=source_vector,
                before=merged.before,
            )
        return DashboardGlobalActivityPage(
            filter=filter,
            sources=source_vector,
            items=merged.items,
            next_cursor=next_cursor,
        )

    async def _merge(
        self,
        call: BoundaryCallContext,
        sources: tuple[DashboardActivitySource, ...],
        *,
        states: dict[ContextId, ContextState],
        filter: DashboardWorkActivityFilter,
        before: DashboardActivityPosition | None,
        work_item_id: WorkItemId | None,
        event_id: SubscriptionId | None,
        limit: int,
        creation_owners: frozenset[ContextId],
        since: float | None,
        until: float | None,
    ) -> _MergedPage:
        candidates: list[tuple[DashboardActivityPosition, PositionedMessage]] = []
        spawn_rows: dict[tuple[ContextId, MessageId], DashboardSpawnActivity] = {}
        for source in sources:
            state = states[source.context_id]
            fold_spawns = (
                event_id is None
                and EVENT_FIRED in _candidate_names(filter)
                and any(
                    isinstance(record.subscription.action, SpawnActionSpec)
                    for record in state.events.subscriptions
                )
            )
            streams = await self._candidate_streams(
                call,
                source,
                filter,
                before,
                include_creation=source.context_id in creation_owners,
                since=since,
                until=until,
                omit_fires=fold_spawns,
            )
            if fold_spawns:
                fire_stream, summaries = await self._fold_event_stream(
                    call, state, source, before=before, since=since, until=until
                )
                streams = (*streams, fire_stream)
                spawn_rows.update(summaries)
            for stream in streams:
                for position, schema, message in stream:
                    key = DashboardActivityPosition(
                        recorded_at=float(message.meta.at),
                        context_id=source.context_id,
                        source_seq=int(position),
                    )
                    if message.meta.name == STEP_STARTED and filter in _WAIT_FILTERS:
                        resolutions = admission_wait_messages(message)
                        for index, resolution in enumerate(resolutions):
                            slot = key.model_copy(
                                update={"source_subposition": index - len(resolutions)}
                            )
                            candidates.append((slot, (position, schema, resolution)))
                        if filter != DashboardWorkActivityFilter.ALL:
                            continue
                    candidates.append((key, (position, schema, message)))
        await to_thread.run_sync(
            partial(candidates.sort, key=lambda entry: entry[0].key(), reverse=True)
        )
        high_waters = {
            source.context_id: LogPosition(source.high_water) for source in sources
        }
        facts = {
            source.context_id: _ScopedFacts(
                self._port, call, source.context_id, states[source.context_id]
            )
            for source in sources
        }
        items = []
        consumed = 0
        last = None
        remaining = [
            (key, positioned)
            for key, positioned in candidates
            if before is None or key.key() < before.key()
        ]
        for key, positioned in remaining:
            if consumed == self._candidate_budget or len(items) == limit:
                break
            last = key
            owner = key.context_id
            consumed += 1
            await checkpoint()
            try:
                projected = await project_activity_fact(
                    positioned,
                    context_id=owner,
                    high_water=high_waters[owner],
                    facts=facts[owner],
                )
            except ValueError as error:
                raise RuntimeError(
                    "Stored activity fact or association is invalid"
                ) from error
            if projected is not None and _matches(
                projected, filter, work_item_id, event_id
            ):
                if isinstance(projected, DashboardWorkActivityEventFired):
                    aggregate = spawn_rows.get((owner, projected.message_id))
                    if aggregate is not None:
                        projected = projected.model_copy(update={"spawn": aggregate})
                items.append(
                    projected
                    if key.source_subposition is None
                    else projected.model_copy(
                        update={"source_subposition": key.source_subposition}
                    )
                )
        return _MergedPage(tuple(items), last, consumed < len(remaining))

    async def _fold_event_stream(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        source: DashboardActivitySource,
        *,
        before: DashboardActivityPosition | None,
        since: float | None,
        until: float | None,
        subscriptions: frozenset[SubscriptionId] | None = None,
    ) -> tuple[
        tuple[PositionedMessage, ...],
        dict[tuple[ContextId, MessageId], DashboardSpawnActivity],
    ]:
        """Fold the frozen time window before merging any candidate page."""
        cursor = None if until is None else (OccurredAt(until), LogPosition(1))
        high_water = LogPosition(source.high_water)
        groups: dict[SubscriptionId, _SpawnFold] = {}
        ordinary: list[PositionedMessage] = []
        page_size = self._candidate_budget + 1
        while True:
            page = await self._port.named_time_page(
                call,
                source.context_id,
                name=EVENT_FIRED,
                high_water=high_water,
                before=cursor,
                not_before=None if since is None else OccurredAt(since),
                limit=page_size,
            )
            if not page:
                break
            for entry in page:
                position, _, message = entry
                fire = message.data
                if not isinstance(fire, EventFired):
                    raise ValueError("Event Activity requires its committed occurrence")
                if subscriptions is not None and (
                    fire.subscription_id not in subscriptions
                    or not isinstance(fire.action, SpawnFireReference)
                ):
                    continue
                if not isinstance(fire.action, SpawnFireReference):
                    if len(ordinary) < page_size and (
                        before is None
                        or DashboardActivityPosition(
                            recorded_at=float(message.meta.at),
                            context_id=source.context_id,
                            source_seq=int(position),
                        ).key()
                        < before.key()
                    ):
                        ordinary.append(entry)
                    continue
                group = groups.get(fire.subscription_id)
                if group is None:
                    group = groups[fire.subscription_id] = _SpawnFold(entry)
                group.count += 1
                if not fire.action.selected:
                    group.coalesced += 1
                    if group.latest is entry:
                        group.status = DashboardSpawnActivityStatus.COALESCED
                    continue
                origin = EventOperationOrigin(
                    subscription_id=fire.subscription_id,
                    fired_message_id=message.meta.id,
                )
                operation = state.operations.get(
                    spawn_operation_id(source.context_id, origin)
                )
                if operation is None:
                    continue
                if state.log_position != high_water:
                    requested = await self._port.message(
                        call, source.context_id, operation.request_message_id
                    )
                    if requested is None or requested[0] > high_water:
                        continue
                group.attempted += 1
                terminal = operation.outcome is not None
                if (
                    terminal
                    and state.log_position != high_water
                    and operation.terminal_message_id is not None
                ):
                    committed = await self._port.message(
                        call, source.context_id, operation.terminal_message_id
                    )
                    terminal = committed is not None and committed[0] <= high_water
                    if terminal and committed is not None:
                        value = committed[2].data
                        if (
                            isinstance(value, (SyscallSucceeded, SyscallSettledInError))
                            and value.spawn_notice is not None
                            and value.spawn_notice.paused is not None
                        ):
                            group.hold = value.spawn_notice.paused
                if (
                    terminal
                    and isinstance(operation, NativeOperationRecord)
                    and operation.shell_execution is not None
                ):
                    group.executing += operation.shell_execution.seconds
                if group.latest is entry:
                    if terminal and operation.outcome is OperationOutcome.SUCCEEDED:
                        value = (
                            operation.result.value
                            if operation.result is not None
                            else None
                        )
                        group.status = (
                            DashboardSpawnActivityStatus.COMPLETED
                            if isinstance(value, dict) and value.get("exit_code") == 0
                            else DashboardSpawnActivityStatus.FAILED
                        )
                    elif terminal and operation.outcome is not None:
                        group.status = DashboardSpawnActivityStatus(
                            operation.outcome.value
                        )
                    elif (
                        state.log_position == high_water
                        and operation.phase is OperationPhase.EXECUTING
                    ):
                        group.status = DashboardSpawnActivityStatus.RUNNING
                    elif state.log_position != high_water:
                        start_command = derive_downstream_command_id(
                            operation.request_message_id,
                            RECORD_SYSCALL_EXECUTION_STARTED,
                        )
                        started = await self._port.message(
                            call, source.context_id, derive_message_id(start_command, 0)
                        )
                        if started is not None and started[0] <= high_water:
                            group.status = DashboardSpawnActivityStatus.RUNNING
            position, _, last = page[-1]
            cursor = last.meta.at, position
            if len(page) < page_size:
                break
        summaries = {
            (
                source.context_id,
                group.latest[2].meta.id,
            ): DashboardSpawnActivity(
                occurrence_count=group.count,
                subscription_name=state.events.require(
                    subscription_id
                ).subscription.name,
                attempted_count=group.attempted,
                coalesced_count=group.coalesced,
                latest_status=group.status,
                pause_reason=(
                    state.events.require(subscription_id).spawn_hold
                    if state.log_position == high_water
                    else group.hold
                ),
                executing_seconds=group.executing,
            )
            for subscription_id, group in groups.items()
        }
        return (*ordinary, *(group.latest for group in groups.values())), summaries

    async def _candidate_streams(
        self,
        call: BoundaryCallContext,
        source: DashboardActivitySource,
        filter: DashboardWorkActivityFilter,
        before: DashboardActivityPosition | None,
        *,
        include_creation: bool,
        since: float | None,
        until: float | None,
        omit_fires: bool = False,
    ) -> tuple[tuple[PositionedMessage, ...], ...]:
        page_limit = self._candidate_budget + 1
        before_position = None
        if before is not None:
            sequence = (
                before.source_seq
                if source.context_id == before.context_id
                else source.high_water + 1
                if source.context_id < before.context_id
                else 1
            )
            before_position = (OccurredAt(before.recorded_at), LogPosition(sequence))
        if until is not None:
            ceiling = (OccurredAt(until), LogPosition(1))
            before_position = (
                ceiling if before_position is None else min(before_position, ceiling)
            )
        streams = []
        identities: set[MessageId] = set()
        positions: set[LogPosition] = set()
        names = _candidate_names(filter)
        if include_creation and filter in (
            DashboardWorkActivityFilter.ALL,
            DashboardWorkActivityFilter.WORK,
        ):
            names = (*names, CONTEXT_OPENED)
        for name in names:
            if omit_fires and name == EVENT_FIRED:
                continue
            stream_before = before_position
            if (
                name == STEP_STARTED
                and filter in _WAIT_FILTERS
                and before is not None
                and before.context_id == source.context_id
            ):
                # Revisit this physical row when its earlier wait slots may
                # still be in the next page's window.
                inclusive = (
                    OccurredAt(before.recorded_at),
                    LogPosition(before.source_seq + 1),
                )
                if until is None or inclusive[0] < until:
                    stream_before = inclusive
            stream = await self._port.named_time_page(
                call,
                source.context_id,
                name=name,
                high_water=LogPosition(source.high_water),
                before=stream_before,
                not_before=None if since is None else OccurredAt(since),
                limit=page_limit,
                only_admission_wait_anchors=(
                    name == STEP_STARTED and filter in _WAIT_ONLY_FILTERS
                ),
            )
            if len(stream) > page_limit:
                raise RuntimeError("Activity candidate page exceeded its finite limit")
            previous = stream_before
            for position, schema_version, message in stream:
                key = message.meta.at, position
                if (
                    type(position) is not int
                    or type(schema_version) is not int
                    or position < 1
                    or position > source.high_water
                    or schema_version < 1
                    or not isfinite(message.meta.at)
                    or message.meta.at < 0
                    or (since is not None and message.meta.at < since)
                    or message.meta.name != name
                    or (previous is not None and key >= previous)
                    or message.meta.id in identities
                    or position in positions
                ):
                    raise RuntimeError(
                        "Activity candidate page violates its frozen named ordering"
                    )
                identities.add(message.meta.id)
                positions.add(position)
                previous = key
            streams.append(stream)
        return tuple(streams)

    async def _creation(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        high_water: LogPosition,
    ) -> DashboardWorkActivityItem | None:
        identity = state.record.opened_message_id
        if identity is None:
            return None
        owner = state.record.context_id
        creation = await self._port.message(call, owner, identity)
        if creation is None:
            raise RuntimeError("Known Context opening fact is missing")
        position, schema, message = creation
        if (
            type(position) is not int
            or type(schema) is not int
            or position < 1
            or position > state.log_position
            or schema != 1
            or message.meta.id != identity
            or message.meta.name != CONTEXT_OPENED
            or not isinstance(message.data, ContextOpened)
            or message.data.context_id != owner
            or not isfinite(message.meta.at)
            or message.meta.at < 0
        ):
            raise RuntimeError(
                "Known Context opening fact violates its snapshot reference"
            )
        if position > high_water:
            raise ValueError("Activity cursor predates this Context's creation")
        try:
            return await project_activity_fact(
                creation,
                context_id=owner,
                high_water=high_water,
                facts=_ScopedFacts(self._port, call, owner, state),
            )
        except ValueError as error:
            raise RuntimeError("Stored Context opening fact is invalid") from error


@dataclass(frozen=True)
class _ReturnedFacts:
    names: dict[RunId, str]
    work: Mapping[RunId, Sequence[WorkItemRecord]]
    versions: Mapping[RunId, Sequence[PublishedResult]]


def _index_returned_facts(state: ContextState) -> _ReturnedFacts:
    work: dict[RunId, list[WorkItemRecord]] = {}
    for item in state.work.items:
        related = {
            step.run_id
            for step_id in item.activity_step_ids
            if (step := state.find_step(step_id)) is not None
        }
        for run_id in related:
            work.setdefault(run_id, []).append(item)
    versions: dict[RunId, list[PublishedResult]] = {}
    for version in state.results.versions:
        if version.run_id is not None:
            versions.setdefault(version.run_id, []).append(version)
    return _ReturnedFacts(
        {run.invocation.run_id: display.name for run, display in run_displays(state)},
        work,
        versions,
    )


@dataclass
class _ScopedFacts:
    port: ContextActivityReadPort
    call: BoundaryCallContext
    context_id: ContextId
    state: ContextState
    read_operation: (
        Callable[
            [BoundaryCallContext, ContextId, OperationId],
            Awaitable[NativeOperationRecord | None],
        ]
        | None
    ) = None

    returned: _ReturnedFacts | None = field(default=None, init=False)
    work_results: dict[WorkItemId, dict[RunId, list[tuple[LogPosition, MessageId]]]] = (
        field(default_factory=dict, init=False)
    )
    original: dict[RunId, RunInvocation] = field(default_factory=dict, init=False)

    async def message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        if context_id != self.context_id:
            raise RuntimeError("Activity association requested another Context")
        return await self.port.message(self.call, context_id, message_id)

    def work_goal(self, work_item_id: WorkItemId) -> str | None:
        record = self.state.work.items_by_id().get(work_item_id)
        return None if record is None else record.goal

    def run_wake_message_id(self, run_id: RunId) -> MessageId | None:
        # The frozen state can predate the Run a later Step belongs to; such a
        # Step has no wake to fold with yet.
        try:
            return self.state.run(run_id).invocation.wake_message_id
        except ValueError:
            return None

    def step_seq(self, step_id: StepId) -> int:
        return int(self.state.step(step_id).seq)

    def event_source(
        self, event_id: SubscriptionId
    ) -> tuple[EventSourceKind, TimerEventSource | FileEventSource | None] | None:
        record = self.state.events.get(event_id)
        if record is None:
            return None
        source = record.subscription.source
        return source.kind, (
            source if isinstance(source, TimerEventSource | FileEventSource) else None
        )

    def resource_media_type(self, resource_id: ResourceId) -> str | None:
        record = self.state.resources.get(resource_id)
        if record is None:
            return None
        return str(record.media_type)

    def request_handling(
        self, message_id: MessageId, run_id: RunId | None
    ) -> InteractionRequestLifecycleState:
        try:
            phase = None if run_id is None else self.state.run(run_id).phase
        except (LookupError, ValueError):
            phase = None
        return interaction_request_lifecycle(
            communication=self.state.communication,
            delivery=self.state.delivery,
            request_message_id=message_id,
            owning_run_phase=phase,
            owned_by_subscription=run_id is None,
            applies=self._request_applies(message_id),
        ).state

    def _request_applies(self, message_id: MessageId) -> bool:
        posted = message_by_id(self.state.communication, message_id)
        return (
            posted is None
            or not isinstance(posted.content, InteractionRequestContent)
            or posted.content.context_id != self.state.record.context_id
            or approval_still_applies(self.state, posted.content)
        )

    async def operation_tool_name(self, operation_id: OperationId) -> str | None:
        state = self.state
        if isinstance(state, CurrentContextState):
            record = state.current_operations.get(operation_id)
            if record is None and self.read_operation is not None:
                record = await self.read_operation(
                    self.call, self.context_id, operation_id
                )
        else:
            record = state.operations.get(operation_id)
        return None if record is None else record.request.tool_name

    async def returned_run(
        self, run_id: RunId, position: LogPosition
    ) -> tuple[str, DashboardWorkActivityTrigger, bool, int]:
        if self.returned is None:
            self.returned = await to_thread.run_sync(_index_returned_facts, self.state)
        returned = self.returned
        origin = self._original_invocation(run_id)
        trigger = DashboardWorkActivityTrigger.WORK_ITEM
        if origin.communication_origin is not None:
            trigger = DashboardWorkActivityTrigger.MESSAGE
        elif origin.wake_message_id is not None:
            wake = await self.message(self.context_id, origin.wake_message_id)
            if wake is not None and isinstance(wake[2].data, MessagePosted):
                trigger = DashboardWorkActivityTrigger.MESSAGE
            elif wake is not None and isinstance(wake[2].data, EventFired):
                trigger = {
                    EventSourceKind.TIMER: DashboardWorkActivityTrigger.SCHEDULE,
                    EventSourceKind.FILE: DashboardWorkActivityTrigger.FILE,
                    EventSourceKind.WEBHOOK: DashboardWorkActivityTrigger.WEBHOOK,
                    EventSourceKind.WORK_ITEM: DashboardWorkActivityTrigger.WORK_ITEM,
                }[wake[2].data.source.kind]

        result_ids: set[MessageId] = set()
        for result in returned.versions.get(run_id, ()):
            published = await self.message(self.context_id, result.ref.version_id)
            if published is not None and published[0] <= position:
                result_ids.add(result.ref.version_id)
        changed_items = returned.work.get(run_id, ())
        for item in changed_items:
            completions = await self._work_results(item)
            result_ids.update(
                message_id
                for committed, message_id in completions.get(run_id, [])
                if committed <= position
            )
        return (
            returned.names[run_id],
            trigger,
            bool(result_ids or changed_items),
            len(result_ids),
        )

    def _original_invocation(self, run_id: RunId) -> RunInvocation:
        path = []
        origin = self.state.run(run_id).invocation
        while origin.recovery_of is not None and origin.run_id not in self.original:
            path.append(origin.run_id)
            origin = self.state.run(origin.recovery_of).invocation
        original = self.original.get(origin.run_id, origin)
        for identity in path:
            self.original[identity] = original
        return original

    async def _work_results(
        self, item: WorkItemRecord
    ) -> dict[RunId, list[tuple[LogPosition, MessageId]]]:
        held = self.work_results.get(item.work_item_id)
        if held is not None:
            return held
        completions: dict[RunId, list[tuple[LogPosition, MessageId]]] = {}
        for head in item.results:
            await checkpoint()
            positioned = await self.message(self.context_id, head.message_id)
            if positioned is None:
                continue
            position, _, message = positioned
            payload = message.data
            if isinstance(payload, WorkCompleted) and payload.run_id is not None:
                completions.setdefault(payload.run_id, []).append(
                    (position, head.message_id)
                )
        self.work_results[item.work_item_id] = completions
        return completions

    async def work_item_ids(
        self,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
        high_water: LogPosition,
    ) -> tuple[WorkItemId, ...]:
        if context_id != self.context_id:
            raise RuntimeError("Work association requested another Context")
        step = self.state.step(step_id)
        if (step.context_id, step.run_id) != (context_id, run_id):
            raise RuntimeError("Work association requested another execution tuple")
        identities = []
        for operation in self.state.operations.originated_by_step(step_id):
            if operation.run_id != run_id:
                continue
            transitions = operation_work_item_transitions(self.state, operation)
            if not transitions:
                continue
            terminal_id = operation.terminal_message_id
            if terminal_id is None:
                raise RuntimeError("Successful Work operation has no terminal fact")
            positioned = await self.message(context_id, terminal_id)
            if positioned is None:
                raise RuntimeError("Successful Work operation terminal fact is missing")
            position, schema, message = positioned
            if position > high_water:
                continue
            payload = message.data
            if (
                position < 1
                or schema != 1
                or message.meta.id != terminal_id
                or message.meta.name != SYSCALL_SUCCEEDED
                or not isinstance(payload, SyscallSucceeded)
                or payload.operation_id != operation.operation_id
                or payload.result != operation.succeeded_result
            ):
                raise RuntimeError("Work association violates its exact success fact")
            identities.extend(transition.work_item_id for transition in transitions)
        return tuple(dict.fromkeys(identities))


def _within(recorded_at: float, since: float | None, until: float | None) -> bool:
    return (since is None or recorded_at >= since) and (
        until is None or recorded_at < until
    )


def _validate_snapshot(state: ContextState, context_id: ContextId) -> None:
    if state.record.context_id != context_id or state.log_position < 0:
        raise RuntimeError("Activity snapshot has an invalid owner or high-water")


def _validate_query(
    filter: DashboardWorkActivityFilter,
    limit: int,
    work_item_id: WorkItemId | None,
    event_id: SubscriptionId | None,
) -> None:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Activity page limit must be between 1 and 1000")
    if not isinstance(filter, DashboardWorkActivityFilter):
        raise ValueError("Unsupported activity filter")
    if work_item_id is not None and event_id is not None:
        raise ValueError("Activity selects one WorkItem or event scope")


_WAIT_ONLY_FILTERS = (
    DashboardWorkActivityFilter.WORK,
    DashboardWorkActivityFilter.PLAN,
)
_WAIT_FILTERS = (*_WAIT_ONLY_FILTERS, DashboardWorkActivityFilter.ALL)


def _candidate_names(filter: DashboardWorkActivityFilter) -> tuple[MessageName, ...]:
    events = (EVENT_FIRED, EVENT_SOURCE_CONDITION_FAILED)
    work = activity_work_message_names()
    match filter:
        case DashboardWorkActivityFilter.BRIEFING:
            return (
                WORK_COMPLETED,
                RESULT_VERSION_PUBLISHED,
                WORK_CANCELLED,
                STEP_EXIT_RECORDED,
                MESSAGE_POSTED,
            )
        case DashboardWorkActivityFilter.REPLIES:
            return (STEP_EXIT_RECORDED,)
        case DashboardWorkActivityFilter.STEPS:
            return (STEP_STARTED,)
        case DashboardWorkActivityFilter.EVENTS:
            return events
        case DashboardWorkActivityFilter.PLAN:
            return (*work, STEP_STARTED)
        case DashboardWorkActivityFilter.RESULTS:
            return (WORK_COMPLETED, RESULT_VERSION_PUBLISHED)
        case DashboardWorkActivityFilter.DECISIONS:
            return (MESSAGE_POSTED,)
        case DashboardWorkActivityFilter.WORK:
            return (
                *work,
                RESULT_VERSION_PUBLISHED,
                *events,
                MESSAGE_POSTED,
                STEP_STARTED,
                STEP_EXIT_RECORDED,
            )
        case DashboardWorkActivityFilter.ALL:
            return (
                *work,
                RESULT_VERSION_PUBLISHED,
                *events,
                MESSAGE_POSTED,
                STEP_STARTED,
                STEP_EXIT_RECORDED,
            )
    raise ValueError("Unsupported activity filter")


def _is_message_reply(item: DashboardWorkActivityItem) -> bool:
    return (
        isinstance(item, DashboardWorkActivityGoalReturned)
        and item.trigger is DashboardWorkActivityTrigger.MESSAGE
        and not item.produced
    )


def _matches(
    item: DashboardWorkActivityItem,
    filter: DashboardWorkActivityFilter,
    work_item_id: WorkItemId | None,
    event_id: SubscriptionId | None,
) -> bool:
    if filter is DashboardWorkActivityFilter.REPLIES and not _is_message_reply(item):
        return False
    if filter is DashboardWorkActivityFilter.BRIEFING and not (
        item.kind
        in {
            DashboardWorkActivityKind.RESULT_SUBMISSION,
            DashboardWorkActivityKind.INTERACTION_REQUEST,
            DashboardWorkActivityKind.INTERACTION_RESPONSE,
        }
        or (
            isinstance(item, DashboardWorkActivityGoalReturned)
            and not _is_message_reply(item)
        )
        or (
            isinstance(item, DashboardWorkActivityWorkChange)
            and item.message_name in {WORK_COMPLETED, WORK_CANCELLED}
        )
        or (
            isinstance(item, DashboardWorkActivityStepOutcome)
            and item.terminal.kind.value in {"failed", "error", "cancelled"}
        )
    ):
        return False
    if (
        filter is DashboardWorkActivityFilter.WORK
        and item.kind is DashboardWorkActivityKind.STEP
    ):
        return False
    if filter is DashboardWorkActivityFilter.PLAN and item.kind not in {
        DashboardWorkActivityKind.WORK_CHANGE,
        DashboardWorkActivityKind.RESULT_SUBMISSION,
    }:
        return False
    if (
        filter is DashboardWorkActivityFilter.RESULTS
        and item.category is not DashboardWorkActivityCategory.RESULTS
    ):
        return False
    if (
        filter is DashboardWorkActivityFilter.DECISIONS
        and item.category is not DashboardWorkActivityCategory.DECISIONS
    ):
        return False
    if (
        filter is DashboardWorkActivityFilter.STEPS
        and item.kind is not DashboardWorkActivityKind.STEP
    ):
        return False
    if filter is DashboardWorkActivityFilter.EVENTS and item.kind not in (
        DashboardWorkActivityKind.EVENT_FIRED,
        DashboardWorkActivityKind.EVENT_SOURCE_REJECTED,
    ):
        return False
    if work_item_id is not None and work_item_id not in {
        reference.work_item_id for reference in item.associations.plans.references
    }:
        return False
    if event_id is not None:
        return (
            isinstance(
                item,
                (
                    DashboardWorkActivityEventFired,
                    DashboardWorkActivityEventSourceRejected,
                ),
            )
            and item.event_id == event_id
        )
    return True
