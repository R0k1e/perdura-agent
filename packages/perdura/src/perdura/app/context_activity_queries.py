"""Bounded activity reads over authorized immutable Context facts."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from math import isfinite
from typing import Protocol

from anyio import to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.events import (
    EventSourceKind,
    FileEventSource,
    SubscriptionId,
    TimerEventSource,
)
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import (
    code_run_facts,
    code_run_operations,
    find_code_run,
)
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
from perdura.contracts.dashboard.activity import (
    DashboardActivityPosition,
    DashboardActivitySource,
    DashboardGlobalActivityCursor,
    DashboardGlobalActivityPage,
    DashboardWorkActivityCategory,
    DashboardWorkActivityCodeRunOutcome,
    DashboardWorkActivityCreationEvidence,
    DashboardWorkActivityEventFired,
    DashboardWorkActivityEventSourceRejected,
    DashboardWorkActivityFilter,
    DashboardWorkActivityInferenceReturned,
    DashboardWorkActivityItem,
    DashboardWorkActivityKind,
    DashboardWorkActivityPage,
    DashboardWorkActivityTrigger,
    DashboardWorkActivityWorkChange,
    validate_activity_time_bounds,
)
from perdura.kernel.communication.interaction_commands import approval_still_applies
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_SUBMITTED,
    INFERENCE_ENDED,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunId,
    CodeRunSettlement,
    CodeRunStillRunning,
    InferenceAdmission,
    InferenceContextFull,
    code_run_public_execution_id,
    inference_public_id,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    ContextOpened,
)
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_UPDATED,
)
from perdura.kernel.context.work.models import WorkCompleted
from perdura.kernel.context.work.operations import (
    operation_work_item_id,
    work_change,
)
from perdura.kernel.context.work.publications import (
    RESULT_VERSION_PUBLISHED,
    PublishedResult,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.display_name import inference_displays, run_displays
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, STEP_STARTED
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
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
    ) -> tuple[PositionedMessage, ...]: ...


@dataclass(frozen=True)
class _MergedPage:
    items: tuple[DashboardWorkActivityItem, ...]
    before: DashboardActivityPosition | None
    more: bool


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
        names = (*activity_work_message_names(), CONTEXT_METADATA_CHANGED)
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
                )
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
        for source in sources:
            streams = await self._candidate_streams(
                call,
                source,
                filter,
                before,
                include_creation=source.context_id in creation_owners,
                since=since,
                until=until,
            )
            for stream in streams:
                for position, schema, message in stream:
                    key = DashboardActivityPosition(
                        recorded_at=float(message.meta.at),
                        context_id=source.context_id,
                        source_seq=int(position),
                    )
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
                items.append(
                    projected
                    if key.source_subposition is None
                    else projected.model_copy(
                        update={"source_subposition": key.source_subposition}
                    )
                )
        return _MergedPage(tuple(items), last, consumed < len(remaining))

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
            stream_before = before_position
            stream = await self._port.named_time_page(
                call,
                source.context_id,
                name=name,
                high_water=LogPosition(source.high_water),
                before=stream_before,
                not_before=None if since is None else OccurredAt(since),
                limit=page_limit,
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


type _WorkChanges = dict[WorkItemId, list[tuple[CodeRunFact, OperationRecord]]]

_WORK_CHANGE_NAMES = {
    WorkOperation.CREATE.value: WORK_CREATED,
    WorkOperation.START.value: WORK_STARTED,
    WorkOperation.UPDATE.value: WORK_UPDATED,
    WorkOperation.COMPLETE.value: WORK_COMPLETED,
    WorkOperation.CANCEL.value: WORK_CANCELLED,
}
_EVENT_TRIGGERS = {
    EventSourceKind.TIMER: DashboardWorkActivityTrigger.SCHEDULE,
    EventSourceKind.FILE: DashboardWorkActivityTrigger.FILE,
    EventSourceKind.WEBHOOK: DashboardWorkActivityTrigger.WEBHOOK,
    EventSourceKind.WORK_ITEM: DashboardWorkActivityTrigger.WORK_ITEM,
    EventSourceKind.MESSAGE: DashboardWorkActivityTrigger.MESSAGE,
}


@dataclass(frozen=True)
class _ReturnedFacts:
    names: dict[InferenceAddress, str]
    work: Mapping[InferenceAddress, Sequence[WorkItemRecord]]
    versions: Mapping[InferenceAddress, Sequence[PublishedResult]]
    # A native completion names no Run; it is its Inference's through the
    # CodeRun that ran the completing Work operation.
    completions: Mapping[InferenceAddress, Sequence[MessageId]]
    published: Mapping[MessageId, PublishedResult]


def _index_work_changes(state: ContextState) -> _WorkChanges:
    changes: _WorkChanges = {}
    for fact in code_run_facts(state):
        if fact.claim_id is None:
            continue
        for operation in state.operations.of_code_run(fact.claim_id):
            if (identity := operation_work_item_id(operation)) is not None:
                changes.setdefault(identity, []).append((fact, operation))
    return changes


def _index_returned_facts(state: ContextState) -> _ReturnedFacts:
    work: dict[InferenceAddress, list[WorkItemRecord]] = {}
    items = state.work.items_by_id()
    related: dict[InferenceAddress, dict[WorkItemId, None]] = {}
    for item in state.work.items:
        for step_id in item.activity_step_ids:
            if (step := legacy_steps.find_step(state, step_id)) is not None:
                related.setdefault(InferenceAddress(str(step.run_id)), {})[
                    item.work_item_id
                ] = None
    completions: dict[InferenceAddress, list[MessageId]] = {}
    for record in state.code_runs.records:
        if (
            run_id := code_run_public_execution_id(record)
        ) is not None and record.claim_id is not None:
            for operation in state.operations.of_code_run(record.claim_id):
                if (identity := operation_work_item_id(operation)) is not None:
                    related.setdefault(run_id, {})[identity] = None
                if record.run_id is None and (
                    work_change(operation) is WorkOperation.COMPLETE
                ):
                    # The operation commits its completion under this id.
                    completions.setdefault(run_id, []).append(
                        derive_message_id(
                            derive_syscall_command_id(
                                operation.operation_id, WorkOperation.COMPLETE.value
                            ),
                            0,
                        )
                    )
    for run_id, identities in related.items():
        work[run_id] = [items[identity] for identity in identities if identity in items]
    versions: dict[InferenceAddress, list[PublishedResult]] = {}
    published = work_results(state).versions()
    for version in published:
        if version.run_id is not None:
            versions.setdefault(InferenceAddress(str(version.run_id)), []).append(
                version
            )
    return _ReturnedFacts(
        {
            **{
                InferenceAddress(str(run.invocation.run_id)): display.name
                for run, display in run_displays(state)
            },
            **{
                inference_public_id(admission.origin): display.name
                for admission, display in inference_displays(state)
            },
        },
        work,
        versions,
        completions,
        {version.ref.version_id: version for version in published},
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
    work_changes: _WorkChanges | None = field(default=None, init=False)
    work_results: dict[
        WorkItemId, dict[InferenceAddress, list[tuple[LogPosition, MessageId]]]
    ] = field(default_factory=dict, init=False)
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

    def inference_wake_message_id(self, run_id: InferenceAddress) -> MessageId | None:
        # The frozen state can predate the Run a later Step belongs to; such a
        # Step has no wake to fold with yet.
        admission = self.state.code_runs.inference_for_public_id(run_id)
        if admission is not None:
            return admission.origin.input_message_id
        try:
            return run_by_id(self.state, RunId(str(run_id))).invocation.wake_message_id
        except ValueError:
            return None

    def code_run(self, code_run_id: str) -> CodeRunFact | None:
        return find_code_run(self.state, code_run_id)

    def work_change_source(
        self, work_item_id: WorkItemId, name: MessageName, recorded_at: OccurredAt
    ) -> CodeRunFact | None:
        """The CodeRun whose Operation was changing a WorkItem at one instant."""

        if self.work_changes is None:
            self.work_changes = _index_work_changes(self.state)
        return next(
            (
                fact
                for fact, operation in self.work_changes.get(work_item_id, ())
                if _WORK_CHANGE_NAMES.get(operation.request.name) == name
                and operation.terminal_at is not None
                and operation.requested_at <= recorded_at <= operation.terminal_at
            ),
            None,
        )

    def waits_for_code(
        self, inference_id: OperationId, recorded_at: OccurredAt
    ) -> bool:
        return any(
            record.settled_at is None or record.settled_at > recorded_at
            for record in self.state.code_runs.records_for_inference(inference_id)
        )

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
        self, message_id: MessageId, run_id: InferenceAddress | None
    ) -> InteractionRequestLifecycleState:
        try:
            admission = (
                None
                if run_id is None
                else self.state.code_runs.inference_for_public_id(run_id)
            )
            phase = (
                RunPhase(admission.lifecycle.phase.value)
                if admission is not None and admission.lifecycle is not None
                else None
                if run_id is None
                else run_by_id(self.state, RunId(str(run_id))).phase
            )
        except (LookupError, ValueError):
            phase = None
        return interaction_request_lifecycle(
            communication=self.state.communication,
            delivery=self.state.delivery,
            request_message_id=message_id,
            owning_run_phase=phase,
            owned_without_run=run_id is None,
            applies=self._request_applies(message_id),
        ).state

    def _request_applies(self, message_id: MessageId) -> bool:
        posted = message_by_id(self.state.communication, message_id)
        return (
            posted is None
            or not isinstance(posted.content, InteractionRequestContent)
            or posted.content.context_id != self.state.record.context_id
            or approval_still_applies(self.state, posted.content, message_id)
        )

    async def returned_inference(
        self, run_id: InferenceAddress, position: LogPosition
    ) -> tuple[str, DashboardWorkActivityTrigger, bool, int]:
        if self.returned is None:
            self.returned = await to_thread.run_sync(_index_returned_facts, self.state)
        returned = self.returned
        trigger = await self._trigger(self._original_invocation(run_id))
        result_ids: set[MessageId] = set()
        for result in returned.versions.get(run_id, ()):
            published = await self.message(self.context_id, result.ref.version_id)
            if published is not None and published[0] <= position:
                result_ids.add(result.ref.version_id)
        for completion_id in returned.completions.get(run_id, ()):
            completed = await self.message(self.context_id, completion_id)
            if completed is None or completed[0] > position:
                continue
            payload = completed[2].data
            if not isinstance(payload, WorkCompleted) or payload.publication is None:
                continue
            # A file the completion left unchanged names an earlier version.
            result_ids.update(
                ref.version_id
                for ref in payload.publication.refs
                if (version := returned.published.get(ref.version_id)) is not None
                and version.occurred_at == completed[2].meta.at
            )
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

    async def _trigger(
        self, origin: RunInvocation | InferenceAdmission
    ) -> DashboardWorkActivityTrigger:
        """What first asked for an Inference, through the CodeRuns that woke it."""

        if isinstance(origin, InferenceAdmission) and origin.maintenance:
            return DashboardWorkActivityTrigger.MAINTENANCE
        seen: set[tuple[bool, str]] = set()
        while True:
            identity = (
                (True, str(origin.origin.operation_id))
                if isinstance(origin, InferenceAdmission)
                else (False, str(origin.run_id))
            )
            if identity in seen:
                break
            seen.add(identity)
            if origin.communication_origin is not None:
                return DashboardWorkActivityTrigger.MESSAGE
            wake_id = (
                origin.origin.input_message_id
                if isinstance(origin, InferenceAdmission)
                else origin.wake_message_id
            )
            if wake_id is None:
                break
            wake = await self.message(self.context_id, wake_id)
            payload = None if wake is None else wake[2].data
            if isinstance(payload, MessagePosted):
                return DashboardWorkActivityTrigger.MESSAGE
            if isinstance(payload, EventFired):
                return _EVENT_TRIGGERS[payload.source.kind]
            if isinstance(payload, InferenceContextFull):
                direct = self.state.code_runs.inference_admission(
                    payload.inference_origin.operation_id
                )
                if direct is not None:
                    origin = direct
                elif payload.inference_origin.run_id is not None:
                    origin = self._original_invocation(payload.inference_origin.run_id)
                else:
                    break
                continue
            if not isinstance(payload, CodeRunSettlement | CodeRunStillRunning):
                break
            fact = self.code_run(
                str(
                    payload.claim.code_run_id
                    if isinstance(payload, CodeRunSettlement)
                    else payload.code_run_id
                )
            )
            if fact is None:
                break
            if fact.subscription_id is not None:
                source = self.event_source(fact.subscription_id)
                return (
                    DashboardWorkActivityTrigger.WORK_ITEM
                    if source is None
                    else _EVENT_TRIGGERS[source[0]]
                )
            direct = self.state.code_runs.admitted_inference_for_code_run(
                CodeRunId(str(fact.code_run_id))
            )
            if direct is not None:
                origin = direct
            elif fact.inference_id is not None:
                origin = self._original_invocation(fact.inference_id)
            else:
                break
        return DashboardWorkActivityTrigger.WORK_ITEM

    def _original_invocation(
        self, run_id: InferenceAddress | RunId
    ) -> RunInvocation | InferenceAdmission:
        admission = self.state.code_runs.inference_for_public_id(run_id)
        if admission is not None and admission.lifecycle is not None:
            return admission
        path = []
        origin = run_by_id(self.state, RunId(str(run_id))).invocation
        while origin.recovery_of is not None and origin.run_id not in self.original:
            path.append(origin.run_id)
            origin = run_by_id(self.state, origin.recovery_of).invocation
        original = self.original.get(origin.run_id, origin)
        for identity in path:
            self.original[identity] = original
        return original

    async def _work_results(
        self, item: WorkItemRecord
    ) -> dict[InferenceAddress, list[tuple[LogPosition, MessageId]]]:
        held = self.work_results.get(item.work_item_id)
        if held is not None:
            return held
        completions: dict[InferenceAddress, list[tuple[LogPosition, MessageId]]] = {}
        for head in item.results:
            await checkpoint()
            positioned = await self.message(self.context_id, head.message_id)
            if positioned is None:
                continue
            position, _, message = positioned
            payload = message.data
            if isinstance(payload, WorkCompleted) and payload.run_id is not None:
                completions.setdefault(
                    InferenceAddress(str(payload.run_id)), []
                ).append((position, head.message_id))
        self.work_results[item.work_item_id] = completions
        return completions

    async def work_item_ids(
        self, fact: CodeRunFact, high_water: LogPosition
    ) -> tuple[WorkItemId, ...]:
        """The WorkItems a CodeRun served, and those it changed by high water."""

        identities = [] if fact.step is not None else list(fact.work_item_ids)
        for operation in code_run_operations(self.state, fact):
            identity = operation_work_item_id(operation)
            if identity is None or identity in identities:
                continue
            terminal_id = operation.terminal_message_id
            if terminal_id is None:
                raise RuntimeError("Successful Work operation has no terminal fact")
            positioned = await self.message(self.context_id, terminal_id)
            if positioned is None:
                raise RuntimeError("Successful Work operation terminal fact is missing")
            if positioned[0] <= high_water:
                identities.append(identity)
        return tuple(identities)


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


def _candidate_names(filter: DashboardWorkActivityFilter) -> tuple[MessageName, ...]:
    events = (EVENT_FIRED, EVENT_SOURCE_CONDITION_FAILED)
    work = activity_work_message_names()
    settled = (STEP_EXIT_RECORDED, CODE_RUN_SETTLED, INFERENCE_ENDED)
    started = (STEP_STARTED, CODE_RUN_SUBMITTED)
    match filter:
        case DashboardWorkActivityFilter.BRIEFING:
            return (
                WORK_COMPLETED,
                RESULT_VERSION_PUBLISHED,
                WORK_CANCELLED,
                *settled,
                MESSAGE_POSTED,
            )
        case (
            DashboardWorkActivityFilter.REPLIES | DashboardWorkActivityFilter.INFERENCES
        ):
            return (STEP_EXIT_RECORDED, INFERENCE_ENDED)
        case DashboardWorkActivityFilter.CODE_RUNS:
            return started
        case DashboardWorkActivityFilter.EVENTS:
            return events
        case DashboardWorkActivityFilter.PLAN:
            return work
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
                *settled,
            )
        case DashboardWorkActivityFilter.ALL:
            return (
                *work,
                RESULT_VERSION_PUBLISHED,
                *events,
                MESSAGE_POSTED,
                *started,
                *settled,
            )
    raise ValueError("Unsupported activity filter")


def _is_message_reply(item: DashboardWorkActivityItem) -> bool:
    return (
        isinstance(item, DashboardWorkActivityInferenceReturned)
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
    if (
        filter is DashboardWorkActivityFilter.INFERENCES
        and item.kind is not DashboardWorkActivityKind.INFERENCE_RETURNED
    ):
        return False
    if filter is DashboardWorkActivityFilter.BRIEFING and not (
        item.kind
        in {
            DashboardWorkActivityKind.RESULT_SUBMISSION,
            DashboardWorkActivityKind.INTERACTION_REQUEST,
            DashboardWorkActivityKind.INTERACTION_RESPONSE,
        }
        or (
            isinstance(item, DashboardWorkActivityInferenceReturned)
            and not _is_message_reply(item)
        )
        or (
            isinstance(item, DashboardWorkActivityWorkChange)
            and item.message_name in {WORK_COMPLETED, WORK_CANCELLED}
        )
        or isinstance(item, DashboardWorkActivityCodeRunOutcome)
    ):
        return False
    if (
        filter is DashboardWorkActivityFilter.WORK
        and item.kind is DashboardWorkActivityKind.CODE_RUN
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
        filter is DashboardWorkActivityFilter.CODE_RUNS
        and item.kind is not DashboardWorkActivityKind.CODE_RUN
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
