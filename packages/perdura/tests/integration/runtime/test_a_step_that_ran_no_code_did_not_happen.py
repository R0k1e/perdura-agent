"""Interrupted native Steps recover from canonical SQLite state without execution."""

from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_active_run import native_active_run
from helpers.native_external_runs import native_external_runs
from perdura.abi.execution.syscall import (
    OperationOutcome,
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
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepFailureOrigin,
)
from perdura.kernel.execution.step_prompt_record import derive_step_prompt_record
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.interrupted_step_recovery import plan_interrupted_step_recovery
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    StepId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)


async def _settle(
    tmp_path: Path, *, code_began: bool
) -> tuple[ContextState, StepId, OperationId]:
    async with native_active_run(tmp_path) as (opened, owner, run_id, step_id):
        state = await opened.contexts.snapshot(owner)
        step = state.step(step_id)
        decision_id = OperationId(
            derive_operation_id(
                step_id=str(step_id), operation_ordinal=DECISION_OPERATION_ORDINAL
            )
        )
        code_id = OperationId(
            derive_operation_id(
                step_id=str(step_id), operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL
            )
        )
        snapshot = AgentPromptSnapshot(
            context_prefix=ContextPrefix(),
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
            static_prompt_content="Execute the admitted request.",
            retained_turns=(),
            current_mailbox_content="Admitted request",
            current_inbox_message_ids=step.inbox_message_ids,
            timezone_policy=TimezonePolicy(),
        )
        retained = snapshot.model_dump(mode="json")
        commands = [
            Command(
                command_id=CommandId("decision-request"),
                name=RECORD_STEP_DECISION_REQUEST,
                data=RecordStepDecisionRequest(
                    operation_id=decision_id,
                    context_id=owner,
                    run_id=run_id,
                    origin=StepOperationOrigin(step_id=step_id),
                    request=SyscallRequest(
                        name=MODEL_INFER_SYSCALL,
                        result_authority=MessageAuthority.RUNTIME,
                        arguments={},
                    ),
                    retained_input_sha256=digest_retained_input(retained),
                    prompt=derive_step_prompt_record(snapshot, step_id=step_id),
                    message_id=MessageId("decision-requested"),
                    occurred_at=OccurredAt(6),
                    deadline_at=OccurredAt(30),
                ),
            )
        ]
        if code_began:
            commands.extend(
                (
                    Command(
                        command_id=CommandId("decision-dispatch"),
                        name=RECORD_SYSCALL_EXECUTION_STARTED,
                        data=RecordSyscallExecutionStarted(
                            operation_id=decision_id,
                            message_id=MessageId("decision-dispatched"),
                            occurred_at=OccurredAt(6.5),
                        ),
                    ),
                    Command(
                        command_id=CommandId("decision-success"),
                        name=RECORD_SYSCALL_SUCCESS,
                        data=RecordSyscallSuccess(
                            operation_id=decision_id,
                            result=SyscallResult(value={"ok": True}),
                            message_id=MessageId("decision-succeeded"),
                            occurred_at=OccurredAt(7),
                        ),
                    ),
                    Command(
                        command_id=CommandId("code-request"),
                        name=RECORD_SYSCALL_REQUEST,
                        data=RecordSyscallRequest(
                            host_handle_source_operation_id=None,
                            operation_id=code_id,
                            context_id=owner,
                            run_id=run_id,
                            origin=StepOperationOrigin(step_id=step_id),
                            request=SyscallRequest(
                                name=SyscallName("file.write"),
                                result_authority=MessageAuthority.RUNTIME,
                                arguments={},
                            ),
                            message_id=MessageId("code-requested"),
                            occurred_at=OccurredAt(8),
                            deadline_at=OccurredAt(30),
                        ),
                    ),
                    Command(
                        command_id=CommandId("code-dispatch"),
                        name=RECORD_SYSCALL_EXECUTION_STARTED,
                        data=RecordSyscallExecutionStarted(
                            operation_id=code_id,
                            message_id=MessageId("code-dispatched"),
                            occurred_at=OccurredAt(9),
                        ),
                    ),
                )
            )
        for command in commands:
            await opened.commands.submit(owner, command, deadline=actor_test_deadline())
        before = await opened.contexts.snapshot(owner)
    async with native_external_runs(tmp_path, recover=True) as reopened:
        recovered = await reopened.contexts.snapshot(ContextId(owner))
        assert recovered == before
        recovery = plan_interrupted_step_recovery(
            recovered,
            recovered_by=RuntimeComponentId("test:restart"),
            occurred_at=OccurredAt(10),
        )
        for command in recovery:
            await reopened.commands.submit(
                owner, command, deadline=actor_test_deadline()
            )
        settled = await reopened.contexts.snapshot(owner)
        assert (
            plan_interrupted_step_recovery(
                settled,
                recovered_by=RuntimeComponentId("test:second-restart"),
                occurred_at=OccurredAt(11),
            )
            == ()
        )
    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert await reopened.contexts.snapshot(owner) == settled
    return settled, step_id, code_id


@pytest.mark.anyio
async def test_a_step_interrupted_before_its_code_began_is_retried_and_contributes_no_turn(
    tmp_path: Path,
) -> None:
    state, step_id, _ = await _settle(tmp_path, code_began=False)
    terminal = state.step(step_id).terminal
    assert terminal is not None
    assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
    assert terminal.interruption is not None
    assert (
        terminal.interruption.inbox_disposition is InterruptedInboxDisposition.REQUEUED
    )
    assert terminal.interruption.execution.code_began is False
    assert terminal.interruption.execution.outcome_unknown_operation_ids == ()


@pytest.mark.anyio
async def test_a_step_interrupted_after_its_code_began_settles_failed_with_a_known_position(
    tmp_path: Path,
) -> None:
    state, step_id, code_id = await _settle(tmp_path, code_began=True)
    terminal = state.step(step_id).terminal
    assert terminal is not None
    assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
    assert terminal.interruption is not None
    assert (
        terminal.interruption.inbox_disposition
        is InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
    )
    assert terminal.interruption.execution.code_began is True
    assert terminal.interruption.execution.outcome_unknown_operation_ids == (code_id,)
    assert state.operations.get(code_id).outcome is OperationOutcome.OUTCOME_UNKNOWN


pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]
