from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle_ready import HandleReady, RuntimeInstallIdentity
from perdura.app.ablation_surfaces import resolved_lost_outcome_settlement
from perdura.app.syscall_reconciliation import (
    SyscallReconciliationEvidence,
    SyscallReconciliationEvidenceKind,
    SyscallReconciliationUseCases,
    settle_lost_outcome_as_unknown,
)
from perdura.kernel.ablation import AblationPolicy, ResearchSubAblation
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_downstream_command_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.lifecycle import transition_operation
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_SUCCESS,
    RECORD_SYSCALL_TIMED_OUT,
    RecordSyscallCancelled,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallSuccess,
    RecordSyscallTimedOut,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import ValidationError


def _requested_state() -> ContextState:
    operation = OperationRecord(
        operation_id=OperationId("operation-1"),
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        origin=StepOperationOrigin(step_id=STEP_ID),
        request=SyscallRequest(
            name=SyscallName("external.effect"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"value": 1},
        ),
        request_message_id=MessageId("request-message-1"),
        requested_at=OccurredAt(1.0),
        deadline_at=OccurredAt(30.0),
        phase=OperationPhase.REQUEST_COMMITTED,
    )
    return state_with_active_step().model_copy(
        update={"operations": OperationState(operations=(operation,))}
    )


@dataclass
class _Runtime:
    state: ContextState = field(default_factory=_requested_state)
    commands: list[Command] = field(default_factory=list)
    now: OccurredAt = field(default_factory=lambda: OccurredAt(2.0))

    def command_time(self) -> OccurredAt:
        return self.now

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == CONTEXT_ID
        return self.state

    def new_deadline(self) -> LocalDeadline:
        return LocalDeadline(30.0)

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        del deadline
        assert context_id == CONTEXT_ID
        self.commands.append(command)
        if command.name == RECORD_SYSCALL_EXECUTION_STARTED:
            terminal = RecordSyscallExecutionStarted.model_validate(command.data)
        elif command.name == RECORD_SYSCALL_SUCCESS:
            terminal = RecordSyscallSuccess.model_validate(command.data)
        elif command.name == RECORD_SYSCALL_FAILURE:
            terminal = RecordSyscallFailure.model_validate(command.data)
        elif command.name == RECORD_SYSCALL_TIMED_OUT:
            terminal = RecordSyscallTimedOut.model_validate(command.data)
        elif command.name == RECORD_SYSCALL_CANCELLED:
            terminal = RecordSyscallCancelled.model_validate(command.data)
        else:
            terminal = RecordSyscallOutcomeUnknown.model_validate(command.data)
        return AppendReceipt(
            first_position=LogPosition(2),
            last_position=LogPosition(2),
            message_ids=(terminal.message_id,),
        )


def _authorization(*, goal_epoch: int = 0) -> OperationAuthorization:
    return OperationAuthorization(
        state=OperationAuthorizationState.AWAITING,
        request_message_ids=(MessageId("approval-1"),),
        goal_epoch=goal_epoch,
    )


def _authorized_state(
    *,
    goal_epoch: int = 0,
    lifecycle: ContextLifecycle = ContextLifecycle.OPEN,
    run_phase: RunPhase | None = None,
) -> ContextState:
    requested = _requested_state()
    operation = requested.operations.require(OperationId("operation-1")).model_copy(
        update={"authorization": _authorization(goal_epoch=goal_epoch)}
    )
    record = requested.record.model_copy(
        update={
            "opened_message_id": MessageId("context-opened"),
            "lifecycle": lifecycle,
        }
    )
    runs = requested.runs
    if run_phase is not None:
        runs = (runs[0].model_copy(update={"phase": run_phase}),)
    return requested.model_copy(
        update={
            "record": record,
            "runs": runs,
            "operations": OperationState(operations=(operation,)),
        }
    )


def _result() -> SyscallResult:
    return SyscallResult(value={"status": "committed"})


def _error() -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("provider_rejected"),
        developer=DeveloperDiagnostic(summary="Provider proved the effect failed"),
        agent_sentence="Provider proved the effect failed",
        details={"status": 409},
    )


@pytest.mark.anyio
async def test_proven_success_submits_existing_success_command() -> None:
    runtime = _Runtime()

    receipt = await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.PROVEN_SUCCESS,
            result=_result(),
        ),
    )

    assert receipt is not None
    assert len(runtime.commands) == 2
    command = runtime.commands[1]
    assert command.name == RECORD_SYSCALL_SUCCESS
    assert command.command_id == derive_downstream_command_id(
        MessageId("request-message-1"),
        RECORD_SYSCALL_SUCCESS,
    )
    terminal = RecordSyscallSuccess.model_validate(command.data)
    assert terminal == RecordSyscallSuccess(
        operation_id=OperationId("operation-1"),
        result=_result(),
        message_id=terminal.message_id,
        occurred_at=OccurredAt(2.0),
    )


@pytest.mark.anyio
async def test_proven_failure_submits_existing_failure_command() -> None:
    runtime = _Runtime()

    receipt = await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.PROVEN_FAILURE,
            error=_error(),
        ),
    )

    assert receipt is not None
    assert len(runtime.commands) == 2
    command = runtime.commands[1]
    assert command.name == RECORD_SYSCALL_FAILURE
    assert command.command_id == derive_downstream_command_id(
        MessageId("request-message-1"),
        RECORD_SYSCALL_FAILURE,
    )
    terminal = RecordSyscallFailure.model_validate(command.data)
    assert terminal == RecordSyscallFailure(
        operation_id=OperationId("operation-1"),
        error=_error(),
        message_id=terminal.message_id,
        occurred_at=OccurredAt(2.0),
    )


@pytest.mark.anyio
async def test_insufficient_evidence_submits_nothing_and_leaves_request_blocked() -> (
    None
):
    runtime = _Runtime()

    receipt = await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert receipt is None
    assert runtime.commands == []
    operation = runtime.state.operations.require(OperationId("operation-1"))
    assert operation.phase is OperationPhase.REQUEST_COMMITTED


@pytest.mark.anyio
async def test_no_deadline_request_remains_blocked_when_evidence_is_insufficient() -> (
    None
):
    requested = _requested_state()
    operation = requested.operations.require(OperationId("operation-1")).model_copy(
        update={"deadline_at": None}
    )
    runtime = _Runtime(
        state=requested.model_copy(
            update={"operations": OperationState(operations=(operation,))}
        ),
        now=OccurredAt(31.0),
    )

    receipt = await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert receipt is None
    assert runtime.commands == []


@pytest.mark.anyio
async def test_expired_request_converges_to_timed_out_without_execution() -> None:
    runtime = _Runtime(now=OccurredAt(31.0))

    await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert [command.name for command in runtime.commands] == [RECORD_SYSCALL_TIMED_OUT]


@pytest.mark.anyio
async def test_a_live_pre_effect_authorization_is_left_for_the_same_operation() -> None:
    runtime = _Runtime(state=_authorized_state(), now=OccurredAt(31.0))

    receipt = await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert receipt is None
    assert runtime.commands == []
    operation = runtime.state.operations.require(OperationId("operation-1"))
    assert operation.phase is OperationPhase.REQUEST_COMMITTED
    assert operation.authorization == _authorization()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("goal_epoch", "lifecycle", "run_phase"),
    (
        (1, ContextLifecycle.OPEN, None),
        (0, ContextLifecycle.CLOSED, None),
        (0, ContextLifecycle.OPEN, RunPhase.WAITING),
    ),
)
async def test_a_dead_authorization_source_is_cancelled_and_not_retried(
    goal_epoch: int,
    lifecycle: ContextLifecycle,
    run_phase: RunPhase | None,
) -> None:
    runtime = _Runtime(
        state=_authorized_state(
            goal_epoch=goal_epoch,
            lifecycle=lifecycle,
            run_phase=run_phase,
        ),
        now=OccurredAt(31.0),
    )

    await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert [command.name for command in runtime.commands] == [RECORD_SYSCALL_CANCELLED]
    cancelled = RecordSyscallCancelled.model_validate(runtime.commands[0].data)
    assert cancelled.operation_id == OperationId("operation-1")
    assert cancelled.error.code == SyscallErrorCode("authorization_source_not_live")


@pytest.mark.anyio
async def test_orphaned_executing_operation_converges_to_outcome_unknown() -> None:
    requested = _requested_state()
    operation = transition_operation(
        requested.operations.require(OperationId("operation-1")),
        OperationPhase.EXECUTING,
    )
    runtime = _Runtime(
        state=requested.model_copy(
            update={"operations": OperationState(operations=(operation,))}
        )
    )

    await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert [command.name for command in runtime.commands] == [
        RECORD_SYSCALL_OUTCOME_UNKNOWN
    ]


@pytest.mark.anyio
async def test_a_started_effect_stays_unknown_when_authorization_was_recorded() -> None:
    requested = _authorized_state()
    operation = transition_operation(
        requested.operations.require(OperationId("operation-1")),
        OperationPhase.EXECUTING,
    )
    runtime = _Runtime(
        state=requested.model_copy(
            update={"operations": OperationState(operations=(operation,))}
        )
    )

    await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert [command.name for command in runtime.commands] == [
        RECORD_SYSCALL_OUTCOME_UNKNOWN
    ]
    assert operation.authorization == _authorization()


@pytest.mark.anyio
async def test_an_orphaned_runtime_install_settles_unknown_and_wakes_its_owner() -> (
    None
):
    """RECOVERY-001: a call in flight at restart is settled, never re-issued.

    The operation is a `runtime.install` Handle operation, so the settlement
    carries the readiness its owner wakes on, named by the install's own
    identity. The only commands submitted are that terminal settlement: nothing
    issues the call again.
    """

    identity = RuntimeInstallIdentity(install_id="install-1", requirements=("rich",))
    operation = transition_operation(
        OperationRecord(
            operation_id=OperationId("handle:runtime-install:research:first:install-1"),
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            origin=StepOperationOrigin(step_id=STEP_ID),
            request=SyscallRequest(
                name=SyscallName("runtime.install"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"identity": identity.model_dump(mode="json")},
            ),
            request_message_id=MessageId("request-message-1"),
            requested_at=OccurredAt(1.0),
            deadline_at=OccurredAt(600.0),
            phase=OperationPhase.REQUEST_COMMITTED,
        ),
        OperationPhase.EXECUTING,
    )
    runtime = _Runtime(
        state=state_with_active_step().model_copy(
            update={"operations": OperationState(operations=(operation,))}
        )
    )

    await SyscallReconciliationUseCases().reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=operation.operation_id,
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    (command,) = runtime.commands
    assert command.name == RECORD_SYSCALL_OUTCOME_UNKNOWN
    settled = RecordSyscallOutcomeUnknown.model_validate(command.data)
    assert settled.visible_payload is not None
    ready = HandleReady.model_validate(settled.visible_payload)
    assert ready.identity == identity
    assert ready.owner_run_id == RUN_ID
    assert ready.status is OperationOutcome.OUTCOME_UNKNOWN


@pytest.mark.anyio
async def test_a_withdrawn_settlement_converges_an_orphan_to_outcome_unknown() -> None:
    """A started operation with no terminal stays outcome-unknown when the
    projection is withdrawn. Startup convergence does not record it as
    never dispatched.
    """

    requested = _requested_state()
    operation = transition_operation(
        requested.operations.require(OperationId("operation-1")),
        OperationPhase.EXECUTING,
    )
    runtime = _Runtime(
        state=requested.model_copy(
            update={"operations": OperationState(operations=(operation,))}
        )
    )
    policy = AblationPolicy(
        research=ResearchSubAblation(
            effect_settlement=False,
            reason="measure the Agent-visible uncertainty projection",
        )
    )

    await SyscallReconciliationUseCases(
        lost_outcome=resolved_lost_outcome_settlement(policy),
    ).reconcile(
        runtime,
        context_id=CONTEXT_ID,
        operation_id=OperationId("operation-1"),
        evidence=SyscallReconciliationEvidence(
            kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
        ),
    )

    assert [command.name for command in runtime.commands] == [
        RECORD_SYSCALL_OUTCOME_UNKNOWN
    ]
    unknown = RecordSyscallOutcomeUnknown.model_validate(runtime.commands[0].data)
    assert unknown.error.code == SyscallErrorCode("terminal_outcome_unavailable")
    assert unknown.error.code != SyscallErrorCode("effect_not_dispatched")


def test_the_default_lost_outcome_settlement_is_the_complete_runtime_one() -> None:
    """The default carries the effect's unresolved status, as today does."""

    assert (
        SyscallReconciliationUseCases().lost_outcome is settle_lost_outcome_as_unknown
    )


@pytest.mark.parametrize(
    "values",
    (
        {
            "kind": SyscallReconciliationEvidenceKind.PROVEN_SUCCESS,
            "error": _error(),
        },
        {
            "kind": SyscallReconciliationEvidenceKind.PROVEN_FAILURE,
            "result": _result(),
        },
        {
            "kind": SyscallReconciliationEvidenceKind.INSUFFICIENT,
            "result": _result(),
        },
    ),
)
def test_evidence_requires_exact_terminal_payload(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="evidence"):
        SyscallReconciliationEvidence.model_validate(values)
