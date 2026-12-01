"""Activity use cases preserve one frozen scope while consuming bounded facts."""

import json
from base64 import b64decode, urlsafe_b64encode

import pytest
from helpers.context_execution import bind_responsible, responsible_descriptor
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.resource_attachment import SubmittedResource
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityCreationEvidence,
    DashboardWorkActivityFilter,
    DashboardWorkActivityKind,
    DashboardWorkActivityResultSubmission,
    DashboardWorkActivityStep,
)
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    ContextOpened,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_COMPLETED
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkResultVersion,
    WorkWaitResolved,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkState
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.admission_wait_facts import admission_wait_id
from perdura.kernel.run.commands import RunReturn
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
    StepStarted,
    WaitResolutionAtAdmission,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.messages import SYSCALL_SUCCEEDED, SyscallSucceeded
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    ResourceId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
    WorkItemId,
)

OWNER = ContextId("work")
CALL = BoundaryCallContext(
    request_id=RequestId("activity"),
    principal_id=PrincipalId("reader"),
    capabilities=frozenset(),
    source_plane=BoundarySourcePlane.DASHBOARD,
    trace_context=BoundaryTraceContext(),
)


def submission(seq: int, at: float, *, version: int = 1) -> PositionedMessage:
    return fact(
        seq,
        at,
        WORK_COMPLETED,
        WorkCompleted(
            work_item_id=WorkItemId("result-work"),
            result=WorkResultVersion(
                version=version,
                goal="Publish a result",
                done_when=None,
                title=f"Result {seq}",
                resources=(
                    SubmittedResource(
                        resource_id=ResourceId("result-body"), name="result.md"
                    ),
                ),
            ),
        ),
    )


def fact(
    seq: int,
    at: float,
    name: MessageName,
    payload: WorkCompleted
    | ContextOpened
    | MessagePosted
    | StepStarted
    | StepExitRecorded
    | SyscallSucceeded,
) -> PositionedMessage:
    return (
        LogPosition(seq),
        SchemaVersion(1),
        Message(
            meta=MessageMeta(
                id=MessageId(f"m{seq}"),
                name=name,
                at=OccurredAt(at),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
            ),
            data=payload,
        ),
    )


def opening(seq: int = 1, at: float = 1000) -> PositionedMessage:
    return fact(
        seq,
        at,
        CONTEXT_OPENED,
        ContextOpened(
            context_id=OWNER,
            provisioning_message_id=MessageId("provisioned"),
            responsible_endpoint_id=context_endpoint_id(str(OWNER)),
        ),
    )


def ordinary(seq: int) -> PositionedMessage:
    return fact(
        seq,
        float(seq),
        MESSAGE_POSTED,
        MessagePosted(
            channel_id=ChannelId("channel"),
            sender_endpoint_id=context_endpoint_id(str(OWNER)),
            content=TextMessageContent(
                kind=MessageContentKind.TEXT, text="Ordinary communication"
            ),
            attachments=(),
            origin=None,
        ),
    )


class IndexedFacts:
    def __init__(
        self, *rows: PositionedMessage, opened: MessageId | None = None
    ) -> None:
        self.rows = list(rows)
        self.opened = opened
        self.layer = AgentRole.PERSONAL
        self.steps: tuple[StepProjection, ...] = ()
        self.return_origin: RunCommunicationOrigin | None = None
        self.has_return = False
        self.high_water = max((row[0] for row in rows), default=LogPosition(0))
        self.snapshot_count = 0
        self.page_sizes: list[int] = []
        self.exact_reads: list[MessageId] = []
        self.denied = False
        self.foreign_snapshot = False
        self.bad_page: tuple[PositionedMessage, ...] | None = None
        self.exact_override: PositionedMessage | None = None

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        raise NotImplementedError("This fixture exercises exact Context reads")

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        self.snapshot_count += 1
        if self.denied:
            raise PermissionError("Read denied")
        state = ContextState(
            record=ContextRecord(
                context_id=ContextId("foreign")
                if self.foreign_snapshot
                else context_id,
                parent_context_id=None,
                layer=self.layer,
                title="Work",
                goal="Goal",
                opened_message_id=self.opened,
            ),
            log_position=self.high_water,
        )
        if self.has_return:
            state = bind_responsible(state)
            descriptor = responsible_descriptor(context_id)
            run = RunRecord(
                invocation=RunInvocation(
                    context_id=context_id,
                    run_id=RunId("run"),
                    operation_id=OperationId("operation"),
                    communication_origin=self.return_origin,
                ),
                permission_goal_epoch=0,
                responsible_endpoint_id=context_endpoint_id(context_id),
                driver=descriptor.driver,
                configuration=resolve_context(ContextLineage(nodes=(state.record,))),
                phase=RunPhase.SUCCEEDED,
                system_recovery_ceiling=0,
            )
            state = state.model_copy(update={"runs": (run,)})
        return state.model_copy(update={"steps": self.steps}) if self.steps else state

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        self.exact_reads.append(message_id)
        if self.exact_override is not None:
            return self.exact_override
        return next((row for row in self.rows if row[2].meta.id == message_id), None)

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
    ) -> tuple[PositionedMessage, ...]:
        self.page_sizes.append(limit)
        if self.bad_page is not None:
            return self.bad_page
        candidates = [
            row
            for row in self.rows
            if row[2].meta.name == name
            and (
                not only_admission_wait_anchors
                or (
                    isinstance(row[2].data, StepStarted)
                    and row[2].data.wait_resolutions
                )
            )
            and row[0] <= high_water
            and (before is None or (row[2].meta.at, row[0]) < before)
            and (not_before is None or row[2].meta.at >= not_before)
        ]
        return tuple(
            sorted(candidates, key=lambda row: (row[2].meta.at, row[0]), reverse=True)[
                :limit
            ]
        )


async def pages(
    query: ContextActivityQueries,
    *,
    filter: DashboardWorkActivityFilter = DashboardWorkActivityFilter.ALL,
    limit: int = 2,
) -> list[MessageId]:
    identities: list[MessageId] = []
    cursor = None
    for _ in range(30):
        page = await query.page(CALL, OWNER, filter=filter, cursor=cursor, limit=limit)
        identities.extend(item.message_id for item in page.items)
        cursor = page.next_cursor
        if cursor is None:
            return identities
    pytest.fail("Bounded activity pagination did not terminate")


@pytest.mark.anyio
async def test_activity_pages_resume_between_the_step_and_its_wait_slots() -> None:
    anchor = MessageId("m2")
    step = StepProjection(
        context_id=OWNER,
        run_id=RunId("run"),
        step_id=StepId("step"),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=anchor,
        started_at=OccurredAt(2),
        inbox_message_ids=(),
    )
    slots = tuple(
        WaitResolutionAtAdmission(
            caused_by=MessageId("fire"),
            data=WorkWaitResolved(
                work_item_id=WorkItemId(f"work-{index}"),
                registration_id=MessageId(f"registration-{index}"),
                resolution_ids=(MessageId("fire"),),
                wake_reason=WorkWaitWakeReason.MATCHING_MESSAGE,
            ),
        )
        for index in range(2)
    )
    port = IndexedFacts(
        fact(2, 2, STEP_STARTED, StepStarted(step=step, wait_resolutions=slots))
    )
    port.steps = (step,)
    query = ContextActivityQueries(port, candidate_budget=1)
    wait_ids = [admission_wait_id(anchor, index) for index in (1, 0)]
    assert await pages(query, limit=1) == [anchor, *wait_ids]
    assert (
        await pages(query, filter=DashboardWorkActivityFilter.WORK, limit=1) == wait_ids
    )


@pytest.mark.anyio
async def test_recorded_time_order_survives_equal_and_decreasing_clocks_and_creation_is_last() -> (
    None
):
    port = IndexedFacts(
        opening(),
        submission(2, 30),
        submission(3, 30),
        submission(4, 10),
        opened=MessageId("m1"),
    )
    assert await pages(ContextActivityQueries(port), limit=1) == [
        MessageId("m3"),
        MessageId("m2"),
        MessageId("m4"),
        MessageId("m1"),
    ]
    assert port.snapshot_count == 4


@pytest.mark.anyio
async def test_filtered_candidates_advance_empty_pages_with_a_finite_budget() -> None:
    port = IndexedFacts(submission(1, 1), *(ordinary(index) for index in range(2, 9)))
    query = ContextActivityQueries(port, candidate_budget=2)
    first = await query.page(CALL, OWNER, limit=1)
    assert first.items == ()
    assert first.next_cursor is not None
    assert await pages(query) == [MessageId("m1")]
    assert max(port.page_sizes) == 3


@pytest.mark.anyio
async def test_cursor_freezes_high_water_while_newer_facts_arrive() -> None:
    port = IndexedFacts(submission(1, 1), submission(2, 2), submission(3, 3))
    query = ContextActivityQueries(port)
    first = await query.page(
        CALL, OWNER, filter=DashboardWorkActivityFilter.RESULTS, limit=1
    )
    port.rows.append(submission(4, 100))
    port.high_water = LogPosition(4)
    second = await query.page(
        CALL,
        OWNER,
        filter=DashboardWorkActivityFilter.RESULTS,
        cursor=first.next_cursor,
        limit=10,
    )
    assert second.source_high_water == 3
    assert [item.message_id for item in second.items] == [
        MessageId("m2"),
        MessageId("m1"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "filter, expected",
    [
        (DashboardWorkActivityFilter.WORK, [MessageId("m2"), MessageId("m1")]),
        (DashboardWorkActivityFilter.RESULTS, [MessageId("m2")]),
        (DashboardWorkActivityFilter.DECISIONS, []),
    ],
)
async def test_filter_excludes_unrelated_facts_and_creation_uses_exact_pointer(
    filter: DashboardWorkActivityFilter, expected: list[MessageId]
) -> None:
    port = IndexedFacts(opening(), submission(2, 2), opened=MessageId("m1"))
    assert await pages(ContextActivityQueries(port), filter=filter) == expected


@pytest.mark.anyio
async def test_missing_creation_pointer_does_not_invent_an_anchor() -> None:
    assert await pages(ContextActivityQueries(IndexedFacts(submission(2, 2)))) == [
        MessageId("m2")
    ]


@pytest.mark.anyio
async def test_cursor_is_bound_to_context_filter_and_real_high_water() -> None:
    port = IndexedFacts(submission(1, 1), submission(2, 2))
    query = ContextActivityQueries(port)
    first = await query.page(CALL, OWNER, limit=1)
    assert first.next_cursor is not None
    with pytest.raises(ValueError):
        await query.page(CALL, ContextId("foreign"), cursor=first.next_cursor)
    with pytest.raises(ValueError):
        await query.page(
            CALL,
            OWNER,
            filter=DashboardWorkActivityFilter.RESULTS,
            cursor=first.next_cursor,
        )
    port.high_water = LogPosition(1)
    with pytest.raises(ValueError):
        await query.page(CALL, OWNER, cursor=first.next_cursor)


@pytest.mark.anyio
@pytest.mark.parametrize("cursor", ["", "garbage", "wa2.!!!!"])
async def test_malformed_client_cursor_is_validation_error(cursor: str) -> None:
    with pytest.raises(ValueError):
        await ContextActivityQueries(IndexedFacts()).page(CALL, OWNER, cursor=cursor)


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [0, -1, True, 1001])
async def test_invalid_client_limit_is_validation_error(limit: int) -> None:
    with pytest.raises(ValueError):
        await ContextActivityQueries(IndexedFacts()).page(CALL, OWNER, limit=limit)


@pytest.mark.anyio
async def test_authorization_denial_propagates_and_stored_owner_mismatch_is_internal_error() -> (
    None
):
    port = IndexedFacts()
    port.denied = True
    with pytest.raises(PermissionError):
        await ContextActivityQueries(port).page(CALL, OWNER)
    port.denied = False
    port.foreign_snapshot = True
    with pytest.raises(RuntimeError):
        await ContextActivityQueries(port).page(CALL, OWNER)


@pytest.mark.anyio
async def test_malformed_stored_page_is_internal_error() -> None:
    port = IndexedFacts(submission(1, 1), submission(2, 2))
    port.bad_page = (submission(1, 1), submission(2, 2))
    with pytest.raises(RuntimeError):
        await ContextActivityQueries(port).page(CALL, OWNER)


@pytest.mark.anyio
async def test_cursor_rejects_changed_projection_version_and_ordering() -> None:
    query = ContextActivityQueries(IndexedFacts(submission(1, 1), submission(2, 2)))
    first = await query.page(CALL, OWNER, limit=1)
    assert first.next_cursor is not None
    prefix, encoded = first.next_cursor.split(".", 1)
    payload = json.loads(
        b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
    )
    for field, value in (("projection_version", 99), ("ordering", "seq_desc")):
        changed = {**payload, field: value}
        cursor = (
            prefix
            + "."
            + urlsafe_b64encode(json.dumps(changed).encode()).decode().rstrip("=")
        )
        with pytest.raises(ValueError):
            await query.page(CALL, OWNER, cursor=cursor)


def continuation(
    *,
    high_water: int = 3,
    before: dict[str, float | int] | None = None,
    phase: str = "merge",
) -> str:
    payload = {
        "context_id": OWNER,
        "filter": "work",
        "projection_version": 3,
        "source_high_water": high_water,
        "ordering": "recorded_time_desc_with_creation_anchor",
        "before": before,
        "phase": phase,
    }
    return "wa3." + urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "phase, high_water", [("merge", 3), ("creation", 3), ("creation", 0)]
)
async def test_every_cursor_phase_requires_a_consumed_candidate(
    phase: str, high_water: int
) -> None:
    port = IndexedFacts(opening(), submission(3, 3), opened=MessageId("m1"))
    with pytest.raises(ValueError):
        await ContextActivityQueries(port).page(
            CALL, OWNER, cursor=continuation(high_water=high_water, phase=phase)
        )


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["merge", "creation"])
async def test_cursor_prefix_before_known_creation_is_a_client_error(
    phase: str,
) -> None:
    port = IndexedFacts(opening(seq=2), submission(3, 3), opened=MessageId("m2"))
    cursor = continuation(
        high_water=1, before={"recorded_at": 1.0, "source_seq": 1}, phase=phase
    )
    with pytest.raises(ValueError):
        await ContextActivityQueries(port).page(CALL, OWNER, cursor=cursor)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "filter, evidence",
    [
        (
            DashboardWorkActivityFilter.ALL,
            DashboardWorkActivityCreationEvidence.UNAVAILABLE,
        ),
        (
            DashboardWorkActivityFilter.WORK,
            DashboardWorkActivityCreationEvidence.UNAVAILABLE,
        ),
        (
            DashboardWorkActivityFilter.RESULTS,
            DashboardWorkActivityCreationEvidence.NOT_APPLICABLE,
        ),
        (
            DashboardWorkActivityFilter.DECISIONS,
            DashboardWorkActivityCreationEvidence.NOT_APPLICABLE,
        ),
    ],
)
async def test_missing_pointer_reports_unavailable_creation_without_hiding_other_facts(
    filter: DashboardWorkActivityFilter, evidence: DashboardWorkActivityCreationEvidence
) -> None:
    port = IndexedFacts(submission(2, 2))
    page = await ContextActivityQueries(port).page(CALL, OWNER, filter=filter)
    assert page.creation_evidence is evidence
    assert [item.message_id for item in page.items] == (
        [MessageId("m2")]
        if filter
        in (
            DashboardWorkActivityFilter.ALL,
            DashboardWorkActivityFilter.WORK,
            DashboardWorkActivityFilter.RESULTS,
        )
        else []
    )


@pytest.mark.anyio
async def test_known_creation_is_read_once_on_each_page_and_reused_for_the_final_anchor() -> (
    None
):
    port = IndexedFacts(
        opening(), submission(2, 2), submission(3, 3), opened=MessageId("m1")
    )
    query = ContextActivityQueries(port)
    first = await query.page(CALL, OWNER, limit=1)
    assert first.creation_evidence is DashboardWorkActivityCreationEvidence.AVAILABLE
    assert port.exact_reads == [MessageId("m1")]
    second = await query.page(CALL, OWNER, cursor=first.next_cursor, limit=10)
    assert second.creation_evidence is DashboardWorkActivityCreationEvidence.AVAILABLE
    assert [item.message_id for item in second.items] == [
        MessageId("m2"),
        MessageId("m1"),
    ]
    assert port.exact_reads == [MessageId("m1"), MessageId("m1")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "defect",
    ["missing", "wrong_id", "wrong_name", "wrong_owner", "wrong_schema", "future"],
)
async def test_known_creation_pointer_corruption_is_refused_before_any_history_page(
    defect: str,
) -> None:
    creation = opening()
    if defect == "wrong_name":
        creation = submission(1, 1)
    elif defect == "wrong_owner":
        creation = fact(
            1,
            1,
            CONTEXT_OPENED,
            ContextOpened(
                context_id=ContextId("foreign"),
                provisioning_message_id=MessageId("provisioned"),
                responsible_endpoint_id=context_endpoint_id("foreign"),
            ),
        )
    elif defect == "wrong_schema":
        creation = (creation[0], SchemaVersion(0), creation[2])
    elif defect == "future":
        creation = (LogPosition(4), creation[1], creation[2])
    port = IndexedFacts(
        submission(2, 2),
        *(() if defect == "missing" else (creation,)),
        opened=MessageId("m1"),
    )
    port.high_water = LogPosition(2)
    if defect == "wrong_id":
        port.exact_override = submission(2, 2)
    with pytest.raises(RuntimeError):
        await ContextActivityQueries(port).page(CALL, OWNER, limit=1)
    assert port.page_sizes == []


class GlobalFacts:
    def __init__(self, *, sparse: bool = False) -> None:
        self.personal = ContextId("personal")
        self.members = [ContextId("work-a"), ContextId("work-b")]
        self.ports = {}
        for owner in self.members:
            rows = (
                (submission(1, 1), *(ordinary(index) for index in range(2, 8)))
                if sparse
                else tuple(submission(index, 10) for index in range(1, 4))
            )
            owned = []
            for position, schema, message in rows:
                data = message.data
                if isinstance(data, WorkCompleted):
                    data = data.model_copy(update={"context_id": owner})
                owned.append(
                    (
                        position,
                        schema,
                        message.model_copy(
                            update={
                                "meta": message.meta.model_copy(
                                    update={
                                        "id": MessageId(f"{owner}:{message.meta.id}")
                                    }
                                ),
                                "data": data,
                            }
                        ),
                    )
                )
            self.ports[owner] = IndexedFacts(*owned)
        self.ports[self.personal] = IndexedFacts()

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return ContextDirectory(
            personal_context_id=self.personal,
            entries=tuple(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=owner,
                        parent_context_id=None
                        if owner == self.personal
                        else self.personal,
                        layer=AgentRole.PERSONAL
                        if owner == self.personal
                        else AgentRole.WORKSPACE,
                        operation_id=OperationId(f"create:{owner}"),
                        title=str(owner),
                        goal="Review",
                        initial_responsible=responsible_descriptor(owner),
                        initial_declarations=ContextDeclarations(
                            settings=ExecutionSettings(user_timezone="UTC")
                        ),
                        parent_endpoint=None
                        if owner == self.personal
                        else responsible_descriptor(self.personal),
                    ),
                    provisioning_message_id=MessageId(f"provision:{owner}"),
                    phase=ContextProvisioningPhase.READY,
                    opened_message_id=MessageId(f"opened:{owner}"),
                )
                for owner in (self.personal, *self.members)
            ),
        )

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self.ports[context_id].snapshot(call, context_id)

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.ports[context_id].message(call, context_id, message_id)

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
    ) -> tuple[PositionedMessage, ...]:
        return await self.ports[context_id].named_time_page(
            call,
            context_id,
            name=name,
            high_water=high_water,
            before=before,
            not_before=not_before,
            limit=limit,
            only_admission_wait_anchors=only_admission_wait_anchors,
        )


@pytest.mark.anyio
async def test_global_equal_time_order_and_high_waters_survive_new_appends() -> None:
    port = GlobalFacts()
    query = ContextActivityQueries(port, candidate_budget=2)
    first = await query.global_page(CALL, limit=1)
    assert first.next_cursor is not None
    owner = ContextId("work-b")
    appended = submission(4, 100)
    position, schema, message = appended
    port.ports[owner].rows.append(
        (
            position,
            schema,
            message.model_copy(
                update={"data": message.data.model_copy(update={"context_id": owner})}
            ),
        )
    )
    port.ports[owner].high_water = LogPosition(4)
    rows = list(first.items)
    cursor = first.next_cursor
    keys = []
    for _ in range(10):
        keys.append(cursor.before.key())
        page = await query.global_page(CALL, cursor=cursor, limit=1)
        assert page.sources == first.sources
        rows.extend(page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    else:
        pytest.fail("Global continuation did not terminate")
    assert keys == sorted(set(keys), reverse=True)
    assert [(row.context_id, row.source_seq) for row in rows] == [
        (ContextId(owner), index)
        for owner in ("work-b", "work-a")
        for index in (3, 2, 1)
    ]
    fresh = await query.global_page(CALL, limit=1)
    assert fresh.items[0].source_seq == 4


@pytest.mark.anyio
async def test_sparse_global_pages_advance_without_claiming_history_exhaustion() -> (
    None
):
    port = GlobalFacts(sparse=True)
    query = ContextActivityQueries(port, candidate_budget=2)
    first = await query.global_page(CALL, limit=1)
    assert first.items == ()
    assert first.next_cursor is not None
    cursor = first.next_cursor
    identities = []
    for _ in range(12):
        page = await query.global_page(CALL, cursor=cursor, limit=1)
        identities.extend(item.message_id for item in page.items)
        if page.next_cursor is None:
            break
        assert page.next_cursor.before.key() < cursor.before.key()
        cursor = page.next_cursor
    else:
        pytest.fail("Sparse global continuation did not terminate")
    assert len(identities) == len(set(identities)) == 2
    assert max(size for owner in port.ports.values() for size in owner.page_sizes) == 3


@pytest.mark.anyio
async def test_global_continuation_reauthorizes_every_frozen_owner() -> None:
    port = GlobalFacts()
    query = ContextActivityQueries(port)
    first = await query.global_page(CALL, limit=1)
    assert first.next_cursor is not None
    port.ports[ContextId("work-a")].denied = True
    with pytest.raises(PermissionError):
        await query.global_page(CALL, cursor=first.next_cursor)
    port.ports[ContextId("work-a")].denied = False
    port.members.remove(ContextId("work-a"))
    with pytest.raises(ValueError, match="refresh"):
        await query.global_page(CALL, cursor=first.next_cursor)


@pytest.mark.anyio
async def test_step_work_association_excludes_success_committed_after_frozen_high_water() -> (
    None
):
    run_id = RunId("run")
    work_id = WorkItemId("review")
    steps = tuple(
        (
            StepProjection(
                context_id=OWNER,
                run_id=run_id,
                step_id=StepId(f"step-{seq}"),
                seq=StepSeq(index),
                attempt=AttemptOrdinal(1),
                started_message_id=MessageId(f"m{seq}"),
                started_at=OccurredAt(seq),
                inbox_message_ids=(),
            )
            for index, seq in enumerate((2, 4))
        )
    )
    operation = OperationRecord(
        operation_id=OperationId("start-review"),
        context_id=OWNER,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=steps[0].step_id),
        request=SyscallRequest(
            name=SyscallName("work.start"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"work_item_id": str(work_id)},
        ),
        request_message_id=MessageId("request"),
        deadline_at=None,
        requested_at=OccurredAt(3),
        phase=OperationPhase.REQUEST_COMMITTED,
    )

    class StepFacts(IndexedFacts):
        def __init__(self) -> None:
            super().__init__(
                *(
                    fact(seq, seq, STEP_STARTED, StepStarted(step=step))
                    for seq, step in zip((2, 4), steps, strict=True)
                )
            )
            self.operation = operation

        async def snapshot(
            self, call: BoundaryCallContext, context_id: ContextId
        ) -> ContextState:
            state = await super().snapshot(call, context_id)
            return state.model_copy(
                update={
                    "steps": steps,
                    "operations": OperationState(operations=(self.operation,)),
                    "work": WorkState(
                        items=(
                            WorkItemRecord(
                                work_item_id=work_id, context_id=OWNER, goal="Review"
                            ),
                        )
                    ),
                }
            )

    port = StepFacts()
    query = ContextActivityQueries(port)
    first = await query.page(
        CALL, OWNER, filter=DashboardWorkActivityFilter.STEPS, limit=1
    )
    assert first.next_cursor is not None
    result = SyscallResult(value={"work_item_id": str(work_id)})
    succeeded = fact(
        5,
        5,
        SYSCALL_SUCCEEDED,
        SyscallSucceeded(operation_id=operation.operation_id, result=result),
    )
    port.rows.append(succeeded)
    port.high_water = LogPosition(5)
    port.operation = operation.model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId("m5"),
            "terminal_at": OccurredAt(5),
            "result": result,
        }
    )
    frozen = await query.page(
        CALL, OWNER, filter=DashboardWorkActivityFilter.STEPS, cursor=first.next_cursor
    )
    assert frozen.source_high_water == 4
    assert len(frozen.items) == 1
    frozen_step = frozen.items[0]
    assert isinstance(frozen_step, DashboardWorkActivityStep)
    assert frozen_step.step_id == steps[0].step_id
    assert frozen_step.work_item_ids == ()
    current = await query.page(CALL, OWNER, filter=DashboardWorkActivityFilter.STEPS)
    current_step = current.items[1]
    assert isinstance(current_step, DashboardWorkActivityStep)
    assert current_step.work_item_ids == (work_id,)


DAY = 86400.0


@pytest.mark.anyio
async def test_a_time_window_bounds_the_feed_before_paging_and_binds_its_cursor() -> (
    None
):
    port = IndexedFacts(
        opening(1, DAY - 10),
        submission(2, DAY - 5),
        submission(3, DAY + 10),
        submission(4, DAY + 20),
        submission(5, DAY + 30),
        submission(6, 2 * DAY),
        opened=MessageId("m1"),
    )
    query = ContextActivityQueries(port)
    identities: list[MessageId] = []
    cursor = None
    for _ in range(10):
        page = await query.page(
            CALL, OWNER, since=DAY, until=2 * DAY, cursor=cursor, limit=1
        )
        identities.extend(item.message_id for item in page.items)
        cursor = page.next_cursor
        if cursor is None:
            break
    else:
        pytest.fail("Windowed activity pagination did not terminate")
    assert identities == [MessageId("m5"), MessageId("m4"), MessageId("m3")]
    first = await query.page(CALL, OWNER, since=DAY, until=2 * DAY, limit=1)
    assert first.next_cursor is not None
    with pytest.raises(ValueError):
        await query.page(
            CALL, OWNER, since=0, until=2 * DAY, cursor=first.next_cursor, limit=1
        )
    with pytest.raises(ValueError):
        await query.page(CALL, OWNER, since=2 * DAY, until=DAY, limit=1)


@pytest.mark.anyio
async def test_briefing_keeps_each_version_committed_inside_the_window() -> None:
    port = IndexedFacts(
        submission(1, 100, version=1),
        submission(2, 200, version=2),
        submission(3, 300, version=3),
    )
    query = ContextActivityQueries(port)
    page = await query.page(
        CALL,
        OWNER,
        filter=DashboardWorkActivityFilter.BRIEFING,
        since=50,
        until=250,
        limit=10,
    )
    assert [item.message_id for item in page.items] == [
        MessageId("m2"),
        MessageId("m1"),
    ]
    assert all(
        isinstance(item, DashboardWorkActivityResultSubmission) for item in page.items
    )
    first = page.items[0]
    assert isinstance(first, DashboardWorkActivityResultSubmission)
    assert first.version == 2
    assert first.result is not None
    assert first.result.resources[0].name == "result.md"
    assert first.result.resources[0].media_type is None
    assert first.result.version == 2
    later = await query.page(
        CALL,
        OWNER,
        filter=DashboardWorkActivityFilter.BRIEFING,
        since=250,
        until=400,
        limit=10,
    )
    assert [item.message_id for item in later.items] == [MessageId("m3")]
    empty = await query.page(
        CALL,
        OWNER,
        filter=DashboardWorkActivityFilter.BRIEFING,
        since=400,
        until=500,
        limit=10,
    )
    assert empty.items == ()
    head = await query.page(
        CALL,
        OWNER,
        filter=DashboardWorkActivityFilter.BRIEFING,
        since=50,
        until=250,
        limit=1,
    )
    assert head.next_cursor is not None
    followed = await query.page(
        CALL,
        OWNER,
        filter=DashboardWorkActivityFilter.BRIEFING,
        since=50,
        until=250,
        cursor=head.next_cursor,
        limit=1,
    )
    assert [item.message_id for item in head.items] == [MessageId("m2")]
    assert [item.message_id for item in followed.items] == [MessageId("m1")]


@pytest.mark.anyio
async def test_a_window_holding_the_opening_fact_keeps_its_creation_anchor() -> None:
    port = IndexedFacts(
        opening(1, DAY + 1), submission(2, DAY + 2), opened=MessageId("m1")
    )
    page = await ContextActivityQueries(port).page(CALL, OWNER, since=DAY, limit=10)
    assert [item.message_id for item in page.items] == [
        MessageId("m2"),
        MessageId("m1"),
    ]


@pytest.mark.anyio
async def test_the_global_window_is_inclusive_below_exclusive_above_and_frozen() -> (
    None
):
    query = ContextActivityQueries(GlobalFacts(), candidate_budget=2)
    assert (await query.global_page(CALL, until=10, limit=10)).items == ()
    first = await query.global_page(CALL, since=10, limit=1)
    assert first.next_cursor is not None
    assert (first.next_cursor.since, first.next_cursor.until) == (10, None)
    rows = list(first.items)
    cursor = first.next_cursor
    for _ in range(10):
        page = await query.global_page(CALL, since=10, cursor=cursor, limit=1)
        rows.extend(page.items)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    else:
        pytest.fail("Windowed global continuation did not terminate")
    assert len(rows) == 6
    with pytest.raises(ValueError):
        await query.global_page(CALL, cursor=first.next_cursor, limit=1)


VALUE = PythonValueRef(python_value_id=PythonValueId("a" * 64))


def goal_return(seq: int, at: float, owner: ContextId) -> PositionedMessage:
    return fact(
        seq,
        at,
        STEP_EXIT_RECORDED,
        StepExitRecorded(
            context_id=owner,
            run_id=RunId("run"),
            step_id=StepId("step"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=VALUE),
                error=None,
            ),
            execution=None,
            transition=RunReturn(value=VALUE),
            phase=RunPhase.SUCCEEDED,
        ),
    )


def returned_step(owner: ContextId) -> StepProjection:
    return StepProjection(
        context_id=owner,
        run_id=RunId("run"),
        step_id=StepId("step"),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("started"),
        started_at=OccurredAt(1),
        inbox_message_ids=(),
    )


@pytest.mark.anyio
async def test_briefing_filters_message_only_returns_and_replies_filter_selects_them() -> (
    None
):
    port = GlobalFacts()
    for owner in (port.personal, *port.members[:1]):
        facts = IndexedFacts(goal_return(1, 10, owner))
        facts.steps = (returned_step(owner),)
        facts.has_return = True
        if owner == port.personal:
            facts.return_origin = RunCommunicationOrigin(
                channel_id=ChannelId("operator"),
                source_context_id=owner,
                message_id=MessageId("question"),
            )
        facts.layer = (
            AgentRole.PERSONAL if owner == port.personal else AgentRole.WORKSPACE
        )
        port.ports[owner] = facts
    query = ContextActivityQueries(port)
    briefing = await query.global_page(
        CALL, filter=DashboardWorkActivityFilter.BRIEFING, limit=50
    )
    assert [
        (item.kind, item.context_id)
        for item in briefing.items
        if item.kind is DashboardWorkActivityKind.GOAL_RETURNED
    ] == [(DashboardWorkActivityKind.GOAL_RETURNED, port.members[0])]
    replies = await query.global_page(
        CALL, filter=DashboardWorkActivityFilter.REPLIES, limit=50
    )
    assert [item.context_id for item in replies.items] == [port.personal]
    everything = await query.global_page(
        CALL, filter=DashboardWorkActivityFilter.WORK, limit=50
    )
    assert {
        item.context_id
        for item in everything.items
        if item.kind is DashboardWorkActivityKind.GOAL_RETURNED
    } == {port.personal, port.members[0]}
