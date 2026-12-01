"""Context Work review preserves the evidence its Runs actually recorded."""

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, LongContext, long_context
from helpers.long_context_reads import LongContextStepReads, call_context
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle_ready import CodeHandleIdentity, ContextGoalIdentity
from perdura.abi.tool.results import ToolCallRecord
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.contracts.dashboard.contexts import DashboardMessageWorkWaitView
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageMatch,
    MessageWorkWait,
    OperationWorkWait,
    WorkWait,
    awaited_handle_wait,
)
from perdura.kernel.execution.models import StepExecutionRecord
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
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
) -> OperationRecord:
    return OperationRecord(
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
            "inbox_message_ids": (base.communication.messages[0].message_id,),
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
    creator = creator.model_copy(update={"execution": None})
    reviser = reviser.model_copy(update={"execution": execution})
    posted = base.communication.messages[0]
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
            "operations": OperationState(operations=operations),
            "step_prompts": StepPromptState(),
        }
    )
    return LongContext(state=state, log=fixture.log)


def _queries(fixture: LongContext) -> ContextDashboardQueries:
    reads = LongContextStepReads(fixture)

    def clock() -> OccurredAt:
        return OccurredAt(100)

    return ContextDashboardQueries(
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
            activity.run_id,
            activity.step_id,
            activity.step_seq,
            tuple(item.value for item in activity.transitions),
        )
        for activity in work.activity_steps
    ] == [
        (RunId("run-0"), StepId("z-creator"), 0, ("created", "started")),
        (RunId("run-1"), StepId("a-reviser"), 2, ("revised",)),
    ]
    assert [reference.step_id for reference in work.steps] == [
        StepId("z-creator"),
        StepId("a-reviser"),
    ]
    assert [
        (activity.step_id, tuple(item.value for item in activity.transitions))
        for activity in second.activity_steps
    ] == [(StepId("a-reviser"), ("created",))]
    assert work.activity_steps[0].canonical_code is None
    assert work.activity_steps[1].canonical_code == "report = publish(report)"
    assert await queries.work_item(call_context(), LONG_CONTEXT_ID, WORK_ID) == work


@pytest.mark.anyio
async def test_work_detail_resolves_evidence_and_bounds_only_unresolved_display() -> (
    None
):
    fixture = _history()
    detail = await _queries(fixture).work_item(call_context(), LONG_CONTEXT_ID, WORK_ID)
    resolved, unresolved = detail.evidence
    assert resolved.message_id == fixture.state.communication.messages[0].message_id
    assert resolved.sender == "Ada"
    content = fixture.state.communication.messages[0].content
    assert isinstance(content, TextMessageContent)
    assert resolved.preview == content.text
    assert resolved.channel_id == fixture.state.communication.messages[0].channel_id
    assert unresolved.message_id == UNRESOLVED_ID
    assert unresolved.preview is None
    assert unresolved.sender is None
    assert len(unresolved.ref) <= 256
    assert unresolved.ref.startswith("unresolved:")


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["none", "deadline", "message", "operation"])
async def test_work_detail_keeps_exact_wait_registration_and_all_targets(
    kind: str,
) -> None:
    fixture = _history()
    wait: WorkWait
    if kind == "deadline":
        wait = DeadlineWorkWait(due_at=OccurredAt(500))
    elif kind == "message":
        wait = MessageWorkWait(
            matches=(
                MessageMatch(
                    reply_to=MessageId("reply-one"),
                    awaited_identity=ContextGoalIdentity(
                        context_id=LONG_CONTEXT_ID,
                    ),
                ),
                MessageMatch(
                    cel_condition=CelCondition(expression="message.data.ready == true"),
                    awaited_identity=ContextGoalIdentity(
                        context_id=ContextId("other-context"),
                    ),
                ),
            ),
            deadline_at=OccurredAt(400),
        )
    else:
        wait = OperationWorkWait(
            operation_ids=(OperationId("op-one"), OperationId("op-two")),
            deadline_at=OccurredAt(350),
        )
    registration = (
        None
        if kind == "none"
        else WorkWaitRegistration(
            run_id=RunId("run-1"),
            registration_id=MessageId("registered-wait"),
            wait=wait,
            condition_failure_reported=True,
        )
    )
    item = fixture.state.work.items[0].model_copy(update={"active_wait": registration})
    state = fixture.state.model_copy(
        update={"work": WorkState(items=(item, fixture.state.work.items[1]))}
    )
    detail = await _queries(LongContext(state=state, log=fixture.log)).work_item(
        call_context(), LONG_CONTEXT_ID, WORK_ID
    )
    if registration is None:
        assert detail.wait is None
    else:
        assert detail.wait is not None
        assert detail.wait.run_id == registration.run_id
        assert detail.wait.registration_id == registration.registration_id
        assert detail.wait.condition_failure_reported
        assert detail.wait.wait.model_dump(mode="json") == registration.wait.model_dump(
            mode="json"
        )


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
    operations = OperationState(
        operations=(*fixture.state.operations.operations, failed, pending, unrelated)
    )
    state = fixture.state.model_copy(update={"operations": operations})
    detail = await _queries(LongContext(state=state, log=fixture.log)).work_item(
        call_context(), LONG_CONTEXT_ID, WORK_ID
    )
    assert [step.step_id for step in detail.steps] == [
        StepId("z-creator"),
        StepId("a-reviser"),
    ]
    assert [activity.step_id for activity in detail.activity_steps] == [
        StepId("z-creator"),
        StepId("a-reviser"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "identity",
    (
        pytest.param(None, id="no-named-handle"),
        pytest.param(
            CodeHandleIdentity(code_id="code-7", name="build"), id="code-handle"
        ),
    ),
)
async def test_registered_wait_without_a_run_preserves_its_actual_target(
    identity: CodeHandleIdentity | None,
) -> None:
    fixture = _history()
    operation_id = OperationId("code:build:operation-7")
    wait = awaited_handle_wait(((operation_id, identity),))
    registration = WorkWaitRegistration(
        run_id=RunId("run-1"),
        registration_id=MessageId("work:review:wait"),
        wait=wait,
    )
    item = fixture.state.work.items[0].model_copy(update={"active_wait": registration})
    state = fixture.state.model_copy(
        update={"work": WorkState(items=(item, fixture.state.work.items[1]))}
    )
    registered = await _queries(LongContext(state=state, log=fixture.log)).work_item(
        call_context(), LONG_CONTEXT_ID, WORK_ID
    )
    absent = await _queries(fixture).work_item(call_context(), LONG_CONTEXT_ID, WORK_ID)
    assert absent.wait is None
    assert registered.wait is not None
    assert registered.wait.run_id == registration.run_id
    assert registered.wait.registration_id == registration.registration_id
    projected = registered.wait.wait
    assert isinstance(projected, DashboardMessageWorkWaitView)
    assert len(projected.matches) == 1
    match = projected.matches[0]
    assert match.awaited_identity == identity
    assert not isinstance(match.awaited_identity, ContextGoalIdentity)
    assert match.cel_condition == wait.matches[0].cel_condition
    assert match.cel_condition is not None
    assert str(operation_id) in match.cel_condition.expression


@pytest.mark.anyio
async def test_work_evidence_keeps_creation_citations_in_recorded_order() -> None:
    fixture = _history()
    messages = fixture.state.communication.messages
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
