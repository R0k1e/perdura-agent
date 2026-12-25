"""Context Work review preserves the evidence its Runs actually recorded."""

import pytest
from helpers.dashboard_queries import dashboard_queries
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext, long_context
from helpers.long_context_reads import LongContextStepReads, call_context
from helpers.runtime_context import runtime_context
from helpers.upgraded_history import upgraded
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.results import ToolCallRecord
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.contracts.dashboard.code_runs import DashboardCodeRunView
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkState,
)
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.primitive.identities import (
    ChannelId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    WorkItemId,
)

WORK_ID = WorkItemId("work:review")
OTHER_WORK_ID = WorkItemId("work:second")
UNRESOLVED_ID = MessageId("unresolved:" + "x" * 400)


def _operation(
    name: str, *, ordinal: int, run_id: RunId, step_id: StepId, work_id: WorkItemId
) -> NativeOperationRecord:
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"work-operation-{ordinal}"),
        context_id=LONG_CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"goal": f"revision {ordinal}", "refs": []}
            if name == "work.create"
            else {"work_item_id": str(work_id), "goal": f"revision {ordinal}"}
            if name == "work.update"
            else {"work_item_id": str(work_id)},
        ),
        request_message_id=MessageId(f"work-request-{ordinal}"),
        requested_at=OccurredAt(10.0 + ordinal),
        deadline_at=OccurredAt(60),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"work-settled-{ordinal}"),
        terminal_at=OccurredAt(11.0 + ordinal),
        result=SyscallResult(value={"work_item_id": str(work_id)}),
    )


def _history() -> LongContext:
    fixture = long_context(
        runs=2,
        steps_per_run=2,
        messages_per_run=2,
    )
    base = fixture.state
    creator = base.steps[0].model_copy(
        update={
            "step_id": StepId("z-creator"),
            "started_at": OccurredAt(10),
            "wake_message_ids": (),
            "inbox_message_ids": (),
        }
    )
    reviser = base.steps[2].model_copy(
        update={
            "step_id": StepId("a-reviser"),
            "started_at": OccurredAt(20),
            "wake_message_ids": (),
            "inbox_message_ids": (),
        }
    )
    passive = base.steps[3].model_copy(
        update={
            "step_id": StepId("passive-reader"),
            "started_at": OccurredAt(30),
            "execution": None,
            "wake_message_ids": (),
            "inbox_message_ids": (base.communication.all_messages()[0].message_id,),
        }
    )
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=LONG_CONTEXT_ID, run_id=reviser.run_id, step_id=reviser.step_id
        ),
        canonical_code="report = publish(report)",
        execution_result=None,
        text_output="",
        tool_calls=(
            ToolCallRecord(
                tool_name="report.publish",
                invocation_key="publish",
                args={},
                result={"ok": True},
                duration_ms=0.375,
                source_line=1,
            ),
            ToolCallRecord(
                tool_name="unattributed.read",
                invocation_key="read",
                args={},
                result=None,
                duration_ms=4,
                error="failed",
            ),
        ),
    )
    # A Step kept the WorkItems its Operations changed.
    creator = creator.model_copy(
        update={"execution": None, "work_item_ids": (WORK_ID,)}
    )
    reviser = reviser.model_copy(
        update={
            "execution": execution,
            "work_item_ids": tuple(sorted((WORK_ID, OTHER_WORK_ID))),
        }
    )
    posted = base.communication.all_messages()[0]
    endpoints = tuple(
        endpoint.model_copy(
            update={
                "endpoint": endpoint.endpoint.model_copy(
                    update={
                        "descriptor": endpoint.endpoint.descriptor.model_copy(
                            update={"name": "Ada"}
                        )
                    }
                )
            }
        )
        if endpoint.endpoint.endpoint_id == posted.sender_endpoint_id
        else endpoint
        for endpoint in base.communication.endpoints
    )
    communication = base.communication.model_copy(update={"endpoints": endpoints})
    work = WorkItemRecord(
        work_item_id=WORK_ID,
        context_id=LONG_CONTEXT_ID,
        created_by_run_id=creator.run_id,
        created_from_step_id=creator.step_id,
        goal="Ship the revised report",
        phase=WorkPhase.ACTIVE,
        refs=(
            WorkRef(message_id=posted.message_id),
            WorkRef(message_id=UNRESOLVED_ID),
        ),
    )
    other = WorkItemRecord(
        work_item_id=OTHER_WORK_ID,
        context_id=LONG_CONTEXT_ID,
        created_by_run_id=reviser.run_id,
        created_from_step_id=reviser.step_id,
        goal="Review the report",
    )
    operations = (
        _operation(
            "work.create",
            ordinal=0,
            run_id=creator.run_id,
            step_id=creator.step_id,
            work_id=WORK_ID,
        ),
        _operation(
            "work.start",
            ordinal=1,
            run_id=creator.run_id,
            step_id=creator.step_id,
            work_id=WORK_ID,
        ),
        _operation(
            "work.update",
            ordinal=2,
            run_id=reviser.run_id,
            step_id=reviser.step_id,
            work_id=WORK_ID,
        ),
        _operation(
            "work.create",
            ordinal=3,
            run_id=reviser.run_id,
            step_id=reviser.step_id,
            work_id=OTHER_WORK_ID,
        ),
    )
    steps = (passive, reviser, creator)
    runs = tuple(
        run.model_copy(
            update={
                "step_ids": tuple(
                    step.step_id
                    for step in sorted(steps, key=lambda item: item.seq)
                    if step.run_id == run.invocation.run_id
                )
            }
        )
        for run in base.runs
    )
    state = base.model_copy(
        update={
            "steps": steps,
            "runs": runs,
            "communication": communication,
            "work": WorkState(items=(work, other)),
            "operations": NativeOperationState(operations=operations),
            "step_prompts": StepPromptState(),
        }
    )
    return LongContext(state=state, log=fixture.log)


def _changes(code_run: DashboardCodeRunView, work_item_id: WorkItemId) -> list[str]:
    return [
        change.transition.value
        for change in code_run.work_item_transitions
        if change.work_item_id == work_item_id
    ]


def _queries(fixture: LongContext) -> ContextDashboardQueries:
    reads = LongContextStepReads(upgraded(fixture))

    def clock() -> OccurredAt:
        return OccurredAt(100)

    return dashboard_queries(
        reads, clock=clock, result_queries=ContextResultQueries(reads, clock=clock)
    )


@pytest.mark.anyio
async def test_work_detail_orders_actual_activity_across_runs_and_items() -> None:
    fixture = _history()
    queries = _queries(fixture)
    work = await queries.work_item(call_context(), LONG_CONTEXT_ID, WORK_ID)
    second = await queries.work_item(call_context(), LONG_CONTEXT_ID, OTHER_WORK_ID)
    assert [
        (
            code_run.inference_id,
            code_run.code_run_id,
            code_run.number,
            _changes(code_run, WORK_ID),
        )
        for code_run in work.code_runs
    ] == [
        ("run-0", "z-creator", 0, ["created", "started"]),
        ("run-1", "a-reviser", 2, ["revised"]),
    ]
    assert [
        (code_run.code_run_id, _changes(code_run, OTHER_WORK_ID))
        for code_run in second.code_runs
    ] == [("a-reviser", ["created"])]
    assert await queries.work_item(call_context(), LONG_CONTEXT_ID, WORK_ID) == work


@pytest.mark.anyio
async def test_work_detail_resolves_evidence_and_bounds_only_unresolved_display() -> (
    None
):
    fixture = _history()
    detail = await _queries(fixture).work_item(call_context(), LONG_CONTEXT_ID, WORK_ID)
    resolved, unresolved = detail.evidence
    assert (
        resolved.message_id == fixture.state.communication.all_messages()[0].message_id
    )
    assert resolved.sender == "Ada"
    content = fixture.state.communication.all_messages()[0].content
    assert isinstance(content, TextMessageContent)
    assert resolved.preview == content.text
    assert (
        resolved.channel_id == fixture.state.communication.all_messages()[0].channel_id
    )
    assert unresolved.message_id == UNRESOLVED_ID
    assert unresolved.preview is None
    assert unresolved.sender is None
    assert len(unresolved.ref) <= 256
    assert unresolved.ref.startswith("unresolved:")


@pytest.mark.anyio
async def test_work_detail_refuses_a_ref_that_names_another_channel() -> None:
    fixture = _history()
    item = fixture.state.work.items[0]
    bad = item.refs[0].model_copy(update={"channel_id": ChannelId("another-channel")})
    state = fixture.state.model_copy(
        update={
            "work": WorkState(
                items=(
                    item.model_copy(update={"refs": (bad,)}),
                    fixture.state.work.items[1],
                )
            )
        }
    )
    with pytest.raises(ValueError, match="another Message Channel"):
        await _queries(LongContext(state=state, log=fixture.log)).work_item(
            call_context(), LONG_CONTEXT_ID, WORK_ID
        )


@pytest.mark.anyio
async def test_failed_unsettled_and_foreign_run_operations_do_not_claim_activity() -> (
    None
):
    fixture = _history()
    passive = fixture.state.step(StepId("passive-reader"))
    failed = _operation(
        "work.update",
        ordinal=4,
        run_id=passive.run_id,
        step_id=passive.step_id,
        work_id=WORK_ID,
    ).model_copy(
        update={
            "outcome": OperationOutcome.FAILED,
            "result": None,
            "error": SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code="revision_failed",
                developer=DeveloperDiagnostic(summary="Could not revise the Work item"),
                agent_sentence="Could not revise the Work item",
                details={},
            ),
        }
    )
    pending = _operation(
        "work.update",
        ordinal=5,
        run_id=passive.run_id,
        step_id=passive.step_id,
        work_id=WORK_ID,
    ).model_copy(
        update={
            "phase": OperationPhase.REQUEST_COMMITTED,
            "outcome": None,
            "result": None,
            "terminal_message_id": None,
            "terminal_at": None,
        }
    )
    unrelated = _operation(
        "work.update",
        ordinal=6,
        run_id=RunId("another-run"),
        step_id=passive.step_id,
        work_id=WORK_ID,
    )
    operations = NativeOperationState(
        operations=(*fixture.state.operations.operations, failed, pending, unrelated)
    )
    state = fixture.state.model_copy(update={"operations": operations})
    detail = await _queries(LongContext(state=state, log=fixture.log)).work_item(
        call_context(), LONG_CONTEXT_ID, WORK_ID
    )
    assert [code_run.code_run_id for code_run in detail.code_runs] == [
        "z-creator",
        "a-reviser",
    ]


@pytest.mark.anyio
async def test_work_evidence_keeps_creation_citations_in_recorded_order() -> None:
    fixture = _history()
    messages = fixture.state.communication.all_messages()
    refs = (
        WorkRef(message_id=messages[1].message_id),
        WorkRef(message_id=messages[0].message_id),
    )
    item = fixture.state.work.items[0].model_copy(update={"refs": refs})
    state = fixture.state.model_copy(
        update={"work": WorkState(items=(item, fixture.state.work.items[1]))}
    )
    detail = await _queries(LongContext(state=state, log=fixture.log)).work_item(
        call_context(), LONG_CONTEXT_ID, WORK_ID
    )
    expected = [ref.message_id for ref in refs]
    assert [ref.message_id for ref in detail.refs] == expected
    assert [ref.message_id for ref in detail.evidence] == expected
