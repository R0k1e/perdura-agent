"""Native accounting crosses actual HTTP admission, Context owners and SQLite.

Canonical commands stand in for the executor's reports. This fixture starts no
model, sandbox, product Host, Dashboard bundle, or provider billing service.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_completion import RunOutcome, RunOutcomeStatus, run_outcome
from helpers.context_execution import read_responsible, responsible_descriptor
from helpers.historical_step_commands import (
    RECORD_STEP_EXIT,
    START_RUN,
    START_STEP,
    RunOpeningFacts,
    StartRun,
    StartStep,
    opening_brief_message_ids,
)
from helpers.native_external_runs import NativeExternalRuns, historical_external_runs
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import CostBasis, ModelCompletion, UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_facts import inference_code_runs
from perdura.app.code_run_views import code_run_view
from perdura.contracts.dashboard.code_runs import DashboardCodeRunView
from perdura.contracts.public.context_creation import ContextCreated
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import ADMIT_RUN
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.scheduling.status import context_execution_status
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
    ErrorCategory,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.usage import job_spend
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunFail,
    RunReturn,
    RunWait,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    ModelId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import BaseModel

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]


@dataclass(frozen=True)
class _Run:
    context_id: ContextId
    run_id: RunId


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:execution-accounting"),
    )


async def _submit(
    opened: NativeExternalRuns, run: _Run, name: CommandName, key: str, data: BaseModel
) -> None:
    await opened.commands.submit(
        run.context_id,
        Command(command_id=CommandId(key), name=name, data=data),
        deadline=actor_test_deadline(),
    )


async def _new_owner(
    opened: NativeExternalRuns, key: str, *, system_recovery_ceiling: int = 3
) -> _Run:
    response = await opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": key},
        json={"instructions": key, "spec": {"model_id": "model", "mcp_servers": []}},
    )
    assert response.status_code == 200, response.text
    started = ContextCreated.model_validate(response.json())
    return await _admit(
        opened, started.context_id, key, system_recovery_ceiling=system_recovery_ceiling
    )


async def _admit(
    opened: NativeExternalRuns,
    owner: ContextId,
    run_id: str,
    *,
    system_recovery_ceiling: int = 3,
) -> _Run:
    run = _Run(owner, RunId(run_id))
    async with opened.coordinator.hold():
        state = await opened.contexts.snapshot(owner)
        await opened.commands.submit_held(
            owner,
            Command(
                command_id=CommandId(f"admit:{owner}:{run_id}"),
                name=ADMIT_RUN,
                data=AdmitRun(
                    invocation=RunInvocation(
                        context_id=owner,
                        run_id=run.run_id,
                        operation_id=OperationId(f"invocation:{owner}:{run_id}"),
                    ),
                    lineage=await opened.configurations.lineage_for_held(state),
                    configuration=await opened.configurations.configuration_for_held(
                        state
                    ),
                    responsible=read_responsible(state),
                    message_id=MessageId(f"admitted:{owner}:{run_id}"),
                    occurred_at=OccurredAt(3),
                    source=_source(),
                    system_recovery_ceiling=system_recovery_ceiling,
                ),
            ),
            deadline=actor_test_deadline(),
        )
    return run


async def _contained_owner(
    opened: NativeExternalRuns,
    parent: _Run,
    *,
    key="contained-accounting",
    delegated=False,
) -> _Run:
    context_id = ContextId(key)
    parent_state = await opened.contexts.snapshot(parent.context_id)
    await opened.provisioning.create(
        ContextProvisioningIntent(
            context_id=context_id,
            parent_context_id=parent.context_id,
            # A Context below a workspace is a child.
            layer=AgentRole.CHILD
            if parent_state.record.layer is AgentRole.WORKSPACE
            or parent_state.record.layer is AgentRole.CHILD
            else AgentRole.WORKSPACE,
            operation_id=OperationId(f"create-{key}"),
            title="Contained owner",
            instructions="Independent invocation",
            initial_responsible=responsible_descriptor(context_id),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=read_responsible(parent_state),
        )
    )
    return await _admit(opened, context_id, f"execution-{key}")


async def start_native_run(opened, context_id, run_id, *, started_at=4):
    """Start this file's admitted Run and its first Step, as Step accounting reads."""

    start_id = CommandId(f"{run_id}:start")
    await opened.commands.submit(
        context_id,
        Command(
            command_id=start_id,
            name=START_RUN,
            data=StartRun(
                context_id=context_id,
                run_id=run_id,
                message_id=MessageId(f"{run_id}:started"),
                occurred_at=OccurredAt(started_at),
                source=_source(),
                opening_facts=RunOpeningFacts(),
                opening_brief_message_ids=opening_brief_message_ids(start_id),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    state = await opened.contexts.snapshot(context_id)
    run = run_by_id(state, run_id)
    lane = pending_lane_from(
        opened.contexts.artifacts_for(context_id).message_definitions
    )
    step_id = StepId(f"{run_id}:active-step")
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"{run_id}:step-start"),
            name=START_STEP,
            data=StartStep(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                seq=state.next_step_seq(),
                attempt=run.attempt,
                inbox_message_ids=pending_inbox_ids_for_mode(
                    state, run, StepMode.NORMAL, lane
                ),
                wake_message_ids=next_step_wake_message_ids(
                    state,
                    run,
                    lane,
                    opened.contexts.artifacts_for(context_id).message_definitions,
                ),
                message_id=MessageId(f"{run_id}:step-started"),
                occurred_at=OccurredAt(started_at + 1),
                source=_source(),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return step_id


async def _next_step(opened: NativeExternalRuns, run: _Run) -> StepId:
    state = await opened.contexts.snapshot(run.context_id)
    record = run_by_id(state, run.run_id)
    assert record.attempt is not None
    index = state.next_step_seq()
    step_id = StepId(f"{run.context_id}:{run.run_id}:step:{index}")
    lane = pending_lane_from(
        opened.contexts.artifacts_for(run.context_id).message_definitions
    )
    await _submit(
        opened,
        run,
        START_STEP,
        f"start:{step_id}",
        StartStep(
            context_id=run.context_id,
            run_id=run.run_id,
            step_id=step_id,
            seq=index,
            attempt=record.attempt,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, record, StepMode.NORMAL, lane
            ),
            wake_message_ids=next_step_wake_message_ids(
                state,
                record,
                lane,
                opened.contexts.artifacts_for(run.context_id).message_definitions,
            ),
            message_id=MessageId(f"started:{step_id}"),
            occurred_at=OccurredAt(100 + int(index) * 100),
            source=_source(),
        ),
    )
    return step_id


async def _inference(
    opened: NativeExternalRuns, run: _Run, step_id: StepId, inputs: int, outputs: int
) -> UsageMetrics:
    # Fixed price-table measurements, recorded where a provider report would land.
    # Input is $2/M and output $4/M; this test invents no missing cache count.
    usage = UsageMetrics(
        input_tokens=inputs,
        cached_input_tokens=0,
        cache_write_input_tokens=0,
        output_tokens=outputs,
        total_tokens=inputs + outputs,
        total_cost=(inputs * 2 + outputs * 4) / 1_000_000,
        cost_basis=CostBasis.PRICE_TABLE,
    )
    operation_id = OperationId(
        derive_operation_id(
            step_id=step_id,
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )
    state = await opened.contexts.snapshot(run.context_id)
    step = state.step(step_id)
    clock = float(step.started_at)
    snapshot = AgentPromptSnapshot(
        current_state=CurrentState(
            step_index=step.seq,
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=step.seq,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content='{"base_instructions":["Account recorded inference."]}',
        context_prefix=ContextPrefix(sections=()),
        retained_turns=(),
        current_mailbox_content="Recorded accounting input.",
        observations_content="",
        current_inbox_message_ids=step.inbox_message_ids,
        timezone_policy=TimezonePolicy(),
    )
    definition = recorded_definition_segment(snapshot)
    await _submit(
        opened,
        run,
        RECORD_STEP_DECISION_REQUEST,
        f"request:{step_id}",
        RecordStepDecisionRequest(
            operation_id=operation_id,
            context_id=run.context_id,
            run_id=run.run_id,
            origin=StepOperationOrigin(step_id=step_id),
            request=SyscallRequest(
                name=MODEL_INFER_SYSCALL,
                result_authority=MessageAuthority.RUNTIME,
                arguments={
                    "parser_version": "execute-python-tool-v1",
                    "driver": LlmDriverSpec(
                        model_id=ModelId("model"), description="Account actual call"
                    ).model_dump(mode="json"),
                },
            ),
            retained_input_sha256=digest_retained_input(
                snapshot.model_dump(mode="json")
            ),
            prompt=derive_step_prompt_record(snapshot, step_id=step_id),
            definition=None
            if definition is None
            else definition.model_dump(mode="json"),
            message_id=MessageId(f"requested:{step_id}"),
            occurred_at=OccurredAt(clock + 1),
            deadline_at=OccurredAt(clock + 60),
        ),
    )
    await _submit(
        opened,
        run,
        RECORD_SYSCALL_EXECUTION_STARTED,
        f"execute:{step_id}",
        RecordSyscallExecutionStarted(
            operation_id=operation_id,
            message_id=MessageId(f"executed:{step_id}"),
            occurred_at=OccurredAt(clock + 2),
        ),
    )
    terminal = RecordSyscallSuccess(
        operation_id=operation_id,
        message_id=MessageId(f"billed:{step_id}"),
        occurred_at=OccurredAt(clock + 3),
        result=SyscallResult(
            value=ModelCompletion(
                content="Recorded provider decision",
                usage=usage,
                finish_reason="stop",
            ).model_dump(mode="json")
        ),
    )
    await _submit(opened, run, RECORD_SYSCALL_SUCCESS, f"bill:{step_id}", terminal)
    await _submit(opened, run, RECORD_SYSCALL_SUCCESS, f"bill:{step_id}", terminal)
    return usage


async def _exit(
    opened: NativeExternalRuns,
    run: _Run,
    step_id: StepId,
    transition: RunContinue | RunReturn | RunWait | RunFail,
    *,
    at: float | None = None,
) -> None:
    state = await opened.contexts.snapshot(run.context_id)
    step = state.step(step_id)
    ended_at = float(step.started_at) + 5 if at is None else at
    if ended_at < float(step.started_at):
        raise ValueError("Fixture exit precedes its canonical Step start")
    output = StepOutput(
        value=python_value_ref(f"{run.context_id}:{run.run_id}"),
        value_excerpt="accounted",
    )
    await _submit(
        opened,
        run,
        RECORD_STEP_EXIT,
        f"exit:{step_id}",
        RecordStepExit(
            context_id=run.context_id,
            run_id=run.run_id,
            step_id=step_id,
            attempt=step.attempt,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED, output=output, error=None
            ),
            execution=StepExecutionRecord(
                execution_ms=0.0,
                canonical_code="value = 'accounted'",
                execution_result=output,
                runtime_context=runtime_context(
                    context_id=run.context_id,
                    run_id=run.run_id,
                    step_id=step_id,
                    step_index=int(step.seq),
                ),
                text_output=StepTextOutput(display="", total_characters=0),
            ),
            transition=transition,
            message_id=MessageId(f"ended:{step_id}"),
            occurred_at=OccurredAt(ended_at),
            source=_source(),
        ),
    )


def _return(run: _Run) -> RunReturn:
    return RunReturn(value=python_value_ref(f"{run.context_id}:{run.run_id}"))


async def _result(opened: NativeExternalRuns, run: _Run) -> RunOutcome:
    return run_outcome(await opened.contexts.snapshot(run.context_id))


async def _usage(opened: NativeExternalRuns, run: _Run) -> UsageMetrics:
    """What the Context's committed inference spent, as its summary reads it."""

    state = await opened.contexts.snapshot(run.context_id)
    return job_spend(state, run.context_id).usage


async def _steps(
    opened: NativeExternalRuns, run: _Run
) -> tuple[DashboardCodeRunView, ...]:
    state = await opened.contexts.snapshot(run.context_id)
    return tuple(
        code_run_view(state, fact) for fact in inference_code_runs(state, run.run_id)
    )


def _tokens(steps: tuple[DashboardCodeRunView, ...]) -> tuple[int, int]:
    usages = [step.usage for step in steps if step.usage is not None]
    return sum(usage.input_tokens for usage in usages), sum(
        usage.output_tokens for usage in usages
    )


async def test_step_totals_never_decrease_while_canonical_step_messages_fold(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(tmp_path) as opened:
        run = await _new_owner(opened, "count")
        state = await opened.contexts.snapshot(run.context_id)
        totals = [len(state.steps_of(run.run_id))]
        lengths = [len(await _steps(opened, run))]
        step_id = await start_native_run(opened, run.context_id, run.run_id)
        for index in range(4):
            if index:
                step_id = await _next_step(opened, run)
            await _exit(opened, run, step_id, RunContinue())
            state = await opened.contexts.snapshot(run.context_id)
            totals.append(len(state.steps_of(run.run_id)))
            lengths.append(len(await _steps(opened, run)))
        assert totals == [0, 1, 2, 3, 4]
        assert all(left <= right for left, right in pairwise(totals))
        assert lengths == totals


async def test_public_task_step_token_totals_never_decrease_across_reads(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(tmp_path) as opened:
        run = await _new_owner(opened, "tokens")
        totals = [_tokens(await _steps(opened, run))]
        step_id = await start_native_run(opened, run.context_id, run.run_id)
        costs: list[float] = []
        for index, (inputs, outputs) in enumerate(((10, 5), (20, 7), (30, 11))):
            if index:
                step_id = await _next_step(opened, run)
            usage = await _inference(opened, run, step_id, inputs, outputs)
            costs.append(usage.total_cost)
            if index == 1:
                totals.append(_tokens(await _steps(opened, run)))
            await _exit(opened, run, step_id, RunContinue())
            if index in (0, 2):
                totals.append(_tokens(await _steps(opened, run)))
        final_id = await _next_step(opened, run)
        await _exit(opened, run, final_id, _return(run))
        totals.append(_tokens(await _steps(opened, run)))
        assert totals[0] == (0, 0)
        assert totals[1] == (10, 5)
        assert totals[2] == (30, 12)
        assert totals[3] == (60, 23)
        assert totals[4] == (60, 23)
        assert all(a <= c and b <= d for (a, b), (c, d) in pairwise(totals))
        views = await _steps(opened, run)
        assert [
            None
            if view.usage is None
            else (view.usage.input_tokens, view.usage.output_tokens)
            for view in views
        ] == [(10, 5), (20, 7), (30, 11), None]
        result = await _result(opened, run)
        assert result.status is RunOutcomeStatus.RETURNED
        usage = await _usage(opened, run)
        assert usage.input_tokens == 60
        assert usage.output_tokens == 23
        assert usage.total_tokens == 83
        assert usage.cached_input_tokens == 0
        assert usage.cache_write_input_tokens == 0
        assert usage.uncached_input_tokens == 60
        assert usage.cache_hit_rate == 0.0
        assert usage.total_cost == pytest.approx(sum(costs))
        assert usage.cost_basis is CostBasis.PRICE_TABLE
        assert await _usage(opened, run) == usage
        zero = await _new_owner(opened, "reported-zero")
        zero_step = await start_native_run(opened, zero.context_id, zero.run_id)
        await _inference(opened, zero, zero_step, 0, 0)
        await _exit(opened, zero, zero_step, _return(zero))
        zero_usage = await _usage(opened, zero)
        assert zero_usage.input_tokens == 0
        assert zero_usage.output_tokens == 0
        assert zero_usage.total_tokens == 0
        assert zero_usage.total_cost == 0
        assert zero_usage.cost_basis is CostBasis.PRICE_TABLE


async def test_each_context_counts_only_its_own_token_totals(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(tmp_path) as opened:
        root = await _new_owner(opened, "root")
        first = await _contained_owner(opened, root, key="first-owner", delegated=True)
        second = await _contained_owner(
            opened, first, key="second-owner", delegated=True
        )
        unrelated = await _new_owner(opened, "unrelated")
        runs = (root, first, second)
        for run, (inputs, outputs) in zip(
            runs, ((13, 3), (17, 5), (23, 9)), strict=True
        ):
            step_id = await start_native_run(opened, run.context_id, run.run_id)
            await _inference(opened, run, step_id, inputs, outputs)
            await _exit(opened, run, step_id, _return(run))
        unrelated_step = await start_native_run(
            opened, unrelated.context_id, unrelated.run_id
        )
        await _inference(opened, unrelated, unrelated_step, 101, 19)
        await _exit(opened, unrelated, unrelated_step, _return(unrelated))
        collision = await _admit(opened, second.context_id, str(root.run_id))
        collision_step = await start_native_run(
            opened, collision.context_id, collision.run_id
        )
        await _inference(opened, collision, collision_step, 103, 21)
        await _exit(opened, collision, collision_step, _return(collision))
        contained = await _contained_owner(opened, root)
        contained_step = await start_native_run(
            opened, contained.context_id, contained.run_id
        )
        await _inference(opened, contained, contained_step, 107, 23)
        await _exit(opened, contained, contained_step, _return(contained))
        usages = [await _usage(opened, run) for run in (*runs, contained, unrelated)]
        # A Context counts its own Runs, the one that reused another Context's
        # Run id included, and nothing a Context below it or beside it spent.
        assert tuple((usage.input_tokens, usage.output_tokens) for usage in usages) == (
            (13, 3),
            (17, 5),
            (23 + 103, 9 + 21),
            (107, 23),
            (101, 19),
        )
        view_groups = [await _steps(opened, run) for run in runs]
        views = tuple(view for group in view_groups for view in group)
        identities = tuple(
            (view.context_id, view.inference_id, view.code_run_id) for view in views
        )
        assert len(identities) == len(set(identities))
        assert {(view.context_id, view.inference_id) for view in views} == {
            (run.context_id, run.run_id) for run in runs
        }
        assert (await _result(opened, root)).step_count == 1
        assert (await _result(opened, second)).step_count == 2
        assert usages[0].total_cost == pytest.approx((13 * 2 + 3 * 4) / 1_000_000)
        assert usages[0].cost_basis is CostBasis.PRICE_TABLE
        assert (
            run_by_id(
                await opened.contexts.snapshot(unrelated.context_id), unrelated.run_id
            ).phase
            is RunPhase.SUCCEEDED
        )


async def test_a_newly_created_task_does_not_inherit_another_tasks_transient_state(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(tmp_path) as opened:
        root = await _new_owner(opened, "failed")
        step_id = await start_native_run(opened, root.context_id, root.run_id)
        error = RunFailure(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary="Fixture failure"),
            agent_sentence="Fixture failure",
            exit_code=3,
        )
        await _exit(
            opened,
            root,
            step_id,
            RunFail(error=error, origin=RunFailureClaimOrigin.SYSTEM_TERMINAL),
        )
        fresh = await _admit(opened, root.context_id, "fresh")
        state = await opened.contexts.snapshot(root.context_id)
        failed, record = run_by_id(state, root.run_id), run_by_id(state, fresh.run_id)
        assert failed.phase is RunPhase.FAILED
        assert failed.error is not None
        assert record.phase is RunPhase.QUEUED
        assert record.attempt is None
        assert record.error is None
        assert record.wait_reason is None
        assert record.started_at is None
        assert record.settled_at is None
        assert state.steps_of(fresh.run_id) == ()
        assert state.next_step_seq() == StepSeq(len(state.steps_of(root.run_id)))


async def test_suspended_wait_state_remains_owned_by_its_own_task(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(tmp_path) as opened:
        root = await _new_owner(opened, "running")
        sibling = await _new_owner(opened, "waiting")
        await start_native_run(opened, root.context_id, root.run_id)
        sibling_step = await start_native_run(
            opened, sibling.context_id, sibling.run_id
        )
        await _exit(
            opened,
            sibling,
            sibling_step,
            RunWait(
                message_ids=(), reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED)
            ),
        )
        waiting = run_by_id(
            await opened.contexts.snapshot(sibling.context_id), sibling.run_id
        )
        active = run_by_id(await opened.contexts.snapshot(root.context_id), root.run_id)
        assert waiting.phase is RunPhase.WAITING
        assert waiting.wait_reason is not None
        assert waiting.wait_reason.kind is RunWaitReasonKind.REQUESTED
        assert active.phase is RunPhase.RUNNING
        assert active.wait_reason is None
        assert (await opened.contexts.snapshot(root.context_id)).active_step(
            root.run_id
        ) is not None


async def test_a_task_without_children_or_work_reports_valid_zero_totals(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(tmp_path) as opened:
        run = await _new_owner(opened, "empty")
        state = await opened.contexts.snapshot(run.context_id)
        assert state.next_step_seq() == StepSeq(0)
        assert state.steps_of(run.run_id) == ()
        assert state.active_step(run.run_id) is None
        record = run_by_id(state, run.run_id)
        assert record.phase is RunPhase.QUEUED
        assert record.error is None
        result = await _result(opened, run)
        assert result.status is RunOutcomeStatus.PENDING
        assert context_execution_status(state) is ContextExecutionStatus.WORKING
        assert result.step_count == 0
        usage = await _usage(opened, run)
        assert usage.input_tokens is None
        assert usage.output_tokens is None
        assert usage.total_tokens is None
        assert usage.cached_input_tokens is None
        assert usage.cache_write_input_tokens is None
        assert usage.uncached_input_tokens is None
        assert usage.cache_hit_rate is None
        assert usage.total_cost == 0
        assert usage.cost_basis is CostBasis.NONE


async def test_terminal_task_status_agrees_with_the_committed_lifecycle_history(
    tmp_path: Path,
) -> None:
    async with historical_external_runs(
        tmp_path,
        execution_config=ExecutionConfig(
            runtime_operation_timeout_seconds=5, max_system_recovery_restarts=0
        ),
    ) as opened:
        succeeded = await _new_owner(opened, "success")
        step_id = await start_native_run(opened, succeeded.context_id, succeeded.run_id)
        started_step = (await opened.contexts.snapshot(succeeded.context_id)).step(
            step_id
        )
        chosen_at = OccurredAt(float(started_step.started_at) + 35)
        await _exit(opened, succeeded, step_id, _return(succeeded), at=float(chosen_at))
        record = run_by_id(
            await opened.contexts.snapshot(succeeded.context_id), succeeded.run_id
        )
        success = await _result(opened, succeeded)
        assert record.phase is RunPhase.SUCCEEDED
        assert record.settled_at == chosen_at
        terminal_step = (await opened.contexts.snapshot(succeeded.context_id)).step(
            step_id
        )
        assert terminal_step.terminal_at == chosen_at
        assert success.status is RunOutcomeStatus.RETURNED
        assert success.error is None
        assert record.error is None
        # The Host admits under its configured ceiling of no recovery.
        failed = await _new_owner(opened, "failure", system_recovery_ceiling=0)
        failed_step = await start_native_run(opened, failed.context_id, failed.run_id)
        error = RunFailure(
            category=ErrorCategory.SANDBOX_FAILED,
            developer=DeveloperDiagnostic(summary="Recorded sandbox failure"),
            agent_sentence="Recorded sandbox failure",
            exit_code=7,
        )
        await _exit(
            opened,
            failed,
            failed_step,
            RunFail(error=error, origin=RunFailureClaimOrigin.SYSTEM_TERMINAL),
        )
        failure_record = run_by_id(
            await opened.contexts.snapshot(failed.context_id), failed.run_id
        )
        assert failure_record.phase is RunPhase.FAILED
        failure = await _result(opened, failed)
        # A final system failure fails the Run with its cause.
        assert failure.status is RunOutcomeStatus.FAILED
        assert context_execution_status(failure.state) is ContextExecutionStatus.FAILED
        assert failure.output is None
        assert failure.error is not None
        assert failure.failure_origin is RunFailureClaimOrigin.SYSTEM_TERMINAL
        assert (
            failure_record.failure_claim_origin is RunFailureClaimOrigin.SYSTEM_TERMINAL
        )
        assert failure_record.error is not None
        assert failure_record.error.exit_code == 7
        assert failure_record.error.category is ErrorCategory.SANDBOX_FAILED
