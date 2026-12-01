"""Search reads exact retained execution records under its original caller."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.conversation_state import validated_conversation_state
from helpers.step_prompts import recorded_step_prompt
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    parse_context_request,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.search_plane import SearchPlane
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    NotFoundBoundaryError,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_reads import ContextAgentReads
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
    ContextExecutionMessages,
)
from perdura.app.context_host_operations import ContextHostOperations
from perdura.app.context_search import ContextHistorySearch
from perdura.app.context_step_queries import ContextStepQueries
from perdura.app.step_projection import variable_attribution
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.admitted_history import HistoryOutsideWindow
from perdura.kernel.execution.agent_observation_rendering import (
    CallResult,
    render_call_result,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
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
from perdura.kernel.execution.step_report import StepReport, StepReportOutcome
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import ValidationError

CTX = ContextId("research")
RUN = RunId("first")
CALLER = ContextCaller(context_id=CTX, run_id=RUN, operation_id=OperationId("search"))


def _state(
    count: int, *, context_id: ContextId = CTX, parent: ContextRecord | None = None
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
                goal="Read",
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
                goal="Read",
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
            text_output="",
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
    return validated_conversation_state(state, {"runs": runs, "steps": tuple(steps)})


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


def _calling_state(
    state: ContextState, reading_index: int, operation: ContextHostOperation
) -> tuple[ContextState, ContextCaller]:
    steps = tuple(
        step.model_copy(
            update={
                "retained_turn_window": RetainedTurnWindow.jumping(
                    bound=1, ceiling=1, floor=int(step.seq)
                )
            }
        )
        for step in state.steps
    )
    reading = steps[reading_index]
    operation_id = OperationId(f"history-call:{operation.value}")
    request = NativeOperationRecord(
        operation_id=operation_id,
        context_id=state.record.context_id,
        run_id=reading.run_id,
        origin=StepOperationOrigin(step_id=reading.step_id),
        request=SyscallRequest(
            name=SyscallName(operation.value),
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        deadline_at=None,
        requested_at=OccurredAt(2),
        phase=OperationPhase.EXECUTING,
        host_handle_source_operation_id=None,
    )
    caller_state = validated_conversation_state(
        state,
        {
            "steps": steps,
            "operations": NativeOperationState(
                operations=(*state.operations.operations, request)
            ),
        },
    )
    return caller_state, ContextCaller(
        context_id=state.record.context_id,
        run_id=reading.run_id,
        operation_id=operation_id,
    )


def _history_reads(
    source: ContextState,
    target: ContextState,
    *,
    past_is_retrievable: bool,
) -> ContextAgentReads:
    access = MagicMock(spec=ContextExecutionAccess)
    access.validate_call = AsyncMock(return_value=source)

    async def authorized_target(caller, context_id, access_level):
        assert caller.context_id == source.record.context_id
        assert context_id == target.record.context_id
        return target

    access.target = authorized_target
    return ContextAgentReads(
        access=access,
        messages=MagicMock(spec=ContextExecutionMessages),
        coordinator=ContextAdmissionCoordinator(),
        directory=ContextDirectory,
        past_is_retrievable=past_is_retrievable,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [ContextHostOperation.HISTORY, ContextHostOperation.SEARCH], ids=str
)
async def test_exact_history_uses_the_calling_operation_step(operation) -> None:
    state, caller = _calling_state(_state(4), 1, operation)
    reads = _history_reads(state, state, past_is_retrievable=False)
    if operation is ContextHostOperation.HISTORY:
        result = await reads.history(
            caller, context_id=CTX, limit=10, step_seq=None, arguments={}
        )
        assert [row["step"] for row in result["items"]] == [1]
        with pytest.raises(HistoryOutsideWindow) as refused:
            await reads.history(
                caller, context_id=CTX, limit=1, step_seq=0, arguments={}
            )
        assert refused.value.reading_step == 1
        assert refused.value.requested_step == 0
    else:
        result = await reads.search(
            caller,
            context_id=CTX,
            query="onboard_vendor",
            plane=SearchPlane.CODE,
            limit=None,
            arguments={},
        )
        assert result["steps"] == [1]


@pytest.mark.anyio
@pytest.mark.parametrize("past_is_retrievable", [False, True])
async def test_unbounded_window_still_stops_at_the_calling_step(
    past_is_retrievable: bool,
) -> None:
    state, caller = _calling_state(_state(4), 1, ContextHostOperation.HISTORY)
    state = validated_conversation_state(
        state,
        {
            "steps": tuple(
                step.model_copy(
                    update={"retained_turn_window": RetainedTurnWindow.unbounded()}
                )
                for step in state.steps
            )
        },
    )
    reads = _history_reads(state, state, past_is_retrievable=past_is_retrievable)
    result = await reads.history(
        caller, context_id=CTX, limit=10, step_seq=None, arguments={}
    )
    assert [row["step"] for row in result["items"]] == (
        [0, 1, 2, 3] if past_is_retrievable else [0, 1]
    )


@pytest.mark.anyio
@pytest.mark.parametrize("past_is_retrievable", [False, True])
@pytest.mark.parametrize(
    "operation", [ContextHostOperation.HISTORY, ContextHostOperation.SEARCH], ids=str
)
async def test_parent_history_does_not_compare_child_step_numbers(
    operation, past_is_retrievable: bool
) -> None:
    parent, caller = _calling_state(_state(1), 0, operation)
    child = _state(1, context_id=ContextId("child"), parent=parent.record)
    assert parent.steps[0].seq == child.steps[0].seq
    assert parent.steps[0].step_id != child.steps[0].step_id
    reads = _history_reads(parent, child, past_is_retrievable=past_is_retrievable)

    async def read():
        if operation is ContextHostOperation.HISTORY:
            return await reads.history(
                caller,
                context_id=child.record.context_id,
                limit=10,
                step_seq=0,
                arguments={},
            )
        return await reads.search(
            caller,
            context_id=child.record.context_id,
            query="onboard_vendor",
            plane=SearchPlane.CODE,
            limit=None,
            arguments={},
        )

    if past_is_retrievable:
        result = await read()
        assert result["n"] == 1
    else:
        with pytest.raises(HistoryOutsideWindow) as refused:
            await read()
        assert refused.value.target_context_id == child.record.context_id
        assert refused.value.reading_step == 0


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
    assert window["steps"] == [0, 1, 2]
    assert window["items"][0]["context_id"] == CTX
    assert window["items"][0]["step_id"] == "step-0"


@pytest.mark.anyio
async def test_search_never_infers_another_run_or_descendant_authority() -> None:
    search = ContextHistorySearch(_History(_state(2)))
    with pytest.raises(ContextAccessDenied):
        await search.search(
            caller=CALLER,
            context_id=ContextId("child"),
            query="vendor",
            plane=SearchPlane.MAILBOX,
            limit=10,
        )


@pytest.mark.anyio
async def test_step_inspection_reads_exact_recorded_code_and_refuses_wrong_owner() -> (
    None
):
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
            assert actual_call == call
            assert context_id == CTX
            return state

        async def message(self, actual_call, context_id, message_id):
            raise LookupError(message_id)

        async def messages(self, actual_call, context_id, message_ids):
            return {}

        async def handle_contracts(self, actual_call, run):
            raise LookupError("This fixture recorded no model decision")

        async def memory_root(self, actual_call, run):
            raise LookupError("This fixture recorded no memory provider")

    service = ContextStepQueries(Reads())
    summary = (await service.summary(call, CTX, RUN, StepId("step-1"))).unwrap()
    detail = (await service.detail(call, CTX, RUN, StepId("step-1"))).unwrap()
    assert (summary.context_id, summary.run_id, summary.step_id, summary.step_seq) == (
        CTX,
        RUN,
        StepId("step-1"),
        1,
    )
    assert detail.canonical_code == "vendor = onboard_vendor()"
    assert detail.status.value == "completed"
    rejected = await service.detail(call, CTX, RunId("second"), StepId("step-1"))
    assert isinstance(rejected.failure(), NotFoundBoundaryError)
    unavailable = (
        await service.full_context(call, CTX, RUN, StepId("step-1"))
    ).unwrap()
    assert unavailable.availability.value == "unavailable"
    assert unavailable.unavailable_reason.value == "decision_not_requested"
    changes = (await service.file_changes(call, CTX, RUN, StepId("step-1"))).unwrap()
    assert changes.changes == ()
    first = (await service.list_steps(call, CTX, RUN, limit=1)).unwrap()
    assert tuple(item.step_id for item in first.items) == (StepId("step-0"),)
    assert first.next_after == StepId("step-0")
    second = (
        await service.list_steps(call, CTX, RUN, after=first.next_after, limit=1)
    ).unwrap()
    assert tuple(item.step_id for item in second.items) == (StepId("step-1"),)
    assert second.next_after is None
    foreign_cursor = await service.list_steps(
        call, CTX, RunId("second"), after=first.next_after
    )
    assert isinstance(foreign_cursor.failure(), NotFoundBoundaryError)


def test_variable_history_uses_exact_recorded_step_writes_reads_and_removal():
    steps = _state(3).steps_of(RUN)
    value = AgentDataPlaneVariable(
        public_path="evidence",
        value_type="str",
        bounded_value_excerpt="observed",
        estimated_bytes=8,
        last_changed_step_id=steps[0].step_id,
    )
    first = AgentDataPlaneNamespaceObservation(
        functions=(), handles=(), variables=(value,), variable_memory_total_bytes=8
    )
    second = first.model_copy(update={"read_public_paths": ("evidence",)})
    third = first.model_copy(update={"variables": (), "variable_memory_total_bytes": 0})
    prefix = variable_attribution(((steps[0], first), (steps[1], second)))
    final = variable_attribution(
        ((steps[0], first), (steps[1], second), (steps[2], third))
    )
    assert prefix[0].created.step_id == steps[0].step_id
    assert prefix[0].last_written.step_id == steps[0].step_id
    assert prefix[0].write_step_count == 1
    assert tuple(item.step_id for item in prefix[0].read_steps) == (steps[1].step_id,)
    assert prefix[0].removed is None
    assert final[0].removed.step_id == steps[2].step_id


def _observations_state(bodies: dict[int, str]) -> ContextState:
    state = _state(len(bodies))
    for step in state.steps:
        snapshot = AgentPromptSnapshot(
            current_state=CurrentState(
                form=StateSegmentForm.FULL,
                full_sections=(),
                full_reason=FullStateReason.NO_ANCHOR,
            ),
            definition_change_pending=False,
            observation_is_call_result=False,
            current_step_index=None,
            namespace_observation=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            current_visible_messages=(),
            window_policy=AgentPromptWindowPolicy.for_recorded_window(
                RetainedTurnWindow.unbounded(), replay_retained_calls=True
            ),
            dashboard_assembly=None,
            contract_version=AGENT_PROMPT_CONTRACT_VERSION,
            static_prompt_content="static instructions",
            context_prefix=ContextPrefix(sections=()),
            retained_turns=(),
            current_mailbox_content="[]",
            current_inbox_message_ids=(),
            observations_content=bodies[int(step.seq)],
            timezone_policy=TimezonePolicy(),
        )
        state = recorded_step_prompt(state, step_id=step.step_id, snapshot=snapshot)
    return state


async def _search_observations(bodies: dict[int, str], query: str, limit: int = 10):
    return await ContextHistorySearch(_History(_observations_state(bodies))).search(
        caller=CALLER,
        context_id=CTX,
        query=query,
        plane=SearchPlane.OBSERVATION,
        limit=limit,
    )


@pytest.mark.anyio
async def test_evicted_page_is_found_at_its_step_coordinate():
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
    assert result["plane"] == "observation"
    assert result["steps"] == [3]
    items = result["items"]
    assert isinstance(items, list) and len(items) == 1
    assert items[0]["step"] == 3
    excerpts = items[0]["observation"]
    assert isinstance(excerpts, list) and len(excerpts) == 1
    assert excerpts[0]["at"] == 7210
    assert phrase in excerpts[0]["text"]


@pytest.mark.anyio
async def test_an_evicted_call_result_is_found_at_its_step_coordinate():
    phrase = "ledger balance 4417"
    result_text = render_call_result(
        CallResult(
            step_index=StepSeq(2),
            outcome=StepReportOutcome.COMPLETED,
            report=StepReport(
                context_id=CTX,
                run_id=RUN,
                step_id=StepId("step-2"),
                index=StepSeq(2),
                mode=StepMode.NORMAL,
                outcome=StepReportOutcome.COMPLETED,
                text_output=f"{phrase}\n",
            ),
        )
    ).text
    result = await _search_observations(
        {0: "prelude " * 40, 1: "filler " * 40, 2: "more filler", 3: result_text},
        phrase,
    )
    assert result["steps"] == [3]
    items = result["items"]
    assert isinstance(items, list)
    excerpts = items[0]["observation"]
    assert isinstance(excerpts, list) and len(excerpts) == 1
    assert excerpts[0]["text"] == result_text


@pytest.mark.anyio
async def test_bounded_result_caps_steps_and_excerpts():
    phrase = "recurring token"
    body = ("z" * 900).join([phrase] * 5)
    result = await _search_observations({index: body for index in range(4)}, phrase, 2)
    assert result["n"] == 2
    assert len(result["steps"]) == 2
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
        references=MagicMock(),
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
            caller=CALLER,
            ctx=MagicMock(),
        )
    assert reads.mock_calls == []


def test_context_search_plane_enum_names_the_accepted_planes():
    assert {plane.value for plane in SearchPlane} == {"code", "mailbox", "observation"}
