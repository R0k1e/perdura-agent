"""Search reads exact retained execution records under its original caller."""

from collections.abc import Mapping
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.upgraded_history import upgraded_state
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    parse_context_request,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.search_plane import SearchPlane
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    NotFoundBoundaryError,
)
from perdura.app.code_run_queries import CodeRunQueries
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_reads import ContextAgentReads
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
    ContextExecutionMessages,
)
from perdura.app.context_host_operations import ContextHostOperations
from perdura.app.context_search import ContextHistorySearch
from perdura.contracts.dashboard.code_runs import DashboardCodeRunStatus
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.runtime_context import (
    RecordedStepRuntimeContext,
    StepContextBinding,
    StepDashboardBinding,
    StepRuntimeContext,
)
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from pydantic import ValidationError

CTX = ContextId("research")
RUN = RunId("first")
CALLER = ContextCaller(context_id=CTX, run_id=RUN, operation_id=OperationId("search"))


def _state(
    count: int,
    *,
    context_id: ContextId = CTX,
    parent: ContextRecord | None = None,
    printed: Mapping[int, str] | None = None,
) -> ContextState:
    run_ids = (
        (RUN, RunId("second"))
        if context_id == CTX
        else (RunId(f"{context_id}:first"), RunId(f"{context_id}:second"))
    )
    first_run = run_ids[0]
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None if parent is None else parent.context_id,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                title="Research",
                instructions="Read",
                opened_message_id=MessageId("opened"),
            ),
        )
    )
    lineage = ContextLineage(
        nodes=(state.record,) if parent is None else (parent, state.record)
    )
    for run_id in run_ids:
        state = admit_run(
            state,
            RunInvocation(
                context_id=context_id,
                run_id=run_id,
                operation_id=OperationId(str(run_id)),
            ),
            lineage,
            configuration=resolve_context(lineage),
            responsible=read_responsible(state),
            system_recovery_ceiling=3,
        )
    steps: list[StepProjection] = []
    for index in range(count):
        step_id = StepId(
            f"step-{index}" if context_id == CTX else f"{context_id}:step-{index}"
        )
        output = StepOutput(value=None)
        runtime = StepRuntimeContext(
            context_id=context_id,
            run_id=first_run,
            step_id=step_id,
            endpoint_id=context_endpoint_id(context_id),
            step=StepSeq(index),
            context=StepContextBinding(
                revision=ContextRevision(context_id=context_id, revision=0),
                instructions="Read",
            ),
            started_at=OccurredAt(1),
            dashboard=StepDashboardBinding(
                session_id="session",
                channel_id="dashboard",
                context_id=context_id,
                owner_context_id=context_id,
                status="active",
                display_name="You",
            ),
        )
        execution = StepExecutionRecord(
            execution_ms=0.0,
            runtime_context=RecordedStepRuntimeContext.record(runtime),
            canonical_code="vendor = onboard_vendor()",
            intent_summary="Onboard the vendor",
            execution_result=output,
            text_output="" if printed is None else printed[index],
        )
        steps.append(
            StepProjection(
                context_id=context_id,
                run_id=first_run,
                step_id=step_id,
                seq=StepSeq(index),
                attempt=AttemptOrdinal(1),
                started_message_id=MessageId(f"start-{index}"),
                started_at=OccurredAt(1),
                inbox_message_ids=(),
                execution=execution,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED, output=output, error=None
                ),
                terminal_message_id=MessageId(f"done-{index}"),
                terminal_at=OccurredAt(2),
            )
        )
    runs = tuple(
        run.model_copy(update={"step_ids": tuple(step.step_id for step in steps)})
        if run.invocation.run_id == first_run
        else run
        for run in state.runs
    )
    return upgraded_state(
        state.model_copy(update={"runs": runs, "steps": tuple(steps)})
    )


class _History:
    def __init__(self, state: ContextState) -> None:
        self.state = state
        self.calls: list[tuple[ContextCaller, ContextId]] = []

    async def search_snapshot(
        self, caller: ContextCaller, context_id: ContextId
    ) -> ContextState:
        self.calls.append((caller, context_id))
        if context_id != CTX:
            raise ContextAccessDenied("No resource grant for requested Context")
        return self.state

    async def get_message(self, context_id: ContextId, message_id: MessageId) -> None:
        raise AssertionError("A released CodeRun is searched from current state")


def _history_reads(
    source: ContextState,
    target: ContextState,
) -> ContextAgentReads:
    access = MagicMock(spec=ContextExecutionAccess)
    access.validate_call = AsyncMock(return_value=source)
    messages = MagicMock(spec=ContextExecutionMessages)

    async def recorded(context_id, message_id):
        assert context_id == target.record.context_id
        order = [record.settled_message_id for record in target.code_runs.records]
        return LogPosition(order.index(message_id) + 1), SchemaVersion(1), MagicMock()

    messages.get_message = recorded

    async def authorized_target(caller, context_id, access_level):
        assert caller.context_id == source.record.context_id
        assert context_id == target.record.context_id
        return target

    access.target = authorized_target
    return ContextAgentReads(
        access=access,
        messages=messages,
        coordinator=ContextAdmissionCoordinator(),
        directory=ContextDirectory,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [ContextHostOperation.HISTORY, ContextHostOperation.SEARCH], ids=str
)
async def test_history_and_search_reach_every_released_code_run(
    operation,
) -> None:
    state = _state(4)
    reads = _history_reads(state, state)
    if operation is ContextHostOperation.HISTORY:
        result = await reads.history(
            CALLER, context_id=CTX, limit=10, step_seq=None, arguments={}
        )
        assert [row["step"] for row in result["items"]] == [0, 1, 2, 3]
        earlier = await reads.history(
            CALLER, context_id=CTX, limit=1, step_seq=0, arguments={}
        )
        assert [row["step"] for row in earlier["items"]] == [0]
    else:
        result = await reads.search(
            CALLER,
            context_id=CTX,
            query="onboard_vendor",
            plane=SearchPlane.CODE,
            limit=None,
            arguments={},
        )
        assert [row["code_run_id"] for row in result["items"]] == [
            "step-0",
            "step-1",
            "step-2",
            "step-3",
        ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [ContextHostOperation.HISTORY, ContextHostOperation.SEARCH], ids=str
)
async def test_parent_history_does_not_compare_child_code_run_numbers(
    operation,
) -> None:
    parent = _state(1)
    child = _state(1, context_id=ContextId("child"), parent=parent.record)
    (own,), (other,) = parent.code_runs.records, child.code_runs.records
    assert own.seq == other.seq
    assert own.code_run_id != other.code_run_id
    reads = _history_reads(parent, child)

    if operation is ContextHostOperation.HISTORY:
        result = await reads.history(
            CALLER,
            context_id=child.record.context_id,
            limit=10,
            step_seq=0,
            arguments={},
        )
    else:
        result = await reads.search(
            CALLER,
            context_id=child.record.context_id,
            query="onboard_vendor",
            plane=SearchPlane.CODE,
            limit=None,
            arguments={},
        )
    assert result["n"] == 1


@pytest.mark.anyio
async def test_code_search_preserves_exact_origin_and_optional_limit() -> None:
    history = _History(_state(12))
    search = ContextHistorySearch(history)
    whole = await search.search(
        caller=CALLER,
        context_id=CTX,
        query="onboard_vendor",
        plane=SearchPlane.CODE,
        limit=None,
    )
    window = await search.search(
        caller=CALLER,
        context_id=CTX,
        query="onboard_vendor",
        plane=SearchPlane.CODE,
        limit=3,
    )
    assert whole["n"] == 12
    assert window["n"] == 3
    assert [item["code_run_id"] for item in window["items"]] == [
        "step-0",
        "step-1",
        "step-2",
    ]
    assert window["items"][0]["context_id"] == CTX


@pytest.mark.anyio
async def test_search_never_infers_descendant_authority() -> None:
    search = ContextHistorySearch(_History(_state(2)))
    with pytest.raises(ContextAccessDenied):
        await search.search(
            caller=CALLER,
            context_id=ContextId("child"),
            query="vendor",
            plane=SearchPlane.MESSAGES,
            limit=10,
        )


@pytest.mark.anyio
async def test_a_released_step_is_served_as_a_code_run() -> None:
    state = _state(2)
    call = BoundaryCallContext(
        request_id=RequestId("inspect"),
        principal_id=PrincipalId("operator"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )

    class Reads:
        async def snapshot(self, actual_call, context_id):
            assert (actual_call, context_id) == (call, CTX)
            return state

        async def messages(self, actual_call, context_id, message_ids):
            raise AssertionError("A released CodeRun is read from current state")

    service = CodeRunQueries(Reads(), clock=lambda: OccurredAt(10))
    detail = (await service.detail(call, CTX, "step-1")).unwrap()
    served = detail.code_run
    assert (
        served.context_id,
        served.inference_id,
        served.code_run_id,
        served.number,
    ) == (
        CTX,
        str(RUN),
        "step-1",
        1,
    )
    assert detail.code == "vendor = onboard_vendor()"
    assert served.status is DashboardCodeRunStatus.SUCCEEDED
    absent = await service.detail(call, CTX, "step-9")
    assert isinstance(absent.failure(), NotFoundBoundaryError)
    assert (await service.prompt(call, CTX, "step-1")).unwrap().messages is None
    first = (
        await service.list_code_runs(
            call, CTX, inference_id=InferenceAddress(str(RUN)), limit=1
        )
    ).unwrap()
    assert [item.code_run_id for item in first.items] == ["step-0"]
    assert (first.total, first.next_after) == (2, 0)
    second = (
        await service.list_code_runs(
            call,
            CTX,
            inference_id=InferenceAddress(str(RUN)),
            after=first.next_after,
            limit=1,
        )
    ).unwrap()
    assert [item.code_run_id for item in second.items] == ["step-1"]
    assert second.next_after is None


async def _search_observations(bodies: dict[int, str], query: str, limit: int = 10):
    return await ContextHistorySearch(
        _History(_state(len(bodies), printed=bodies))
    ).search(
        caller=CALLER,
        context_id=CTX,
        query=query,
        plane=SearchPlane.RESULTS,
        limit=limit,
    )


@pytest.mark.anyio
async def test_printed_text_is_found_in_the_code_run_that_printed_it():
    phrase = "sprint deadline moved to April 5"
    result = await _search_observations(
        {
            0: "prelude " * 40,
            1: "filler " * 40,
            2: "more filler " * 40,
            3: "x" * 7210 + phrase + "y" * 500,
            4: "trailing filler " * 40,
        },
        phrase,
    )
    assert result["plane"] == "results"
    items = result["items"]
    assert isinstance(items, list) and len(items) == 1
    assert items[0]["code_run_id"] == "step-3"
    excerpts = items[0]["observation"]
    assert isinstance(excerpts, list) and len(excerpts) == 1
    assert excerpts[0]["at"] == 7210
    assert phrase in excerpts[0]["text"]


@pytest.mark.anyio
async def test_bounded_result_caps_code_runs_and_excerpts():
    phrase = "recurring token"
    body = ("z" * 900).join([phrase] * 5)
    result = await _search_observations({index: body for index in range(4)}, phrase, 2)
    assert result["n"] == 2
    items = result["items"]
    assert isinstance(items, list)
    for item in items:
        excerpts = item["observation"]
        assert isinstance(excerpts, list)
        assert len(excerpts) <= 3
        for excerpt in excerpts:
            assert len(excerpt["text"]) <= 600 + len(phrase)


@pytest.mark.anyio
async def test_dense_matches_stay_within_the_excerpt_bound():
    needle = "the"
    result = await _search_observations(
        {0: "the quick brown fox jumps over the lazy dog. " * 700}, needle
    )
    items = result["items"]
    assert isinstance(items, list) and len(items) == 1
    excerpts = items[0]["observation"]
    assert isinstance(excerpts, list)
    assert len(excerpts) <= 3
    for excerpt in excerpts:
        assert len(excerpt["text"]) <= 600 + len(needle)


@pytest.mark.anyio
async def test_unknown_plane_is_refused_before_reading_history():
    reads = MagicMock()
    host = ContextHostOperations(
        workspaces=MagicMock(),
        instance=MagicMock(),
        deliveries=MagicMock(),
        access=MagicMock(),
        coordinator=ContextAdmissionCoordinator(),
        runs=MagicMock(),
        reads=reads,
        settings=MagicMock(),
        secrets=MagicMock(),
        plugins=MagicMock(),
        capabilities=MagicMock(),
        run_control=MagicMock(),
        lifecycle=MagicMock(),
        messages=MagicMock(),
    )
    with pytest.raises(ValidationError, match="plane"):
        await host.prepare(
            ContextHostOperation.SEARCH,
            parse_context_request(
                ContextHostOperation.SEARCH,
                {
                    "context_id": CTX,
                    "run_id": RUN,
                    "query": "x",
                    "plane": "reasoning",
                    "limit": 10,
                },
            ),
            ctx=MagicMock(),
        )
    assert reads.mock_calls == []


def test_context_search_plane_enum_names_the_accepted_planes():
    assert {plane.value for plane in SearchPlane} == {"code", "messages", "results"}
