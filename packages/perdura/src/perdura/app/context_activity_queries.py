"""Bounded activity reads over authorized immutable Context facts."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from math import isfinite
from typing import NamedTuple, Protocol

from anyio import to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import InteractionRequestLifecycleView
from perdura.abi.plugin.events import (
    EventSourceKind,
    FileEventSource,
    SubscriptionId,
    TimerEventSource,
)
from perdura.abi.result_reference import ResultVersionRef
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.card_lifecycle import card_lifecycle
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import (
    code_run_operations,
    find_code_run,
    listed_code_run_fact,
    require_inference,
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
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.unavailable_contexts import StoredTitleReads, unavailable_context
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
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_SUBMITTED,
    INFERENCE_ENDED,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunRecord,
    CodeRunSettled,
    CodeRunStillRunning,
    InferenceAdmission,
    InferenceContextFull,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
)
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.projections import readable_occurrence
from perdura.kernel.context.events.subscription_reads import sound_subscription
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    ContextOpened,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    INFERENCE,
    MESSAGE,
    OPERATION,
    RESOURCE,
    RESULT_VERSION,
    WORK_ITEM,
    shown_inference,
)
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
from perdura.kernel.context.work.publications import RESULT_VERSION_PUBLISHED
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.context.work.result_rows import result_version
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import PositionedMessage, StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.display_name import inference_display
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, STEP_STARTED
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    WorkItemId,
)


class ContextActivityReadPort(StoredTitleReads, Protocol):
    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT: ...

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


class _Owner(NamedTuple):
    """The Context a page is of, and where its log stood when it was asked."""

    context_id: ContextId
    position: LogPosition
    opened_message_id: MessageId | None


def _owner(rows: ContextRows) -> _Owner:
    context = rows.context
    return _Owner(context.context_id, rows.position, context.opened_message_id)


@dataclass(frozen=True)
class _MergedPage:
    items: tuple[DashboardWorkActivityItem, ...]
    before: DashboardActivityPosition | None
    more: bool
    lost: dict[ContextId, ContextRuntimeUnavailableError]


class ContextActivityQueries:
    def __init__(
        self, port: ContextActivityReadPort, *, candidate_budget: int = 256
    ) -> None:
        if type(candidate_budget) is not int or candidate_budget < 1:
            raise RuntimeError("Activity candidate budget must be a positive integer")
        self._port = port
        self._candidate_budget = candidate_budget

    @property
    def candidate_budget(self) -> int:
        return self._candidate_budget

    async def receipt_fact_position(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> LogPosition | None:
        located = await self._port.message(call, context_id, message_id)
        return located[0] if located is not None else None

    async def receipt_facts(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        identities: tuple[MessageId, ...],
        *,
        high_water: LogPosition,
        kept: tuple[PositionedMessage, ...] = (),
    ) -> tuple[DashboardWorkActivityItem, ...]:
        """Project the receipt's exact evidence, with identity-indexed reads."""
        facts = _ScopedFacts(self._port, call, context_id)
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
                high_water=high_water,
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
        owner = await self._owner(call, context_id)
        continuation = (
            None
            if cursor is None
            else decode_activity_cursor(
                cursor,
                context_id=context_id,
                filter=filter,
                work_item_id=work_item_id,
                event_id=event_id,
                actual_high_water=owner.position,
                since=since,
                until=until,
            )
        )
        high_water = (
            owner.position
            if continuation is None
            else LogPosition(continuation.source_high_water)
        )
        before = None if continuation is None else continuation.before
        creation = await self._creation(call, owner, high_water)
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
        merged = _MergedPage((), None, False, {})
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
            if context_id in merged.lost:
                raise merged.lost[context_id]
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
        entries = {
            entry.intent.context_id: entry
            for entry in directory.entries
            if entry.phase is ContextProvisioningPhase.READY
        }
        eligible = set(entries)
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
        frozen = (
            {}
            if cursor is None
            else {source.context_id: source.high_water for source in cursor.sources}
        )
        lost: dict[ContextId, ContextRuntimeUnavailableError] = {}
        for owner in requested:
            try:
                position = (await self._owner(call, owner)).position
            except ContextRuntimeUnavailableError as error:
                lost[owner] = error
                if cursor is not None:
                    # The vector stays as frozen: it may open for a later page.
                    sources.append(
                        DashboardActivitySource(
                            context_id=owner, high_water=frozen[owner]
                        )
                    )
                continue
            high_water = int(position) if cursor is None else frozen[owner]
            if high_water > position:
                raise ValueError(
                    "Activity cursor exceeds its authorized high-water; refresh the timeline"
                )
            sources.append(
                DashboardActivitySource(context_id=owner, high_water=high_water)
            )
        source_vector = tuple(sources)
        merged = await self._merge(
            call,
            tuple(source for source in sources if source.context_id not in lost),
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
        lost.update(merged.lost)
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
            unavailable=tuple(
                [
                    await unavailable_context(self._port, call, entries[owner], error)
                    for owner, error in lost.items()
                ]
            ),
        )

    async def _merge(
        self,
        call: BoundaryCallContext,
        sources: tuple[DashboardActivitySource, ...],
        *,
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
        lost: dict[ContextId, ContextRuntimeUnavailableError] = {}
        for source in sources:
            try:
                streams = await self._candidate_streams(
                    call,
                    source,
                    filter,
                    before,
                    include_creation=source.context_id in creation_owners,
                    since=since,
                    until=until,
                )
            except ContextRuntimeUnavailableError as error:
                lost[source.context_id] = error
                continue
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
            source.context_id: _ScopedFacts(self._port, call, source.context_id)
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
            if owner in lost:
                continue
            try:
                projected = await project_activity_fact(
                    positioned,
                    context_id=owner,
                    high_water=high_waters[owner],
                    facts=facts[owner],
                )
            except ContextRuntimeUnavailableError as error:
                lost[owner] = error
                continue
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
        return _MergedPage(tuple(items), last, consumed < len(remaining), lost)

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

    async def _owner(self, call: BoundaryCallContext, context_id: ContextId) -> _Owner:
        owner = await self._port.read(call, context_id, _owner)
        if owner.context_id != context_id:
            raise RuntimeError("Activity read returned another Context")
        return owner

    async def _creation(
        self, call: BoundaryCallContext, held: _Owner, high_water: LogPosition
    ) -> DashboardWorkActivityItem | None:
        owner, _, identity = held
        if identity is None:
            return None
        creation = await self._port.message(call, owner, identity)
        if creation is None:
            raise RuntimeError("Known Context opening fact is missing")
        position, schema, message = creation
        if (
            type(position) is not int
            or type(schema) is not int
            or position < 1
            or position > held.position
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
                facts=_ScopedFacts(self._port, call, owner),
            )
        except ValueError as error:
            raise RuntimeError("Stored Context opening fact is invalid") from error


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


class _Returned(NamedTuple):
    """What the rows say of an Inference that ended."""

    name: str
    admission: InferenceAdmission
    changed_items: tuple[WorkItemRecord, ...]
    # The versions its Run delivered, and the completions its code committed.
    version_ids: tuple[MessageId, ...]
    completion_ids: tuple[MessageId, ...]


def _returned(rows: RowReader, run_id: InferenceAddress) -> _Returned | None:
    try:
        admission = require_inference(rows, run_id)
    except StoredRowInvalid as damage:
        if damage.kind != INFERENCE.name:
            raise
        return None
    released = admission.origin.run_id
    changed: dict[WorkItemId, None] = {}
    completions: list[MessageId] = []
    for record in rows.where(
        CODE_RUN_RECORD, "inference", str(admission.origin.operation_id)
    ):
        if released is not None:
            changed.update(dict.fromkeys(_items_of_step(rows, record)))
        if record.claim_id is None:
            continue
        for operation in rows.where(OPERATION, "claim", str(record.claim_id)):
            if (identity := operation_work_item_id(operation)) is not None:
                changed[identity] = None
            if released is None and work_change(operation) is WorkOperation.COMPLETE:
                # The operation commits its completion under this id.
                completions.append(
                    derive_message_id(
                        derive_syscall_command_id(
                            operation.operation_id, WorkOperation.COMPLETE.value
                        ),
                        0,
                    )
                )
    return _Returned(
        name=inference_display(rows, admission).name,
        admission=admission,
        changed_items=tuple(
            item
            for identity in changed
            if (item := rows.get(WORK_ITEM, str(identity))) is not None
        ),
        version_ids=()
        if released is None
        else tuple(
            row.version.ref.version_id
            for row in rows.where(RESULT_VERSION, "legacy_run", str(released))
        ),
        completion_ids=tuple(completions),
    )


def _items_of_step(rows: RowReader, record: CodeRunRecord) -> Iterator[WorkItemId]:
    """The WorkItems that name a Step a released build ran as their activity."""

    for identity in record.work_item_ids:
        item = rows.get(WORK_ITEM, str(identity))
        if item is not None and str(record.code_run_id) in item.activity_step_ids:
            yield identity


def _versions_written_at(
    rows: RowReader, refs: tuple[ResultVersionRef, ...], at: OccurredAt
) -> frozenset[MessageId]:
    """The versions this completion wrote; a file it left unchanged names an earlier."""

    return frozenset(
        ref.version_id
        for ref in refs
        if (held := result_version(rows, ref.version_id)) is not None
        and held.version.occurred_at == at
    )


type _Asked = DashboardWorkActivityTrigger | MessageId


def _first_asker(rows: RowReader, admission: InferenceAdmission) -> _Asked:
    """What first asked for an Inference, through the CodeRuns that woke it.

    The Message that says it, when only the log holds what it is.
    """

    if admission.maintenance:
        return DashboardWorkActivityTrigger.MAINTENANCE
    seen: set[OperationId] = set()
    while admission.origin.operation_id not in seen:
        seen.add(admission.origin.operation_id)
        if admission.communication_origin is not None:
            return DashboardWorkActivityTrigger.MESSAGE
        wake = admission.origin.input_message_id
        if rows.get(MESSAGE, str(wake)) is not None:
            return DashboardWorkActivityTrigger.MESSAGE
        ended = rows.where(CODE_RUN_RECORD, "settled", str(wake))
        if not ended:
            return wake
        following = _asker_of_code(rows, ended[-1])
        if not isinstance(following, InferenceAdmission):
            return following
        admission = following
    return DashboardWorkActivityTrigger.WORK_ITEM


def _asker_of_code(
    rows: RowReader, record: CodeRunRecord
) -> InferenceAdmission | DashboardWorkActivityTrigger:
    """Who ran this code: the event its subscription watches, or an Inference."""

    if record.subscription_id is not None:
        held = sound_subscription(rows, record.subscription_id)
        return (
            DashboardWorkActivityTrigger.WORK_ITEM
            if held is None
            else _EVENT_TRIGGERS[held.subscription.source.kind]
        )
    admission = (
        None
        if record.inference_id is None
        else rows.sound_row(INFERENCE, str(record.inference_id))
    )
    return DashboardWorkActivityTrigger.WORK_ITEM if admission is None else admission


@dataclass(frozen=True)
class _ScopedFacts:
    """What the rows and the log of one Context say about its facts."""

    port: ContextActivityReadPort
    call: BoundaryCallContext
    context_id: ContextId

    async def _ask[AnswerT](self, question: Callable[[RowReader], AnswerT]) -> AnswerT:
        return await self.port.read(self.call, self.context_id, question)

    async def message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        if context_id != self.context_id:
            raise RuntimeError("Activity association requested another Context")
        return await self.port.message(self.call, context_id, message_id)

    async def work_goal(self, work_item_id: WorkItemId) -> str | None:
        item = await self._ask(lambda rows: rows.get(WORK_ITEM, str(work_item_id)))
        return None if item is None else item.goal

    async def requested_task(self, refs: tuple[MessageId, ...]) -> str | None:
        """What the Message that asked for a WorkItem says."""

        for ref in refs:
            asked = await self.posted_message(ref)
            if asked is not None and isinstance(asked.content, TextMessageContent):
                return asked.content.text
        return None

    async def inference_wake_message_id(
        self, run_id: InferenceAddress
    ) -> MessageId | None:
        admission = await self._ask(lambda rows: shown_inference(rows, run_id))
        return None if admission is None else admission.origin.input_message_id

    async def code_run(self, code_run_id: str) -> CodeRunFact | None:
        return await self._ask(lambda rows: find_code_run(rows, code_run_id))

    async def work_change_source(
        self, work_item_id: WorkItemId, name: MessageName, recorded_at: OccurredAt
    ) -> CodeRunFact | None:
        """The CodeRun whose Operation was changing a WorkItem at one instant."""

        def source(rows: RowReader) -> CodeRunFact | None:
            for operation in rows.where(OPERATION, "changes_work", str(work_item_id)):
                if (
                    _WORK_CHANGE_NAMES.get(operation.request.name) == name
                    and isinstance(operation.origin, CodeRunOperationOrigin)
                    and operation.terminal_at is not None
                    and operation.requested_at <= recorded_at <= operation.terminal_at
                ):
                    claim = str(operation.origin.claim_message_id)
                    for record in rows.where(CODE_RUN_RECORD, "claim", claim):
                        return listed_code_run_fact(rows, record)
            return None

        return await self._ask(source)

    async def waits_for_code(
        self, inference_id: OperationId, recorded_at: OccurredAt
    ) -> bool:
        return await self._ask(
            lambda rows: any(
                record.settled_at is None or record.settled_at > recorded_at
                for record in rows.where(
                    CODE_RUN_RECORD, "inference", str(inference_id)
                )
            )
        )

    async def event_source_kind(
        self, message_id: MessageId, event_id: SubscriptionId
    ) -> EventSourceKind | None:
        """The kind of what occurred, or of its trigger when that row is damaged."""

        def kind(rows: RowReader) -> EventSourceKind | None:
            occurrence = readable_occurrence(rows, message_id)
            if isinstance(occurrence, EventOccurrence):
                return occurrence.source.kind
            record = sound_subscription(rows, event_id)
            return None if record is None else record.subscription.source.kind

        return await self._ask(kind)

    async def event_source(
        self, event_id: SubscriptionId
    ) -> TimerEventSource | FileEventSource | None:
        record = await self._ask(lambda rows: sound_subscription(rows, event_id))
        source = None if record is None else record.subscription.source
        return (
            source if isinstance(source, TimerEventSource | FileEventSource) else None
        )

    async def resource_media_type(self, resource_id: ResourceId) -> str | None:
        record = await self._ask(lambda rows: rows.get(RESOURCE, str(resource_id)))
        return None if record is None else str(record.media_type)

    async def posted_message(
        self, message_id: MessageId
    ) -> PostedCommunicationMessage | None:
        return await self._ask(lambda rows: rows.get(MESSAGE, str(message_id)))

    async def request_handling(
        self, message_id: MessageId, content: InteractionRequestContent
    ) -> InteractionRequestLifecycleView:
        return await self._ask(lambda rows: card_lifecycle(rows, content, message_id))

    async def returned_inference(
        self, run_id: InferenceAddress, position: LogPosition
    ) -> tuple[str, DashboardWorkActivityTrigger, bool, int] | None:
        returned = await self._ask(lambda rows: _returned(rows, run_id))
        if returned is None:
            return None
        result_ids: set[MessageId] = set()
        for version_id in returned.version_ids:
            published = await self.message(self.context_id, version_id)
            if published is not None and published[0] <= position:
                result_ids.add(version_id)
        for completion_id in returned.completion_ids:
            result_ids |= await self._completed(completion_id, position)
        if returned.admission.origin.run_id is not None:
            for item in returned.changed_items:
                for head in item.results:
                    if await self._completed_by(head.message_id, run_id, position):
                        result_ids.add(head.message_id)
        return (
            returned.name,
            await self._trigger(returned.admission),
            bool(result_ids or returned.changed_items),
            len(result_ids),
        )

    async def _completed(
        self, completion_id: MessageId, position: LogPosition
    ) -> frozenset[MessageId]:
        """The versions one completion wrote, once it was committed."""

        completed = await self.message(self.context_id, completion_id)
        if completed is None or completed[0] > position:
            return frozenset()
        payload, at = completed[2].data, completed[2].meta.at
        if not isinstance(payload, WorkCompleted) or payload.publication is None:
            return frozenset()
        refs = payload.publication.refs
        return await self._ask(lambda rows: _versions_written_at(rows, refs, at))

    async def _completed_by(
        self, completion_id: MessageId, run_id: InferenceAddress, position: LogPosition
    ) -> bool:
        """Whether a Run of a released build committed this completion."""

        completed = await self.message(self.context_id, completion_id)
        return (
            completed is not None
            and completed[0] <= position
            and isinstance(completed[2].data, WorkCompleted)
            and str(completed[2].data.run_id) == run_id
        )

    async def _trigger(
        self, admission: InferenceAdmission
    ) -> DashboardWorkActivityTrigger:
        """What first asked for an Inference, by the rows and then by the log."""

        seen: set[MessageId] = set()
        while True:
            start = admission
            asked = await self._ask(lambda rows, start=start: _first_asker(rows, start))
            if isinstance(asked, DashboardWorkActivityTrigger):
                return asked
            if asked in seen:
                return DashboardWorkActivityTrigger.WORK_ITEM
            seen.add(asked)
            wake = await self.message(self.context_id, asked)
            payload = None if wake is None else wake[2].data
            if isinstance(payload, MessagePosted):
                return DashboardWorkActivityTrigger.MESSAGE
            if isinstance(payload, EventFired):
                kind = await self.event_source_kind(asked, payload.subscription_id)
                return (
                    DashboardWorkActivityTrigger.WORK_ITEM
                    if kind is None
                    else _EVENT_TRIGGERS[kind]
                )
            following = await self._ask(
                lambda rows, payload=payload: _asker_of_wake(rows, payload)
            )
            if not isinstance(following, InferenceAdmission):
                return following
            admission = following

    async def work_item_ids(
        self, fact: CodeRunFact, high_water: LogPosition
    ) -> tuple[WorkItemId, ...]:
        """The WorkItems a CodeRun served, and those it changed by high water."""

        identities = list(fact.work_item_ids)
        for operation in await self._ask(lambda rows: code_run_operations(rows, fact)):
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


def _asker_of_wake(
    rows: RowReader, payload: object
) -> InferenceAdmission | DashboardWorkActivityTrigger:
    """The Inference whose full context, or whose code, woke another one."""

    if isinstance(payload, InferenceContextFull):
        full = rows.sound_row(INFERENCE, str(payload.inference_origin.operation_id))
        return DashboardWorkActivityTrigger.WORK_ITEM if full is None else full
    if not isinstance(payload, CodeRunSettled | CodeRunStillRunning):
        return DashboardWorkActivityTrigger.WORK_ITEM
    record = rows.get(CODE_RUN_RECORD, str(payload.code_run_id))
    return (
        DashboardWorkActivityTrigger.WORK_ITEM
        if record is None
        else _asker_of_code(rows, record)
    )


def _within(recorded_at: float, since: float | None, until: float | None) -> bool:
    return (since is None or recorded_at >= since) and (
        until is None or recorded_at < until
    )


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
