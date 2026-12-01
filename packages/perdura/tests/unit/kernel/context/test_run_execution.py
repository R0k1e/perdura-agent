"""Native execution commits one Context-owned Run and exact Step evidence."""

from __future__ import annotations

from hashlib import sha256

import pytest
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_read_capture import CapturedFileRead
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.commands import AdmitRun
from perdura.kernel.context.definitions import (
    context_message_definitions,
)
from perdura.kernel.context.execution_input import carry_pending_input
from perdura.kernel.context.lifecycle_commands import RequestContextClose
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.skill.commands import (
    ActivateRunSkill,
    skill_command_definitions,
    skill_message_definitions,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    StartWorkItem,
    WorkItemOrigin,
    WorkPhase,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.execution_identity import derive_step_terminal_message_id
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    CancellationReason,
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_generation import NamespaceManifestChecksum
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.sandbox_errors import (
    SandboxComputeCeilingExceeded,
    SandboxCrashError,
    SandboxExecDeadlineExceeded,
    TaskEnvironmentUnavailable,
    runtime_failure_origin,
)
from perdura.kernel.execution.skill import ExecutionSkillPin
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.boundary_refusal import RunBoundaryKind
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.commands import (
    CancelRun,
    FailRun,
    RecordStepExit,
    RecoverInterruptedStep,
    RunContinue,
    RunFail,
    RunReturn,
    RunWait,
    StartRun,
    StartStep,
)
from perdura.kernel.run.context_budget_unrelievable import (
    RUN_CONTEXT_BUDGET_UNRELIEVABLE,
    RecordContextBudgetUnrelievable,
    RunContextBudgetUnrelievable,
)
from perdura.kernel.run.continuation import RunContinuation
from perdura.kernel.run.continuation_planner import (
    CurrentStateRunContinuationPlanner,
    RunStepAdmission,
)
from perdura.kernel.run.definitions import FAIL_RUN
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.interrupted_step_recovery import plan_interrupted_step_recovery
from perdura.kernel.run.messages import RunChanged, StepExitRecorded
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.special_requests import (
    RUN_MAINTENANCE_REQUESTED,
    MaintenanceEvidenceStepRef,
    RequestRunMaintenance,
)
from perdura.kernel.syscall.commands import (
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import ValidationError

SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


_EMPTY_SETTINGS = ExecutionSettings()
_AUTHORIZATION_STEP_ID = StepId("step")


def _state(
    settings: ExecutionSettings = _EMPTY_SETTINGS,
    *,
    plugin_bindings: tuple[PluginBinding, ...] = (),
) -> ContextState:
    cid = ContextId("research")
    initial = ContextState(
        record=ContextRecord(
            context_id=cid,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Research",
            goal="Durable goal",
            declarations=ContextDeclarations(
                settings=settings, plugin_bindings=plugin_bindings
            ),
        ),
        definition_pins=retain_definition_pins((), plugin_bindings),
    )
    initial = bind_responsible(initial)
    return admit_run(
        initial,
        RunInvocation(
            context_id=cid,
            run_id=RunId("first"),
            operation_id=OperationId("invoke"),
        ),
        ContextLineage(nodes=(initial.record,)),
        configuration=resolve_context(ContextLineage(nodes=(initial.record,))),
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )


def _apply(state: ContextState, name: str, data) -> ContextState:
    # Steps applied here are identical filler; the no-progress limit is not
    # what these cases are about.
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(
                runtime_operation_timeout_seconds=5, max_steps_without_progress=1_000
            )
        )
        if str(item.name) == name
    )
    for message in definition.decision(data, state):
        reducer = next(
            item.reducer
            for item in context_message_definitions()
            if item.name == message.meta.name
        )
        result = reducer(state, message)
        assert isinstance(result, ContextState)
        state = result
    return state


def _fresh_execution(state: ContextState) -> ContextState:
    context = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={"opened_message_id": MessageId("opened")}
            )
        }
    )
    queued = _apply(
        context,
        "context.admit_run",
        AdmitRun(
            invocation=RunInvocation(
                context_id=context.record.context_id,
                run_id=RunId("replacement"),
                operation_id=OperationId("replacement"),
                wake_message_id=MessageId("recovery-wake"),
                recovery_of=context.runs[-1].invocation.run_id,
            ),
            lineage=ContextLineage(nodes=(context.record,)),
            configuration=resolve_context(ContextLineage(nodes=(context.record,))),
            responsible=read_responsible(context),
            message_id=MessageId("replacement-admitted"),
            occurred_at=OccurredAt(4),
            source=SOURCE,
            system_recovery_ceiling=3,
        ),
    )
    return _apply(
        queued,
        "run.start",
        StartRun(
            context_id=context.record.context_id,
            run_id=RunId("replacement"),
            message_id=MessageId("replacement-started"),
            occurred_at=OccurredAt(5),
            source=SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId("replacement-start")
            ),
        ),
    )


def _running(state: ContextState | None = None) -> ContextState:
    return _apply(
        _state() if state is None else state,
        "run.start",
        StartRun(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            message_id=MessageId("started"),
            occurred_at=OccurredAt(1),
            source=SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId("actual-start-fixture")
            ),
        ),
    )


def _step(state: ContextState, mode: StepMode = StepMode.NORMAL) -> ContextState:
    return _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            seq=StepSeq(0),
            attempt=1,
            inbox_message_ids=(),
            mode=mode,
            message_id=MessageId("step-start"),
            occurred_at=OccurredAt(2),
            source=SOURCE,
        ),
    )


def test_step_is_owned_once_and_requires_the_exact_attempt() -> None:
    running = _running()
    opened = _step(running)
    assert opened.run(RunId("first")).phase is RunPhase.RUNNING
    assert opened.run(RunId("first")).step_ids == (StepId("step"),)
    assert opened.step(StepId("step")).context_id == ContextId("research")
    assert opened.step(StepId("step")).run_id == RunId("first")
    with pytest.raises(ValueError, match="active Step"):
        _step(opened)
    before = opened.model_dump()
    with pytest.raises(ValueError, match="attempt"):
        _execution_decision(
            "run.record_step_exit",
            _ordinary_exit().model_copy(update={"attempt": 2}),
            opened,
        )
    assert opened.model_dump() == before


def test_settled_step_continues_without_closing_context_or_creating_results() -> None:
    opened = _step(_running())
    settled = _apply(
        opened,
        "run.record_step_exit",
        RecordStepExit(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            transition=RunContinue(),
            message_id=MessageId("ended"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
    )
    assert settled.step(StepId("step")).terminal.kind is StepTerminalKind.COMPLETED
    assert settled.run(RunId("first")).phase is RunPhase.RUNNING
    assert tuple(head for item in settled.work.items for head in item.results) == tuple(
        item.results for item in opened.work.items
    )
    assert settled.record == opened.record


@pytest.mark.parametrize("mode", [StepMode.MAINTENANCE, StepMode.COMPRESSION])
def test_special_wait_records_policy_denial_without_settling_run(
    mode: StepMode,
) -> None:
    opened = _step(_running(), mode)
    command = RecordStepExit(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        step_id=StepId("step"),
        attempt=1,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=StepOutput(value=None), error=None
        ),
        transition=RunWait(message_ids=(MessageId("input"),)),
        message_id=MessageId("ended"),
        occurred_at=OccurredAt(3),
        source=SOURCE,
    )
    settled = _apply(opened, "run.record_step_exit", command)
    terminal = settled.step(StepId("step")).terminal
    assert terminal is not None
    assert terminal.kind is StepTerminalKind.FAILED
    assert terminal.error.category is ErrorCategory.POLICY_DENIED
    assert settled.run(RunId("first")).phase is RunPhase.RUNNING


def test_system_failure_names_and_closes_the_exact_open_step() -> None:
    opened = _step(_running())
    command = FailRun(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        open_step_id=StepId("foreign"),
        error=RunFailure(
            category=ErrorCategory.SANDBOX_FAILED,
            developer=DeveloperDiagnostic(
                summary="Exit acknowledgement budget exhausted"
            ),
            agent_sentence="Exit acknowledgement budget exhausted",
            exit_code=1,
        ),
        origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
        execution_evidence=StepExecutionEvidence(
            code_began=True, outcome_unknown_operation_ids=()
        ),
        message_id=MessageId("failed"),
        occurred_at=OccurredAt(3),
        source=SOURCE,
    )
    with pytest.raises(ValueError, match="no longer open"):
        _apply(opened, "run.fail", command)
    actual = command.model_copy(update={"open_step_id": StepId("step")})
    batch = _execution_decision("run.fail", actual, opened)
    assert isinstance(batch[0].data, StepExitRecorded)
    assert isinstance(batch[1].data, RunChanged)
    assert batch[0].meta.id == derive_step_terminal_message_id(MessageId("step-start"))
    assert batch[0].data.terminal.error.category == command.error.category
    assert batch[0].data.terminal.error.developer == command.error.developer
    assert batch[1].data.run.error == command.error
    settled = _apply(opened, "run.fail", actual)
    assert settled.run(RunId("first")).phase is RunPhase.FAILED
    assert settled.step(StepId("step")).terminal.kind is StepTerminalKind.ERROR
    assert (
        settled.run(RunId("first")).failure_claim_origin
        is RunFailureClaimOrigin.SYSTEM_TERMINAL
    )


def test_step_read_capture_commits_to_the_same_context_operation_authority() -> None:
    opened = _step(_running())
    settled = _apply(
        opened,
        "run.record_step_exit",
        RecordStepExit(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            transition=RunContinue(),
            captured_file_reads=(
                CapturedFileRead(
                    operation_id=OperationId("actual-read"),
                    op_name="file.read",
                    path="/workspace/report.txt",
                    content_hash="recorded-content-hash",
                    byte_size=12,
                ),
            ),
            message_id=MessageId("ended-with-read"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
    )
    operation = settled.operations.get(OperationId("actual-read"))
    assert operation is not None
    assert operation.context_id == ContextId("research")
    assert operation.run_id == RunId("first")
    assert operation.origin == StepOperationOrigin(step_id=StepId("step"))
    assert operation.phase is OperationPhase.SETTLED
    assert operation.outcome is OperationOutcome.SUCCEEDED
    assert settled.step(StepId("step")).terminal is not None


def test_return_is_refused_while_context_work_remains_open() -> None:
    opened = _step(_running())
    planned = _apply(
        opened,
        "work.create",
        CreateWorkItem(
            context_id=ContextId("research"),
            work_item_id=WorkItemId("ongoing-plan"),
            goal="Long-lived responsibility",
            done_when=("Its result is accepted",),
            initial_refs=(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("plan-created"),
            occurred_at=OccurredAt(2),
        ),
    )
    value = python_value_ref("answer")
    settled = _apply(
        planned,
        "run.record_step_exit",
        RecordStepExit(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=value),
                error=None,
            ),
            transition=RunReturn(value=value),
            message_id=MessageId("returned"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
    )
    assert settled.run(RunId("first")).phase is RunPhase.RUNNING
    terminal = settled.step(StepId("step")).terminal
    assert terminal is not None
    assert terminal.kind is StepTerminalKind.FAILED
    assert terminal.error is not None
    refusal = terminal.error.boundary_refusal
    assert refusal is not None
    assert refusal.boundary is RunBoundaryKind.SUCCEED
    assert [held.work_item_id for held in refusal.held_by] == [
        WorkItemId("ongoing-plan")
    ]
    assert settled.record.goal_outcome is None
    assert settled.work.require(WorkItemId("ongoing-plan")).phase is WorkPhase.READY
    assert settled.record.goal == opened.record.goal
    assert settled.record.goal_signature == opened.record.goal_signature
    assert settled.record.control_revision == opened.record.control_revision
    assert tuple(head for item in settled.work.items for head in item.results) == tuple(
        item.results for item in opened.work.items
    )


def test_carrying_pending_input_does_not_advance_control_revision() -> None:
    opened = _running()
    carried = carry_pending_input(opened, RunId("first"))
    assert carried.record.control_revision == opened.record.control_revision


def test_wait_with_active_context_work_requires_a_real_waker() -> None:
    opened = _step(_running())
    created = _apply(
        opened,
        "work.create",
        CreateWorkItem(
            context_id=ContextId("research"),
            work_item_id=WorkItemId("active-plan"),
            goal="Collect evidence",
            done_when=("Evidence is recorded",),
            initial_refs=(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("plan-created"),
            occurred_at=OccurredAt(2),
        ),
    )
    active = _apply(
        created,
        "work.start",
        StartWorkItem(
            work_item_id=WorkItemId("active-plan"),
            message_id=MessageId("plan-started"),
            occurred_at=OccurredAt(2),
        ),
    )
    settled = _apply(
        active,
        "run.record_step_exit",
        RecordStepExit(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            transition=RunWait(message_ids=()),
            message_id=MessageId("park-refused"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
    )
    assert settled.run(RunId("first")).phase is RunPhase.RUNNING
    terminal = settled.step(StepId("step")).terminal
    assert terminal is not None and terminal.error is not None
    assert terminal.error.boundary_refusal.held_by[0].work_item_id == WorkItemId(
        "active-plan"
    )


def test_runtime_replacement_requires_closed_step_and_commits_a_new_attempt() -> None:
    opened = _step(_running())
    with pytest.raises(ValueError, match="latest settled execution"):
        _fresh_execution(opened)
    recovered = _apply(
        opened,
        "run.recover_interrupted_step",
        RecoverInterruptedStep(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Runtime lost"),
                agent_sentence="Runtime lost",
                location="runtime",
            ),
            interruption=StepInterruptionEvidence(
                recovered_by=SOURCE.component_id,
                # Only a Step whose code began fails its execution; one whose
                # code never began continues the same execution instead.
                execution=StepExecutionEvidence(
                    code_began=True, outcome_unknown_operation_ids=()
                ),
                inbox_disposition=InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN,
            ),
            message_id=MessageId("interrupted"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
    )
    replaced = _fresh_execution(recovered)
    previous, current = (
        recovered.run(RunId("first")),
        replaced.run(RunId("replacement")),
    )
    assert previous.phase is RunPhase.FAILED
    assert replaced.run(RunId("first")) == previous
    assert current.attempt == 1
    assert current.system_recovery_restarts == 1
    assert current.invocation.run_id != previous.invocation.run_id
    assert current.started_at != previous.started_at


def test_a_step_interrupted_before_its_code_began_continues_its_run() -> None:
    opened = _step(_running())
    (command,) = plan_interrupted_step_recovery(
        opened, recovered_by=SOURCE.component_id, occurred_at=OccurredAt(3)
    )
    recovered = _apply(opened, str(command.name), command.data)
    run = recovered.run(RunId("first"))
    assert run.phase is RunPhase.RUNNING
    assert run.error is None
    assert recovered.active_step(RunId("first")) is None
    terminal = recovered.step(StepId("step")).terminal
    assert terminal is not None
    assert terminal.interrupted_before_code


@pytest.mark.parametrize("stop_kind", ("close", "cancel"))
def test_a_recovery_planned_before_a_stop_preserves_the_later_request(
    stop_kind: str,
) -> None:
    initial = _state()
    opened = _step(
        _running(
            initial.model_copy(
                update={
                    "record": initial.record.model_copy(
                        update={"opened_message_id": MessageId("opened")}
                    )
                }
            )
        )
    )
    planned = plan_interrupted_step_recovery(
        opened, recovered_by=SOURCE.component_id, occurred_at=OccurredAt(4)
    )
    if stop_kind == "close":
        stopped = _apply(
            opened,
            "context.request_close",
            RequestContextClose(
                context_id=opened.record.context_id,
                expected_revision=opened.record.revision,
                message_id=MessageId("close"),
                occurred_at=OccurredAt(3),
                source=SOURCE,
            ),
        )
        expected_reason = CancellationReason.USER_REQUESTED
    else:
        expected_reason = CancellationReason.PARENT_CANCELLED
        stopped = _apply(
            opened,
            "run.cancel",
            CancelRun(
                context_id=opened.record.context_id,
                run_id=RunId("first"),
                reason=expected_reason,
                mode=CancellationMode.GRACEFUL,
                mode_origin=CancellationModeOrigin.REQUESTED,
                message_id=MessageId("cancel"),
                occurred_at=OccurredAt(3),
                source=SOURCE,
            ),
        )
    for command in planned:
        stopped = _apply(stopped, str(command.name), command.data)
    terminal = stopped.step(StepId("step")).terminal
    assert terminal is not None
    assert terminal.kind is StepTerminalKind.CANCELLED
    assert terminal.cancellation_reason is expected_reason
    assert terminal.cancellation_mode is CancellationMode.GRACEFUL
    assert terminal.cancellation_mode_origin is CancellationModeOrigin.REQUESTED
    assert terminal.execution == StepExecutionEvidence(
        code_began=False, outcome_unknown_operation_ids=()
    )
    assert terminal.progress is None
    assert stopped.run(RunId("first")).phase is RunPhase.CANCELLED


def test_hard_cancel_settles_exact_open_step_with_execution_evidence() -> None:
    opened = _step(_running())
    cancelled = _apply(
        opened,
        "run.cancel",
        CancelRun(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            mode=CancellationMode.HARD,
            mode_origin=CancellationModeOrigin.ESCALATED,
            message_id=MessageId("cancelled-hard"),
            occurred_at=OccurredAt(4),
            source=SOURCE,
        ),
    )
    run = cancelled.run(RunId("first"))
    terminal = cancelled.step(StepId("step")).terminal
    assert run.phase is RunPhase.CANCELLED
    assert terminal is not None and terminal.kind is StepTerminalKind.CANCELLED
    assert terminal.execution == StepExecutionEvidence(
        code_began=False, outcome_unknown_operation_ids=()
    )
    assert terminal.cancellation_mode_origin is CancellationModeOrigin.ESCALATED
    assert cancelled.active_step(RunId("first")) is None


def test_budget_crossing_is_owned_by_the_actual_next_run_admission() -> None:
    state = _running()
    command = RecordContextBudgetUnrelievable(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        crossing=ContextBudgetCrossing(
            step_index=StepSeq(0), projected_tokens=1500, context_window=1000
        ),
        message_id=MessageId("budget-crossing"),
        occurred_at=OccurredAt(2),
        source=SOURCE,
    )
    facts = _execution_decision(
        "run.record_context_budget_unrelievable", command, state
    )
    assert len(facts) == 1
    fact = facts[0]
    assert fact.meta.name == RUN_CONTEXT_BUDGET_UNRELIEVABLE
    assert fact.meta.id == command.message_id
    assert fact.meta.at == command.occurred_at
    assert fact.data == RunContextBudgetUnrelievable(
        context_id=command.context_id,
        run_id=command.run_id,
        **command.crossing.model_dump(),
    )
    recorded = _apply(state, "run.record_context_budget_unrelievable", command)
    assert recorded.conversation.context_budget_crossings == (command.crossing,)
    restored = ContextState.model_validate_json(recorded.model_dump_json())
    assert restored.conversation.context_budget_crossings == (command.crossing,)
    with pytest.raises(ValueError, match="Run is absent"):
        _apply(
            state,
            "run.record_context_budget_unrelievable",
            command.model_copy(update={"run_id": RunId("unadmitted")}),
        )
    with pytest.raises(ValueError, match="already recorded"):
        _apply(restored, "run.record_context_budget_unrelievable", command)
    with pytest.raises(ValueError, match="actual next Step"):
        _apply(
            state,
            "run.record_context_budget_unrelievable",
            command.model_copy(
                update={
                    "crossing": command.crossing.model_copy(
                        update={"step_index": StepSeq(2)}
                    )
                }
            ),
        )


def test_budget_crossings_append_across_successive_run_step_admissions() -> None:
    command = RecordContextBudgetUnrelievable(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        crossing=ContextBudgetCrossing(
            step_index=StepSeq(0), projected_tokens=91_000, context_window=100_000
        ),
        message_id=MessageId("first-crossing"),
        occurred_at=OccurredAt(2),
        source=SOURCE,
    )
    recorded = _apply(_running(), "run.record_context_budget_unrelievable", command)
    settled = _apply(_step(recorded), "run.record_step_exit", _ordinary_exit())
    next_crossing = ContextBudgetCrossing(
        step_index=StepSeq(1), projected_tokens=92_000, context_window=100_000
    )
    appended = _apply(
        settled,
        "run.record_context_budget_unrelievable",
        command.model_copy(
            update={
                "crossing": next_crossing,
                "message_id": MessageId("next-crossing"),
                "occurred_at": OccurredAt(5),
            }
        ),
    )
    assert recorded.conversation.context_budget_crossings == (command.crossing,)
    assert appended.conversation.context_budget_crossings == (
        command.crossing,
        next_crossing,
    )
    restored = ContextState.model_validate_json(appended.model_dump_json())
    assert restored.conversation.context_budget_crossings == (
        command.crossing,
        next_crossing,
    )


def test_native_continuation_plans_a_window_before_host_mints_a_step() -> None:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, _ = compose_effective_message_definition_registry(registry)
    planner = CurrentStateRunContinuationPlanner(
        message_definitions=definitions,
        retained_turn_window=RetainedTurnWindow.jumping(bound=2, ceiling=4, floor=0),
        compactable_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        context_budget_measured_factor=0.8,
        context_budget_estimated_factor=0.8,
        model_context_windows={"test": 10000},
        code_context_keep_steps=1,
        replay_retained_calls=False,
    )
    state = _running()
    admission = planner.plan(
        state,
        state.run(RunId("first")),
        enabling_message_id=MessageId("started"),
        occurred_at=OccurredAt(2),
    )
    assert isinstance(admission, RunStepAdmission)
    assert admission.mode is StepMode.NORMAL
    assert admission.retained_turn_window.floor == 0
    assert state.steps == ()
    with pytest.raises(ValueError, match="between Steps"):
        opened = _step(state)
        planner.plan(
            opened,
            opened.run(RunId("first")),
            enabling_message_id=MessageId("step-start"),
            occurred_at=OccurredAt(3),
        )


def test_ceiling_crossing_requests_maintenance_with_exact_committed_steps() -> None:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, _ = compose_effective_message_definition_registry(registry)
    planner = CurrentStateRunContinuationPlanner(
        message_definitions=definitions,
        retained_turn_window=RetainedTurnWindow.jumping(bound=2, ceiling=4, floor=0),
        compactable_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        context_budget_measured_factor=0.8,
        context_budget_estimated_factor=0.8,
        model_context_windows={"test": 10000},
        code_context_keep_steps=1,
        replay_retained_calls=False,
    )
    state = _running()
    for index in range(5):
        state = _apply(
            state,
            "run.start_step",
            StartStep(
                context_id=ContextId("research"),
                run_id=RunId("first"),
                step_id=StepId(f"ordinary-{index}"),
                seq=StepSeq(index),
                attempt=1,
                inbox_message_ids=(),
                retained_turn_window=RetainedTurnWindow.jumping(
                    bound=2, ceiling=4, floor=0
                ),
                message_id=MessageId(f"start-{index}"),
                occurred_at=OccurredAt(2 * index + 2),
                source=SOURCE,
            ),
        )
        state = _apply(
            state,
            "run.record_step_exit",
            RecordStepExit(
                context_id=ContextId("research"),
                run_id=RunId("first"),
                step_id=StepId(f"ordinary-{index}"),
                attempt=1,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
                transition=RunContinue(),
                message_id=MessageId(f"exit-{index}"),
                occurred_at=OccurredAt(2 * index + 3),
                source=SOURCE,
            ),
        )
    continuation = planner.plan(
        state,
        state.run(RunId("first")),
        enabling_message_id=MessageId("exit-4"),
        occurred_at=OccurredAt(12),
    )
    assert isinstance(continuation, RunContinuation)
    assert isinstance(continuation.command.data, RequestRunMaintenance)
    assert tuple(
        reference.step_id for reference in continuation.command.data.evidence_steps
    ) == tuple(StepId(f"ordinary-{index}") for index in range(5))
    assert continuation.command.data.effective_interval_steps == 5
    assert state.conversation.latest_window.floor == 0


@pytest.mark.parametrize("frozen_window,current_window", ((1, 10000), (10000, 1)))
def test_continuation_uses_the_admitted_context_model_instead_of_the_current_default(
    frozen_window: int,
    current_window: int,
) -> None:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    state = _apply(
        _state(ExecutionSettings(default_model_id="frozen-model")),
        "run.start",
        StartRun(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            message_id=MessageId("started"),
            occurred_at=OccurredAt(1),
            source=SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId("model-start")
            ),
        ),
    )
    state = _step(state)
    state = _apply(
        state,
        "syscall.record_request",
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=OperationId(
                derive_operation_id(
                    step_id="step", operation_ordinal=DECISION_OPERATION_ORDINAL
                )
            ),
            context_id=ContextId("research"),
            run_id=RunId("first"),
            origin=StepOperationOrigin(step_id=StepId("step")),
            request=SyscallRequest(
                name=SyscallName("model.infer"),
                result_authority=MessageAuthority.RUNTIME,
                tool_name=None,
                invocation_key=None,
                arguments={
                    "driver": {
                        "kind": "llm",
                        "model_id": "frozen-model",
                        "description": "",
                    }
                },
            ),
            message_id=MessageId("inference-requested"),
            occurred_at=OccurredAt(2),
            deadline_at=None,
        ),
    )
    state = _apply(
        state,
        "syscall.record_execution_started",
        RecordSyscallExecutionStarted(
            operation_id=OperationId(
                derive_operation_id(
                    step_id="step", operation_ordinal=DECISION_OPERATION_ORDINAL
                )
            ),
            message_id=MessageId("inference-executing"),
            occurred_at=OccurredAt(2),
        ),
    )
    state = _apply(
        state,
        "syscall.record_success",
        RecordSyscallSuccess(
            operation_id=OperationId(
                derive_operation_id(
                    step_id="step", operation_ordinal=DECISION_OPERATION_ORDINAL
                )
            ),
            message_id=MessageId("inference-succeeded"),
            occurred_at=OccurredAt(3),
            result=SyscallResult(
                value={
                    "content": "Continue.",
                    "finish_reason": "stop",
                    "usage": {"input_tokens": 500},
                }
            ),
        ),
    )
    state = _apply(
        state,
        "run.record_step_exit",
        RecordStepExit(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            transition=RunContinue(),
            message_id=MessageId("model-step-ended"),
            occurred_at=OccurredAt(4),
            source=SOURCE,
        ),
    )
    state = _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("second"),
            seq=StepSeq(1),
            attempt=1,
            inbox_message_ids=(),
            retained_turn_window=RetainedTurnWindow.jumping(
                bound=1, ceiling=4, floor=0
            ),
            message_id=MessageId("second-started"),
            occurred_at=OccurredAt(5),
            source=SOURCE,
        ),
    )
    state = _apply(
        state,
        "run.record_step_exit",
        RecordStepExit(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("second"),
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            transition=RunContinue(),
            message_id=MessageId("second-ended"),
            occurred_at=OccurredAt(6),
            source=SOURCE,
        ),
    )
    planner = CurrentStateRunContinuationPlanner(
        message_definitions=definitions,
        retained_turn_window=RetainedTurnWindow.jumping(bound=1, ceiling=4, floor=0),
        compactable_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        context_budget_measured_factor=0.8,
        context_budget_estimated_factor=0.8,
        model_context_windows={
            "frozen-model": frozen_window,
            "current-model": current_window,
        },
        code_context_keep_steps=1,
        replay_retained_calls=False,
    )
    decision = planner.plan(
        state,
        state.run(RunId("first")),
        enabling_message_id=MessageId("second-ended"),
        occurred_at=OccurredAt(7),
    )
    if frozen_window == 1:
        assert isinstance(decision, RunContinuation)
        assert isinstance(decision.command.data, RecordContextBudgetUnrelievable)
        assert decision.command.data.crossing.context_window == frozen_window
    else:
        assert isinstance(decision, RunStepAdmission)


def _system_failure(
    *,
    origin: RunFailureClaimOrigin = RunFailureClaimOrigin.SYSTEM_TERMINAL,
    open_step_id: StepId | None = None,
) -> FailRun:
    return FailRun(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        error=RunFailure(
            category=ErrorCategory.SANDBOX_FAILED,
            developer=DeveloperDiagnostic(summary="Runtime lost"),
            agent_sentence="Runtime lost",
            exit_code=1,
        ),
        origin=origin,
        open_step_id=open_step_id,
        execution_evidence=StepExecutionEvidence(
            code_began=False, outcome_unknown_operation_ids=()
        ),
        message_id=MessageId("system-failed"),
        occurred_at=OccurredAt(3),
        source=SOURCE,
    )


def test_system_failure_command_refuses_an_agent_claim() -> None:
    with pytest.raises(ValidationError):
        _system_failure(origin=RunFailureClaimOrigin.AGENT_CLAIMED)


def test_context_command_registry_refuses_an_unvalidated_agent_failure_claim() -> None:
    registry = CommandDefinitionRegistry()
    for definition in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    ):
        registry.register(definition)
    registry.close()
    unvalidated = _system_failure().model_copy(
        update={"origin": RunFailureClaimOrigin.AGENT_CLAIMED}
    )
    with pytest.raises(ValidationError):
        registry.decide(
            Command(
                command_id=CommandId("invalid-system-origin"),
                name=FAIL_RUN,
                data=unvalidated,
            ),
            _running(),
        )


def _execution_decision(name: str, data, state: ContextState):
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == name
    )
    return definition.decision(data, state)


def _ordinary_exit(*, errored: bool = False) -> RecordStepExit:
    return RecordStepExit(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        step_id=StepId("step"),
        attempt=1,
        terminal=StepTerminal(
            kind=StepTerminalKind.ERROR if errored else StepTerminalKind.COMPLETED,
            output=None if errored else StepOutput(value=None),
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Execution lost"),
                agent_sentence="Execution lost",
                location="sandbox",
            )
            if errored
            else None,
        ),
        transition=RunContinue(),
        message_id=MessageId("step-ended"),
        occurred_at=OccurredAt(4),
        source=SOURCE,
    )


def _cancel_command(mode: CancellationMode) -> CancelRun:
    return CancelRun(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        mode=mode,
        reason=CancellationReason.USER_REQUESTED,
        mode_origin=CancellationModeOrigin.REQUESTED,
        message_id=MessageId(f"cancel-{mode.value}"),
        occurred_at=OccurredAt(3),
        source=SOURCE,
    )


def test_system_failure_refuses_a_settled_step_without_failing_its_running_run() -> (
    None
):
    settled = _apply(_step(_running()), "run.record_step_exit", _ordinary_exit())
    assert settled.run(RunId("first")).phase is RunPhase.RUNNING
    with pytest.raises(ValueError, match="no longer open"):
        _execution_decision(
            "run.fail", _system_failure(open_step_id=StepId("step")), settled
        )
    assert settled.run(RunId("first")).phase is RunPhase.RUNNING


@pytest.mark.parametrize(
    "phase", [RunPhase.FAILED, RunPhase.SUCCEEDED, RunPhase.CANCELLED]
)
def test_system_failure_refuses_a_settled_run_before_looking_up_the_named_step(
    phase: RunPhase,
) -> None:
    if phase is RunPhase.FAILED:
        ended = _apply(_running(), "run.fail", _system_failure())
    elif phase is RunPhase.CANCELLED:
        ended = _apply(_running(), "run.cancel", _cancel_command(CancellationMode.HARD))
    else:
        ended = _apply(
            _step(_running()),
            "run.record_step_exit",
            _ordinary_exit().model_copy(
                update={
                    "transition": RunReturn(value=python_value_ref("returned")),
                    "terminal": StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=StepOutput(value=python_value_ref("returned")),
                        error=None,
                    ),
                }
            ),
        )
    assert ended.run(RunId("first")).phase is phase
    before = ended.model_dump()
    with pytest.raises(ValueError, match="already settled"):
        _execution_decision(
            "run.fail", _system_failure(open_step_id=StepId("missing")), ended
        )
    assert ended.model_dump() == before


def test_native_failure_fingerprint_distinguishes_only_an_explicit_step_requirement() -> (
    None
):
    registry = CommandDefinitionRegistry()
    for definition in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    ):
        registry.register(definition)
    registry.close()
    absent = _system_failure()
    omitted = FailRun.model_validate(absent.model_dump(exclude={"open_step_id"}))

    def fingerprint(data: FailRun) -> str:
        return registry.fingerprint(
            Command(command_id=CommandId("same-failure"), name=FAIL_RUN, data=data)
        )

    assert fingerprint(absent) == fingerprint(omitted)
    assert fingerprint(absent) != fingerprint(
        _system_failure(open_step_id=StepId("step"))
    )


@pytest.mark.parametrize(
    "origin",
    [RunFailureClaimOrigin.SYSTEM_LIMIT, RunFailureClaimOrigin.SYSTEM_TERMINAL],
)
def test_runtime_failure_records_its_exact_origin_in_the_fact_and_run(
    origin: RunFailureClaimOrigin,
) -> None:
    state = _running()
    command = _system_failure(origin=origin)
    (fact,) = _execution_decision("run.fail", command, state)
    assert isinstance(fact.data, RunChanged)
    assert fact.data.run.failure_claim_origin is origin
    assert fact.data.run.error == command.error
    failed = _apply(state, "run.fail", command).run(RunId("first"))
    assert failed.phase is RunPhase.FAILED
    assert failed.failure_claim_origin is origin
    assert failed.error == command.error


def test_replacement_clears_the_failed_attempts_error_and_origin() -> None:
    failed = _apply(_running(), "run.fail", _system_failure())
    restarted = _fresh_execution(failed).run(RunId("replacement"))
    assert restarted.phase is RunPhase.RUNNING
    assert restarted.error is None
    assert restarted.failure_claim_origin is None
    assert restarted.attempt == 1
    assert failed.run(RunId("first")).phase is RunPhase.FAILED


def test_recovery_preserves_historical_skill_pins_without_reusing_unavailable_skills() -> (
    None
):
    binding = PluginBinding(
        name=PluginName("research-skills"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest("a" * 64),
        binding_message_id=MessageId("skill-binding"),
    )
    state = _state(plugin_bindings=(binding,))
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={"opened_message_id": MessageId("opened")}
            )
        }
    )
    activation = ActivateRunSkill(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        plugin_name=binding.name,
        name="review",
        message_id=MessageId("skill-activated"),
        occurred_at=OccurredAt(1),
        source=SOURCE,
    )
    skill_commands = skill_command_definitions(
        skill_is_effective=lambda run, plugin, name: (
            plugin == binding.name and name == "review"
        )
    )
    activation_command = next(
        item for item in skill_commands if item.input_model is ActivateRunSkill
    )
    skill_messages = {item.name: item for item in skill_message_definitions()}
    assert activation_command.authorizer(activation, state)
    (fact,) = activation_command.decision(activation, state)
    state = skill_messages[fact.meta.name].reducer(state, fact)
    previous = state.run(RunId("first")).execution_skills

    opened = _step(_running(state))
    interrupted = _apply(
        opened,
        "run.recover_interrupted_step",
        RecoverInterruptedStep(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
            attempt=1,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Runtime lost"),
                agent_sentence="Runtime lost",
                location="runtime",
            ),
            interruption=StepInterruptionEvidence(
                recovered_by=SOURCE.component_id,
                execution=StepExecutionEvidence(
                    code_began=True, outcome_unknown_operation_ids=()
                ),
                inbox_disposition=InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN,
            ),
            message_id=MessageId("interrupted-with-skill"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
    )
    recovered = _fresh_execution(interrupted)
    assert previous == (
        ExecutionSkillPin(
            plugin_name=binding.name,
            name="review",
            activation_message_id=MessageId("skill-activated"),
        ),
    )
    assert recovered.run(RunId("first")).execution_skills == previous
    assert recovered.run(RunId("replacement")).execution_skills == ()


def _authorization_operation(
    *, phase: OperationPhase = OperationPhase.REQUEST_COMMITTED
) -> NativeOperationRecord:
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId("authorization-wait"),
        context_id=ContextId("research"),
        run_id=RunId("first"),
        origin=StepOperationOrigin(step_id=StepId("step")),
        request=SyscallRequest(
            name=SyscallName("tool.effect"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("authorization-requested"),
        deadline_at=OccurredAt(30),
        requested_at=OccurredAt(2),
        phase=phase,
        authorization=OperationAuthorization(
            state=OperationAuthorizationState.AWAITING,
            request_message_ids=(MessageId("approval-1"),),
            goal_epoch=0,
        ),
    )


def _recover(
    state: ContextState,
    *,
    unknown: tuple[OperationId, ...] = (),
    step_id: StepId = _AUTHORIZATION_STEP_ID,
    code_began: bool = True,
) -> ContextState:
    return _apply(
        state,
        "run.recover_interrupted_step",
        RecoverInterruptedStep(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=step_id,
            attempt=1,
            error=StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Runtime lost"),
                agent_sentence="Runtime lost",
                location="runtime",
            ),
            interruption=StepInterruptionEvidence(
                recovered_by=SOURCE.component_id,
                execution=StepExecutionEvidence(
                    code_began=code_began,
                    outcome_unknown_operation_ids=unknown,
                ),
                inbox_disposition=InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
                if code_began
                else InterruptedInboxDisposition.REQUEUED,
            ),
            message_id=MessageId(f"interrupted-authorization:{step_id}"),
            occurred_at=OccurredAt(3 if step_id == StepId("step") else 5),
            source=SOURCE,
        ),
    )


def test_an_interrupted_pre_effect_authorization_keeps_its_run() -> None:
    opened = _step(_running())
    opened = opened.model_copy(
        update={
            "record": opened.record.model_copy(
                update={"opened_message_id": MessageId("authorization-context-opened")}
            )
        }
    )
    waiting = _authorization_operation()
    recovered = _recover(
        opened.model_copy(
            update={"operations": NativeOperationState(operations=(waiting,))}
        )
    )

    run = recovered.run(RunId("first"))
    assert run.phase is RunPhase.RUNNING
    assert run.error is None
    assert len(recovered.runs) == 1
    operation = recovered.operations.require(OperationId("authorization-wait"))
    assert operation.phase is OperationPhase.REQUEST_COMMITTED
    assert operation.authorization == waiting.authorization


@pytest.mark.parametrize("started_later", [False, True])
def test_an_empty_later_step_preserves_only_a_safe_earlier_authorization(started_later):
    opened = _step(_running())
    opened = opened.model_copy(
        update={
            "record": opened.record.model_copy(
                update={"opened_message_id": MessageId("authorization-context-opened")}
            )
        }
    )
    waiting = _authorization_operation()
    prior = _recover(
        opened.model_copy(
            update={"operations": NativeOperationState(operations=(waiting,))}
        )
    )
    later_id = StepId("later-empty-step")
    later = _apply(
        prior,
        "run.start_step",
        StartStep(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=later_id,
            seq=StepSeq(1),
            attempt=1,
            inbox_message_ids=(),
            mode=StepMode.NORMAL,
            message_id=MessageId("later-step-started"),
            occurred_at=OccurredAt(4),
            source=SOURCE,
        ),
    )
    unknown = ()
    if started_later:
        effect = _authorization_operation(phase=OperationPhase.EXECUTING).model_copy(
            update={
                "operation_id": OperationId("later-started-effect"),
                "origin": StepOperationOrigin(step_id=later_id),
                "authorization": None,
                "request_message_id": MessageId("later-effect-requested"),
            }
        )
        later = later.model_copy(
            update={"operations": NativeOperationState(operations=(waiting, effect))}
        )
        unknown = (effect.operation_id,)
    recovered = _recover(
        later, step_id=later_id, code_began=started_later, unknown=unknown
    )
    assert recovered.run(RunId("first")).phase is (
        RunPhase.FAILED if started_later else RunPhase.RUNNING
    )
    assert len(recovered.runs) == 1
    assert recovered.operations.require(waiting.operation_id) == waiting


def test_an_interrupted_started_effect_still_fails_its_run() -> None:
    opened = _step(_running())
    started = _authorization_operation(phase=OperationPhase.EXECUTING)
    recovered = _recover(
        opened.model_copy(
            update={"operations": NativeOperationState(operations=(started,))}
        ),
        unknown=(OperationId("authorization-wait"),),
    )

    assert recovered.run(RunId("first")).phase is RunPhase.FAILED


def test_recorded_failure_without_an_origin_does_not_invent_one() -> None:
    failed = _apply(_running(), "run.fail", _system_failure()).run(RunId("first"))
    historical = failed.model_dump(mode="json")
    historical.pop("failure_claim_origin")
    decoded = RunRecord.model_validate(historical)
    fact = RunChanged.model_validate({"run": historical})
    assert decoded.phase is RunPhase.FAILED
    assert decoded.error == failed.error
    assert decoded.failure_claim_origin is None
    assert fact.run.failure_claim_origin is None


@pytest.mark.parametrize(
    "error,origin",
    [
        (
            SandboxComputeCeilingExceeded("compute ceiling reached", returncode=-24),
            RunFailureClaimOrigin.SYSTEM_LIMIT,
        ),
        (
            SandboxCrashError("sandbox exited", returncode=-9),
            RunFailureClaimOrigin.SYSTEM_TERMINAL,
        ),
        (
            SandboxExecDeadlineExceeded("deadline expired"),
            RunFailureClaimOrigin.SYSTEM_LIMIT,
        ),
        (
            TaskEnvironmentUnavailable("environment build failed"),
            RunFailureClaimOrigin.SYSTEM_TERMINAL,
        ),
        (RuntimeError("an internal exception"), RunFailureClaimOrigin.SYSTEM_TERMINAL),
    ],
)
def test_runtime_failure_origin_uses_declared_bounds_not_exception_wording(
    error: BaseException, origin: RunFailureClaimOrigin
) -> None:
    assert runtime_failure_origin(error) is origin


@pytest.mark.parametrize("cancelling", [False, True])
def test_errored_step_terminalizes_its_run_in_the_same_command_batch(
    cancelling: bool,
) -> None:
    opened = _step(_running())
    if cancelling:
        opened = _apply(
            opened, "run.cancel", _cancel_command(CancellationMode.GRACEFUL)
        )
    error = StepError(
        category=ErrorCategory.SANDBOX_FAILED,
        developer=DeveloperDiagnostic(summary="sandbox crashed"),
        agent_sentence="sandbox crashed",
        location="runtime",
    )
    failure = RunFailure(
        category=error.category,
        developer=DeveloperDiagnostic(summary=error.developer.summary),
        agent_sentence=error.developer.summary,
        exit_code=1,
    )
    command = _ordinary_exit(errored=True).model_copy(
        update={
            "terminal": StepTerminal(
                kind=StepTerminalKind.ERROR, output=None, error=error
            ),
            "transition": RunFail(
                error=failure, origin=RunFailureClaimOrigin.SYSTEM_TERMINAL
            ),
        }
    )
    batch = _execution_decision("run.record_step_exit", command, opened)
    exit_fact = next(fact for fact in batch if isinstance(fact.data, StepExitRecorded))
    assert exit_fact.data.step_id == StepId("step")
    assert exit_fact.data.terminal.kind is StepTerminalKind.ERROR
    assert isinstance(exit_fact.data.transition, RunFail)
    assert exit_fact.data.terminal.error == error
    if not cancelling:
        assert exit_fact.data.transition.error == failure
        assert exit_fact.data.transition.origin is RunFailureClaimOrigin.SYSTEM_TERMINAL
    settled = _apply(opened, "run.record_step_exit", command)
    assert settled.active_step(RunId("first")) is None
    assert settled.run(RunId("first")).phase is (
        RunPhase.CANCELLED if cancelling else RunPhase.FAILED
    )


def test_pre_step_system_failure_preserves_an_existing_cancellation() -> None:
    cancelling = _apply(
        _step(_running()), "run.cancel", _cancel_command(CancellationMode.GRACEFUL)
    )
    batch = _execution_decision("run.fail", _system_failure(), cancelling)
    assert isinstance(batch[0].data, StepExitRecorded)
    assert batch[0].data.terminal.kind is StepTerminalKind.CANCELLED
    settled = _apply(cancelling, "run.fail", _system_failure())
    assert settled.active_step(RunId("first")) is None
    run = settled.run(RunId("first"))
    assert run.phase is RunPhase.CANCELLED
    assert run.error is None and run.failure_claim_origin is None


def test_an_agent_failure_claim_is_recorded_only_through_its_step_exit() -> None:
    opened = _step(_running())
    command = _ordinary_exit(errored=True).model_copy(
        update={
            "transition": RunFail(
                error=RunFailure(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="Agent declares failure"),
                    agent_sentence="Agent declares failure",
                    exit_code=1,
                ),
                origin=RunFailureClaimOrigin.AGENT_CLAIMED,
            )
        }
    )
    settled = _apply(opened, "run.record_step_exit", command)
    assert (
        settled.run(RunId("first")).failure_claim_origin
        is RunFailureClaimOrigin.AGENT_CLAIMED
    )


@pytest.mark.parametrize("mode", list(CancellationMode))
def test_cancellation_without_an_open_step_commits_its_requested_mode(
    mode: CancellationMode,
) -> None:
    command = _cancel_command(mode)
    (fact,) = _execution_decision("run.cancel", command, _running())
    assert isinstance(fact.data, RunChanged)
    assert fact.data.run.cancellation_mode is mode
    assert fact.data.run.cancellation_reason is CancellationReason.USER_REQUESTED
    settled = _apply(_running(), "run.cancel", command).run(RunId("first"))
    assert settled.phase is RunPhase.CANCELLED
    assert settled.cancellation_mode is mode


def test_graceful_cancellation_keeps_the_active_step_open_until_settlement() -> None:
    opened = _step(_running())
    command = _cancel_command(CancellationMode.GRACEFUL)
    (fact,) = _execution_decision("run.cancel", command, opened)
    assert isinstance(fact.data, RunChanged)
    cancelled = _apply(opened, "run.cancel", command)
    run = cancelled.run(RunId("first"))
    assert run.phase is RunPhase.CANCELLING
    assert run.settled_at is None
    assert run.cancellation_mode is CancellationMode.GRACEFUL
    assert cancelled.active_step(RunId("first")) == opened.active_step(RunId("first"))
    settled = _apply(cancelled, "run.record_step_exit", _ordinary_exit())
    assert settled.step(StepId("step")).terminal.kind is StepTerminalKind.COMPLETED
    assert settled.run(RunId("first")).phase is RunPhase.CANCELLED


def test_failed_step_preserves_execution_for_the_running_runs_correction() -> None:
    opened = _step(_running())
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=StepId("step"),
        ),
        canonical_code="created = await tool.create()\nraise RuntimeError('boom')\n",
        execution_result=None,
        text_output=StepTextOutput(
            display="created created-1\nbefore failure\n", total_characters=33
        ),
        tool_calls=(
            ToolCallRecord(
                tool_name="tool.create",
                invocation_key="step:tool-1",
                args={},
                result={"external_ref": "created-1"},
                duration_ms=1.0,
            ),
        ),
    )
    command = _ordinary_exit().model_copy(
        update={
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                failure_origin=StepFailureOrigin.LIVE,
                output=None,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="step failed"),
                    agent_sentence="step failed",
                    location="sandbox",
                ),
            ),
            "execution": execution,
        }
    )
    batch = _execution_decision("run.record_step_exit", command, opened)
    exit_fact = next(fact for fact in batch if isinstance(fact.data, StepExitRecorded))
    assert exit_fact.data.execution == execution
    assert exit_fact.data.execution.execution_result is None
    assert (
        exit_fact.data.execution.text_output.display
        == "created created-1\nbefore failure\n"
    )
    assert exit_fact.data.execution.tool_calls == execution.tool_calls
    assert sum(fact.meta.name == STEP_REPORT for fact in observations(batch)) == 1
    settled = _apply(opened, "run.record_step_exit", command)
    assert settled.step(StepId("step")).terminal.kind is StepTerminalKind.FAILED
    assert settled.run(RunId("first")).phase is RunPhase.RUNNING


def test_maintenance_request_commits_only_actual_step_evidence_without_work() -> None:
    state = _apply(_step(_running()), "run.record_step_exit", _ordinary_exit())
    command = RequestRunMaintenance(
        context_id=ContextId("research"),
        run_id=RunId("first"),
        effective_interval_steps=1,
        evidence_steps=(
            MaintenanceEvidenceStepRef(step_id=StepId("step"), step_index=StepSeq(0)),
        ),
        message_id=MessageId("maintenance-requested"),
        occurred_at=OccurredAt(5),
        source=SOURCE,
    )
    (fact,) = _execution_decision("run.request_maintenance", command, state)
    assert fact.meta.name == RUN_MAINTENANCE_REQUESTED
    assert fact.data.effective_interval_steps == 1
    assert fact.data.evidence_steps == command.evidence_steps
    reduced = _apply(state, "run.request_maintenance", command)
    assert reduced.work == state.work
    assert reduced.work.items == ()


def test_hard_cancel_records_unsettled_operation_evidence_before_the_run_terminal() -> (
    None
):
    opened = _step(_running())
    operation_id = OperationId("im-send")
    requested = _apply(
        opened,
        "syscall.record_request",
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=operation_id,
            context_id=ContextId("research"),
            run_id=RunId("first"),
            origin=StepOperationOrigin(step_id=StepId("step")),
            request=SyscallRequest(
                name=SyscallName("im.send"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            message_id=MessageId("im-requested"),
            occurred_at=OccurredAt(2),
            deadline_at=OccurredAt(30),
        ),
    )
    executing = _apply(
        requested,
        "syscall.record_execution_started",
        RecordSyscallExecutionStarted(
            operation_id=operation_id,
            message_id=MessageId("im-started"),
            occurred_at=OccurredAt(2.5),
        ),
    )
    command = _cancel_command(CancellationMode.HARD)
    batch = _execution_decision("run.cancel", command, executing)
    assert isinstance(batch[0].data, StepExitRecorded)
    assert isinstance(batch[-1].data, RunChanged)
    terminal = batch[0].data.terminal
    assert terminal.execution is not None and terminal.execution.code_began
    assert terminal.execution.outcome_unknown_operation_ids == (operation_id,)
    assert terminal.cancellation_mode_origin is CancellationModeOrigin.REQUESTED
    settled = _apply(executing, "run.cancel", command)
    assert settled.step(StepId("step")).terminal == terminal
    assert settled.run(RunId("first")).phase is RunPhase.CANCELLED


def test_a_late_weaker_cancellation_cannot_downgrade_hard_settlement() -> None:
    opened = _step(_running())
    graceful = _apply(opened, "run.cancel", _cancel_command(CancellationMode.GRACEFUL))
    hard = _apply(graceful, "run.cancel", _cancel_command(CancellationMode.HARD))
    for mode in CancellationMode:
        with pytest.raises(ValueError, match="already settled"):
            _execution_decision("run.cancel", _cancel_command(mode), hard)
    assert hard.run(RunId("first")).cancellation_mode is CancellationMode.HARD


def _recovery_run(
    phase: RunPhase, category: ErrorCategory, attempt: int | None, restarts: int
) -> RunRecord:
    return RunRecord.model_validate(
        {
            **_state().run(RunId("first")).model_dump(mode="python"),
            "phase": phase,
            "error": (
                None
                if phase in {RunPhase.PAUSING, RunPhase.PAUSED}
                else RunFailure(
                    category=category,
                    developer=DeveloperDiagnostic(summary="Recorded failure"),
                    agent_sentence="Recorded failure",
                    exit_code=1,
                )
            ),
            "attempt": attempt,
            "system_recovery_restarts": restarts,
            "pause_requested": phase is RunPhase.PAUSING,
        }
    )


@given(
    category=st.sampled_from(ErrorCategory),
    attempt=st.sampled_from((None, 1)),
    restarts=st.integers(0, 6),
    ceiling=st.integers(0, 6),
)
def test_only_a_sandbox_failure_is_owed_an_automatic_replacement(
    category: ErrorCategory, attempt: int | None, restarts: int, ceiling: int
) -> None:
    owed = awaits_system_recovery(
        _recovery_run(RunPhase.FAILED, category, attempt, restarts).model_copy(
            update={"system_recovery_ceiling": ceiling}
        )
    )
    if owed:
        assert category is ErrorCategory.SANDBOX_FAILED
        assert attempt is not None
        assert restarts < ceiling


@given(restarts=st.integers(0, 6), ceiling=st.integers(0, 6))
def test_a_failed_sandbox_with_an_attempt_is_owed_recovery_until_the_ceiling(
    restarts: int, ceiling: int
) -> None:
    run = _recovery_run(RunPhase.FAILED, ErrorCategory.SANDBOX_FAILED, 1, restarts)
    assert awaits_system_recovery(
        run.model_copy(update={"system_recovery_ceiling": ceiling})
    ) is (restarts < ceiling)


@given(
    phase=st.sampled_from(
        tuple(phase for phase in RunPhase if phase is not RunPhase.FAILED)
    )
)
def test_a_run_that_did_not_fail_is_owed_no_automatic_replacement(
    phase: RunPhase,
) -> None:
    run = _recovery_run(phase, ErrorCategory.SANDBOX_FAILED, 1, 0)
    assert not awaits_system_recovery(run)


@pytest.mark.parametrize("mode", [StepMode.MAINTENANCE, StepMode.COMPRESSION])
@pytest.mark.parametrize(
    "origin",
    [RunFailureClaimOrigin.SYSTEM_TERMINAL, RunFailureClaimOrigin.SYSTEM_LIMIT],
)
@pytest.mark.parametrize(
    "terminal_kind", [StepTerminalKind.ERROR, StepTerminalKind.FAILED]
)
def test_special_step_preserves_a_system_failure_instead_of_hiding_it(
    mode: StepMode, origin: RunFailureClaimOrigin, terminal_kind: StepTerminalKind
) -> None:
    opened = _step(_running(), mode)
    failure = RunFailure(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="System execution failed"),
        agent_sentence="System execution failed",
        exit_code=1,
    )
    command = _ordinary_exit(errored=True).model_copy(
        update={
            "terminal": StepTerminal(
                kind=terminal_kind,
                output=None,
                error=StepError(
                    category=failure.category,
                    developer=DeveloperDiagnostic(summary=failure.developer.summary),
                    agent_sentence=failure.developer.summary,
                    location="runtime",
                ),
                failure_origin=StepFailureOrigin.LIVE
                if terminal_kind is StepTerminalKind.FAILED
                else None,
            ),
            "transition": RunFail(error=failure, origin=origin),
        }
    )
    settled = _apply(opened, "run.record_step_exit", command)
    terminal = settled.step(StepId("step")).terminal
    assert terminal is not None and terminal.kind is terminal_kind
    run = settled.run(RunId("first"))
    assert run.phase is RunPhase.FAILED
    assert run.error == failure
    assert run.failure_claim_origin is origin


@pytest.mark.parametrize("mode", [StepMode.MAINTENANCE, StepMode.COMPRESSION])
@pytest.mark.parametrize("agent_claim", [False, True])
def test_special_return_or_agent_claim_continues_with_its_namespace_generation(
    mode: StepMode, agent_claim: bool
) -> None:
    if mode is StepMode.MAINTENANCE:
        opened = _step(_running(), mode)
    else:
        prior_code = "values = " + repr(tuple(range(100)))
        prior = _ordinary_exit().model_copy(
            update={
                "execution": StepExecutionRecord(
                    execution_ms=0.0,
                    canonical_code=prior_code,
                    runtime_context=runtime_context(
                        context_id=ContextId("research"),
                        run_id=RunId("first"),
                        step_id=StepId("step"),
                    ),
                    execution_result=StepOutput(value=None),
                    text_output=StepTextOutput(),
                )
            }
        )
        previous = _apply(_step(_running()), "run.record_step_exit", prior)
        opened = _apply(
            previous,
            "run.start_step",
            StartStep(
                context_id=ContextId("research"),
                run_id=RunId("first"),
                step_id=StepId("compression-step"),
                seq=StepSeq(1),
                attempt=1,
                inbox_message_ids=(),
                mode=mode,
                code_history_compaction=CodeHistoryCompactionPlan(
                    source_step_range=CodeHistorySourceRange(
                        start_step_index=StepSeq(0), end_step_index=StepSeq(0)
                    ),
                    keep_steps=0,
                    mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
                    source_characters=len(prior_code),
                ),
                message_id=MessageId("compression-started"),
                occurred_at=OccurredAt(5),
                source=SOURCE,
            ),
        )
    active = opened.active_step(RunId("first"))
    assert active is not None
    result = python_value_ref("special-return")
    output = StepOutput(value=result)
    generation = NamespaceManifestChecksum(
        sha256(b"special-step-namespace").hexdigest()
    )
    terminal = StepTerminal(
        kind=StepTerminalKind.ERROR if agent_claim else StepTerminalKind.COMPLETED,
        output=None if agent_claim else output,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary="Agent claim"),
            agent_sentence="Agent claim",
            location="sandbox",
        )
        if agent_claim
        else None,
        namespace_manifest_sha256=generation,
    )
    execution = StepExecutionRecord(
        execution_ms=0.0,
        canonical_code="del old_name",
        runtime_context=runtime_context(
            context_id=ContextId("research"),
            run_id=RunId("first"),
            step_id=active.step_id,
            step_index=int(active.seq),
        ),
        execution_result=None if agent_claim else output,
        code_history_compaction_result="Step 0: prepared values."
        if mode is StepMode.COMPRESSION
        else None,
        text_output=StepTextOutput(),
    )
    transition = (
        RunFail(
            error=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Agent claim"),
                agent_sentence="Agent claim",
                exit_code=1,
            ),
            origin=RunFailureClaimOrigin.AGENT_CLAIMED,
        )
        if agent_claim
        else RunReturn(value=result)
    )
    command = _ordinary_exit().model_copy(
        update={
            "step_id": active.step_id,
            "message_id": MessageId("special-step-ended"),
            "occurred_at": OccurredAt(6),
            "terminal": terminal,
            "execution": execution,
            "transition": transition,
        }
    )
    batch = _execution_decision("run.record_step_exit", command, opened)
    exited = next(fact for fact in batch if isinstance(fact.data, StepExitRecorded))
    assert isinstance(exited.data.transition, RunContinue)
    assert exited.data.terminal.kind is StepTerminalKind.COMPLETED
    assert exited.data.terminal.namespace_manifest_sha256 == generation
    settled = _apply(opened, "run.record_step_exit", command)
    run = settled.run(RunId("first"))
    assert run.phase is RunPhase.RUNNING
    assert settled.record.goal_outcome is None and run.error is None
    head = settled.namespace_head
    assert head is not None
    assert (head.run_id, head.step_id) == (RunId("first"), active.step_id)
    assert head.generation.manifest_sha256 == generation
    assert head.generation.step_terminal_message_id == command.message_id
    recorded = settled.step(active.step_id).execution
    assert recorded is not None
    assert recorded.execution_result == (
        StepOutput(value=None) if agent_claim else output
    )
