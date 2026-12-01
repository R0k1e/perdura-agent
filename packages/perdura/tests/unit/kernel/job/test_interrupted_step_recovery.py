from __future__ import annotations

import pytest
from helpers.conversation_state import conversation_of
from helpers.step_prompts import step_prompt_state
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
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
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.ablation_surfaces import (
    projects_recorded_effect_uncertainty,
    resolved_interrupted_operation_recovery,
)
from perdura.kernel.ablation import AblationPolicy, ResearchSubAblation
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
)
from perdura.kernel.communication.reducer import CommunicationState, EndpointProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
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
from perdura.kernel.execution.models import AttemptOrdinal, ErrorCategory
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_interruption import (
    EFFECT_UNCERTAINTY_CLAUSE,
    InterruptedInboxDisposition,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.authorization import authorization_wait_resumable
from perdura.kernel.run.commands import RecoverInterruptedStep
from perdura.kernel.run.interrupted_step_recovery import (
    RUNTIME_INTERRUPTED_BEFORE_EXECUTION,
    RUNTIME_INTERRUPTED_DURING_EXECUTION,
    plan_interrupted_step_recovery,
    settle_interrupted_operation,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.commands import (
    RecordSyscallCancelled,
    RecordSyscallOutcomeUnknown,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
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

_CONTEXT_ID = ContextId("context-1")


def _context_record() -> ContextRecord:
    return ContextRecord(
        context_id=_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Recovery",
        goal="Resume interrupted Steps",
        responsible_endpoint_id=context_endpoint_id(_CONTEXT_ID),
        opened_message_id=MessageId("context-opened"),
    )


def _run(run_id: RunId, step_ids: tuple[StepId, ...]) -> RunRecord:
    record = _context_record()
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=_CONTEXT_ID,
            run_id=run_id,
            operation_id=OperationId(f"admit-{run_id}"),
        ),
        responsible_endpoint_id=record.responsible_endpoint_id,
        driver=LlmDriverSpec(description="Interrupted-Step recovery fixture"),
        configuration=resolve_context(ContextLineage(nodes=(record,))),
        step_ids=step_ids,
        attempt=AttemptOrdinal(1),
        phase=RunPhase.RUNNING,
        system_recovery_ceiling=3,
    )


def _step(step_id: str = "step-1", *, run_id: str = "run-1") -> StepProjection:
    return StepProjection(
        context_id=_CONTEXT_ID,
        run_id=RunId(run_id),
        step_id=StepId(step_id),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"{step_id}-started"),
        started_at=OccurredAt(3.0),
        inbox_message_ids=(MessageId(f"{step_id}-inbox-1"),),
    )


def _operation(
    operation_id: OperationId,
    phase: OperationPhase,
    *,
    request: SyscallRequest | None = None,
    step_id: str = "step-1",
    run_id: str = "run-1",
) -> OperationRecord:
    record = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=operation_id,
        context_id=_CONTEXT_ID,
        run_id=RunId(run_id),
        origin=StepOperationOrigin(step_id=StepId(step_id)),
        request=request
        or SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId(f"{operation_id}-requested"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(4.0),
        phase=(OperationPhase.EXECUTING if phase is OperationPhase.SETTLED else phase),
    )
    if phase is not OperationPhase.SETTLED:
        return record
    return record.model_copy(
        update={
            "outcome": OperationOutcome.SUCCEEDED,
            "phase": OperationPhase.SETTLED,
            "terminal_message_id": MessageId(f"{operation_id}-settled"),
            "terminal_at": OccurredAt(5.0),
            "result": SyscallResult(value={"ok": True}),
        }
    )


_RECORDED_PROMPTS: dict[StepId, AgentPromptSnapshot] = {}


def _state(
    *operations: OperationRecord,
    steps: tuple[StepProjection, ...] = (_step(),),
) -> ContextState:
    run_steps: dict[RunId, list[StepId]] = {}
    for step in steps:
        run_steps.setdefault(step.run_id, []).append(step.step_id)
    runs = tuple(
        _run(run_id, tuple(step_ids)) for run_id, step_ids in run_steps.items()
    )
    return ContextState(
        record=_context_record(),
        runs=runs,
        steps=steps,
        conversation=conversation_of(steps),
        operations=OperationState(operations=operations),
        communication=CommunicationState(
            endpoints=(
                EndpointProjection(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=context_endpoint_id(_CONTEXT_ID),
                        descriptor=ContextEndpointDescriptor(
                            kind=EndpointKind.CONTEXT,
                            context_id=_CONTEXT_ID,
                            display_name="Recovery",
                            role="Interrupted-Step recovery owner",
                            driver=LlmDriverSpec(description="Recovery fixture"),
                        ),
                    ),
                    registered_at=OccurredAt(0.0),
                ),
            )
        ),
        step_prompts=step_prompt_state(
            *(
                (step.step_id, _RECORDED_PROMPTS[step.step_id])
                for step in steps
                if step.step_id in _RECORDED_PROMPTS
            )
        ),
    )


def _decision_id_for(step_id: str) -> OperationId:
    return OperationId(
        derive_operation_id(
            step_id=step_id,
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )


_DECISION_ID = _decision_id_for("step-1")


def _decision_operation(
    phase: OperationPhase,
    *,
    snapshot: AgentPromptSnapshot | None,
    step_id: str = "step-1",
    run_id: str = "run-1",
) -> OperationRecord:
    # One commit writes the compact operation and the Step's own prompt
    # record together, so a fixture that records a decision records both.
    if snapshot is None:
        _RECORDED_PROMPTS.pop(StepId(step_id), None)
    else:
        _RECORDED_PROMPTS[StepId(step_id)] = snapshot
    request = SyscallRequest(
        name=MODEL_INFER_SYSCALL,
        result_authority=MessageAuthority.RUNTIME,
        arguments={},
    )
    return _operation(
        _decision_id_for(step_id),
        phase,
        request=request,
        step_id=step_id,
        run_id=run_id,
    )


def _matching_snapshot(step_id: str = "step-1") -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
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
        static_prompt_content="system",
        context_prefix=ContextPrefix(sections=()),
        retained_turns=(),
        current_mailbox_content="mailbox",
        current_inbox_message_ids=(MessageId(f"{step_id}-inbox-1"),),
        timezone_policy=TimezonePolicy(),
    )


def _authorization() -> OperationAuthorization:
    return OperationAuthorization(
        state=OperationAuthorizationState.AWAITING,
        request_message_ids=(MessageId("approval-1"),),
        goal_epoch=0,
    )


def test_a_pre_effect_authorization_wait_is_not_settled_as_never_started() -> None:
    """Restart leaves the original call waiting and does not repeat a started effect."""

    waiting = _operation(
        OperationId("operation-waiting"),
        OperationPhase.REQUEST_COMMITTED,
    ).model_copy(update={"authorization": _authorization()})
    started = _operation(
        OperationId("operation-started"),
        OperationPhase.EXECUTING,
    ).model_copy(update={"authorization": _authorization()})

    waiting_decision = settle_interrupted_operation(
        waiting, occurred_at=OccurredAt(10.0)
    )
    started_decision = settle_interrupted_operation(
        started, occurred_at=OccurredAt(10.0)
    )

    assert waiting_decision.command is None
    assert waiting_decision.outcome_is_unknown is False
    assert started_decision.outcome_is_unknown is True
    unknown = RecordSyscallOutcomeUnknown.model_validate(started_decision.command.data)
    assert unknown.operation_id == OperationId("operation-started")
    assert unknown.error.code == RUNTIME_INTERRUPTED_DURING_EXECUTION


def test_restart_planning_keeps_a_pre_effect_wait_and_names_a_started_effect() -> None:
    decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot(),
    )
    waiting = _operation(
        OperationId("operation-waiting"),
        OperationPhase.REQUEST_COMMITTED,
    ).model_copy(update={"authorization": _authorization()})
    started = _operation(
        OperationId("operation-started"),
        OperationPhase.EXECUTING,
    ).model_copy(update={"authorization": _authorization()})

    commands = plan_interrupted_step_recovery(
        _state(decision, waiting, started),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )

    cancelled_ids = tuple(
        RecordSyscallCancelled.model_validate(command.data).operation_id
        for command in commands
        if isinstance(command.data, RecordSyscallCancelled)
    )
    unknown_ids = tuple(
        RecordSyscallOutcomeUnknown.model_validate(command.data).operation_id
        for command in commands
        if isinstance(command.data, RecordSyscallOutcomeUnknown)
    )
    assert cancelled_ids == ()
    assert unknown_ids == (OperationId("operation-started"),)
    assert authorization_wait_resumable(_state(decision, waiting), waiting) is True


def test_two_matching_pre_effect_waits_are_not_replacements() -> None:
    decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot(),
    )
    first = _operation(
        OperationId("operation-one"),
        OperationPhase.REQUEST_COMMITTED,
    ).model_copy(update={"authorization": _authorization()})
    second = _operation(
        OperationId("operation-two"),
        OperationPhase.REQUEST_COMMITTED,
    ).model_copy(update={"authorization": _authorization()})

    commands = plan_interrupted_step_recovery(
        _state(decision, first, second),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )

    assert not any(
        isinstance(command.data, (RecordSyscallCancelled, RecordSyscallOutcomeUnknown))
        for command in commands
    )
    retained = _state(decision, first, second)
    assert authorization_wait_resumable(retained, first) is True
    assert authorization_wait_resumable(retained, second) is True


def test_interrupted_step_recovery_settles_only_untrusted_operations() -> None:
    """A Step whose code began keeps its per-operation recovery Commands.

    Its three operations sit at ordinals beyond the decision -- exactly the
    fact that marks its code as having begun -- so this also exercises the
    retained-in-prior-turn branch alongside a matching decision.
    """

    decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot(),
    )
    requested = _operation(
        OperationId("operation-requested"),
        OperationPhase.REQUEST_COMMITTED,
    )
    executing = _operation(
        OperationId("operation-executing"),
        OperationPhase.EXECUTING,
    )
    succeeded = _operation(
        OperationId("operation-succeeded"),
        OperationPhase.SETTLED,
    )

    commands = plan_interrupted_step_recovery(
        _state(decision, requested, executing, succeeded),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )

    assert len(commands) == 3
    cancelled = next(
        RecordSyscallCancelled.model_validate(command.data)
        for command in commands
        if isinstance(command.data, RecordSyscallCancelled)
    )
    unknown = next(
        RecordSyscallOutcomeUnknown.model_validate(command.data)
        for command in commands
        if isinstance(command.data, RecordSyscallOutcomeUnknown)
    )
    recovery = RecoverInterruptedStep.model_validate(commands[-1].data)
    assert (recovery.context_id, recovery.run_id) == (_CONTEXT_ID, RunId("run-1"))
    assert cancelled.error.code == RUNTIME_INTERRUPTED_BEFORE_EXECUTION
    assert unknown.error.code == RUNTIME_INTERRUPTED_DURING_EXECUTION
    assert recovery.error.location == "run.interrupted_step_recovery"
    assert recovery.error.category is ErrorCategory.EXECUTION_FAILED
    assert recovery.interruption.execution.code_began is True
    assert recovery.interruption.execution.outcome_unknown_operation_ids == (
        OperationId("operation-executing"),
    )
    assert (
        recovery.interruption.inbox_disposition
        is InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
    )


def test_a_step_with_no_recorded_decision_is_requeued() -> None:
    """No decision operation at all: code cannot have begun. Retried."""

    commands = plan_interrupted_step_recovery(
        _state(),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )

    recovery = RecoverInterruptedStep.model_validate(commands[-1].data)
    assert (
        recovery.interruption.inbox_disposition is InterruptedInboxDisposition.REQUEUED
    )


def test_a_completed_but_unacted_on_decision_is_still_requeued() -> None:
    """A Step that ran no code did not happen.

    A decision operation that reached a committed prompt snapshot -- whether
    still in flight or fully succeeded -- is not by itself evidence that the
    Step's code ran. With no operation recorded beyond it, the Step is
    requeued exactly like one with no decision at all: a completed inference
    is not a reason to keep the Step.
    """

    decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot(),
    )

    commands = plan_interrupted_step_recovery(
        _state(decision),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )

    recovery = RecoverInterruptedStep.model_validate(commands[-1].data)
    assert (
        recovery.interruption.inbox_disposition is InterruptedInboxDisposition.REQUEUED
    )


def test_code_operation_after_the_decision_keeps_the_step_in_prior_turn() -> None:
    """A durable operation beyond the decision is proof the Step's code ran."""

    decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot(),
    )
    code_operation = _operation(
        OperationId("code-operation"),
        OperationPhase.SETTLED,
    )

    commands = plan_interrupted_step_recovery(
        _state(decision, code_operation),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )

    recovery = RecoverInterruptedStep.model_validate(commands[-1].data)
    assert (
        recovery.interruption.inbox_disposition
        is InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
    )


def test_recovery_retains_when_prompt_mailbox_differs_from_step_inbox() -> None:
    """A continuation Step reserves a prior step.report; the prompt mailbox is empty."""

    snapshot = _matching_snapshot().model_copy(update={"current_inbox_message_ids": ()})
    decision = _decision_operation(OperationPhase.SETTLED, snapshot=snapshot)
    code_operation = _operation(
        OperationId("code-operation-report-inbox"),
        OperationPhase.SETTLED,
    )
    step = _step().model_copy(
        update={"inbox_message_ids": (MessageId("run-step-exit:step-report:prior"),)}
    )

    commands = plan_interrupted_step_recovery(
        _state(decision, code_operation, steps=(step,)),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )

    recovery = RecoverInterruptedStep.model_validate(commands[-1].data)
    assert (
        recovery.interruption.inbox_disposition
        is InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
    )


def test_code_began_without_a_recorded_prompt_is_refused() -> None:
    """Code-began still requires the prompt record that commit wrote beside the decision."""

    decision = _decision_operation(OperationPhase.SETTLED, snapshot=None)
    code_operation = _operation(
        OperationId("code-operation-missing-prompt"),
        OperationPhase.SETTLED,
    )

    with pytest.raises(ValueError, match="code began with no recorded prompt"):
        plan_interrupted_step_recovery(
            _state(decision, code_operation),
            recovered_by=RuntimeComponentId("test:context-run-recovery"),
            occurred_at=OccurredAt(10.0),
        )


def test_every_interrupted_step_gets_one_recovery_command_under_both_branches() -> None:
    """One recovery command per interrupted Step holds across both branches.

    Exercise the two recovery branches as separate Context snapshots because
    a Context admits at most one mutating Run. Each interrupted Step must get
    exactly one command -- history is append-only and the branch changes only
    what a settlement means, never whether one is written.
    """

    never_began_decision = _decision_operation(
        OperationPhase.REQUEST_COMMITTED,
        snapshot=_matching_snapshot("step-never-began"),
        step_id="step-never-began",
        run_id="run-never-began",
    )
    began_decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot("step-began"),
        step_id="step-began",
        run_id="run-began",
    )
    began_code_operation = _operation(
        OperationId("code-operation-began"),
        OperationPhase.SETTLED,
        step_id="step-began",
        run_id="run-began",
    )

    commands = (
        *plan_interrupted_step_recovery(
            _state(
                never_began_decision,
                steps=(_step("step-never-began", run_id="run-never-began"),),
            ),
            recovered_by=RuntimeComponentId("test:context-run-recovery"),
            occurred_at=OccurredAt(10.0),
        ),
        *plan_interrupted_step_recovery(
            _state(
                began_decision,
                began_code_operation,
                steps=(_step("step-began", run_id="run-began"),),
            ),
            recovered_by=RuntimeComponentId("test:context-run-recovery"),
            occurred_at=OccurredAt(10.0),
        ),
    )

    recoveries = tuple(
        RecoverInterruptedStep.model_validate(command.data)
        for command in commands
        if isinstance(command.data, RecoverInterruptedStep)
    )
    assert {str(recovery.step_id) for recovery in recoveries} == {
        "step-never-began",
        "step-began",
    }
    assert len(recoveries) == 2, (
        "location=test_every_interrupted_step_gets_one_recovery_command_"
        "under_both_branches cause=an interrupted Step did not get exactly "
        f"one recovery Command context=steps={[str(r.step_id) for r in recoveries]!r}"
    )
    by_step = {str(recovery.step_id): recovery for recovery in recoveries}
    assert {(recovery.context_id, recovery.run_id) for recovery in recoveries} == {
        (_CONTEXT_ID, RunId("run-never-began")),
        (_CONTEXT_ID, RunId("run-began")),
    }
    never_began = by_step["step-never-began"]
    began = by_step["step-began"]
    assert (
        never_began.interruption.inbox_disposition
        is InterruptedInboxDisposition.REQUEUED
    )
    assert (
        began.interruption.inbox_disposition
        is InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
    )


def test_a_withdrawn_settlement_records_an_executing_operation_as_outcome_unknown() -> (
    None
):
    """The off switch keeps the truthful unknown command and drops only the
    Agent sentence's uncertainty clause.
    """

    decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot(),
    )
    executing = _operation(
        OperationId("operation-executing"),
        OperationPhase.EXECUTING,
    )
    policy = AblationPolicy(
        research=ResearchSubAblation(
            effect_settlement=False,
            reason="measure the Agent-visible uncertainty projection",
        )
    )
    state = _state(decision, executing)

    commands = plan_interrupted_step_recovery(
        state,
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
        operation_recovery=resolved_interrupted_operation_recovery(policy),
        project_effect_uncertainty=projects_recorded_effect_uncertainty(policy),
    )
    held = plan_interrupted_step_recovery(
        state,
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
        operation_recovery=resolved_interrupted_operation_recovery(AblationPolicy()),
        project_effect_uncertainty=projects_recorded_effect_uncertainty(
            AblationPolicy()
        ),
    )

    def settlements(planned: tuple) -> tuple:
        return tuple(
            command.data
            for command in planned
            if isinstance(
                command.data, RecordSyscallCancelled | RecordSyscallOutcomeUnknown
            )
        )

    withdrawn_settlements = settlements(commands)
    held_settlements = settlements(held)
    assert [type(item) for item in withdrawn_settlements] == [
        RecordSyscallOutcomeUnknown
    ]
    assert [type(item) for item in held_settlements] == [RecordSyscallOutcomeUnknown]
    unknown = withdrawn_settlements[0]
    assert isinstance(unknown, RecordSyscallOutcomeUnknown)
    assert unknown.operation_id == OperationId("operation-executing")
    assert unknown.error.code == RUNTIME_INTERRUPTED_DURING_EXECUTION
    recovery = RecoverInterruptedStep.model_validate(commands[-1].data)
    held_recovery = RecoverInterruptedStep.model_validate(held[-1].data)
    assert recovery.interruption.execution.outcome_unknown_operation_ids == (
        OperationId("operation-executing"),
    )
    assert (
        held_recovery.interruption.execution.outcome_unknown_operation_ids
        == recovery.interruption.execution.outcome_unknown_operation_ids
    )
    assert EFFECT_UNCERTAINTY_CLAUSE in recovery.error.developer.summary
    assert EFFECT_UNCERTAINTY_CLAUSE in held_recovery.error.agent_sentence
    assert EFFECT_UNCERTAINTY_CLAUSE not in recovery.error.agent_sentence
    assert held_recovery.error.agent_sentence == (
        f"{recovery.error.agent_sentence}; {EFFECT_UNCERTAINTY_CLAUSE}"
    )


def test_the_default_recovery_decision_is_the_complete_runtime_one() -> None:
    """The default is byte-identical to the settling decision named explicitly."""

    decision = _decision_operation(
        OperationPhase.SETTLED,
        snapshot=_matching_snapshot(),
    )
    executing = _operation(
        OperationId("operation-executing"),
        OperationPhase.EXECUTING,
    )

    defaulted = plan_interrupted_step_recovery(
        _state(decision, executing),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
    )
    named = plan_interrupted_step_recovery(
        _state(decision, executing),
        recovered_by=RuntimeComponentId("test:context-run-recovery"),
        occurred_at=OccurredAt(10.0),
        operation_recovery=settle_interrupted_operation,
    )

    assert defaulted == named


def test_a_withdrawn_settlement_leaves_an_already_settled_operation_alone() -> None:
    """A settled operation is already a durable fact. Both switch values
    leave it untouched.
    """

    succeeded = _operation(
        OperationId("operation-succeeded"),
        OperationPhase.SETTLED,
    )
    withdrawn = AblationPolicy(
        research=ResearchSubAblation(
            effect_settlement=False,
            reason="measure the Agent-visible uncertainty projection",
        )
    )
    occurred_at = OccurredAt(10.0)

    off = resolved_interrupted_operation_recovery(withdrawn)(
        succeeded, occurred_at=occurred_at
    )
    on = resolved_interrupted_operation_recovery(AblationPolicy())(
        succeeded, occurred_at=occurred_at
    )

    assert off == on
    assert off.command is None
    assert off.outcome_is_unknown is False


def test_an_interrupted_operation_names_its_call_in_both_settlements() -> None:
    request = SyscallRequest(
        name=SyscallName("tool.transfer"),
        tool_name="bank.transfer",
        result_authority=MessageAuthority.RUNTIME,
        arguments={"to": "Carol"},
    )
    unsent = _operation(
        OperationId("operation-unsent"),
        OperationPhase.REQUEST_COMMITTED,
        request=request,
    )
    started = _operation(
        OperationId("operation-started"), OperationPhase.EXECUTING, request=request
    )

    sentences = []
    for operation in (unsent, started):
        decision = settle_interrupted_operation(operation, occurred_at=OccurredAt(10.0))
        assert decision.command is not None
        sentences.append(decision.command.data.error.agent_sentence)

    assert len(set(sentences)) == 2
    for sentence in sentences:
        assert "bank.transfer" in sentence and "Carol" in sentence
