"""The newest terminal Step decides whether its namespace was saved.

The namespace head remains the only saved generation. A process replacement
whose head belongs to an earlier Step, or to none, did not retain that Step's
memory changes. An ordinary exception and a deadline stop that kept the
process are not replacements.
"""

from __future__ import annotations

from helpers.context_definitions import context_message_registry
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    SOURCE,
    continue_exit,
    project_context_batch,
    recorded_step_batch,
    state_with_active_step,
)
from helpers.historical_step_commands import StartStep
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceRecovery,
    AgentInterruptedCallOutcome,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt_data_plane_rendering import (
    render_namespace_recovery_section,
)
from perdura.kernel.execution.lost_process import (
    LostProcessFacts,
    LostStepOperation,
    interrupted_step_calls,
    lost_process_statement,
    unsaved_interrupted_step,
)
from perdura.kernel.execution.models import ErrorCategory, StepError
from perdura.kernel.execution.namespace_generation import NamespaceManifestChecksum
from perdura.kernel.execution.sandbox_errors import (
    EXEC_DEADLINE_STOP_STEP_ERROR_LOCATION,
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
    SANDBOX_DEATH_STEP_ERROR_SUMMARY,
    SandboxCrashError,
    sandbox_death_statement,
)
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    StepId,
)

_MANIFEST = NamespaceManifestChecksum("a" * 64)


def _apply(state: ContextState, name: str, data: object) -> ContextState:
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == name
    )
    return project_context_batch(state, definition.decision(data, state))


def _exit_active(
    state: ContextState,
    *,
    failed: bool = False,
    terminal_update: dict[str, object] | None = None,
) -> ContextState:
    active = next(step for step in state.steps if step.terminal is None)
    command = continue_exit(failed=failed).model_copy(
        update={
            "step_id": active.step_id,
            "message_id": MessageId(f"{active.step_id}-terminal"),
            "occurred_at": OccurredAt(20 + int(active.seq)),
        }
    )
    if terminal_update is not None:
        command = command.model_copy(
            update={"terminal": command.terminal.model_copy(update=terminal_update)}
        )
    return project_context_batch(state, recorded_step_batch(command, state))


def _start_next(state: ContextState) -> ContextState:
    index = len(state.steps)
    step_id = StepId(f"step-{index}")
    run = state.run(RUN_ID)
    definitions = context_message_registry()
    lane = pending_lane_from(definitions)
    return _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=step_id,
            seq=state.next_step_seq(),
            attempt=1,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, run, StepMode.NORMAL, lane
            ),
            wake_message_ids=next_step_wake_message_ids(state, run, lane, definitions),
            message_id=MessageId(f"{step_id}-started"),
            occurred_at=OccurredAt(10 + index),
            source=SOURCE,
        ),
    )


def _interruption() -> StepInterruptionEvidence:
    return StepInterruptionEvidence(
        recovered_by=RuntimeComponentId("restored-namespace"),
        execution=StepExecutionEvidence(
            code_began=True, outcome_unknown_operation_ids=()
        ),
        inbox_disposition=InterruptedInboxDisposition.REQUEUED,
    )


def _death_error(location: str) -> StepError:
    return StepError(
        category=ErrorCategory.SANDBOX_FAILED
        if location == SANDBOX_DEATH_STEP_ERROR_LOCATION
        else ErrorCategory.RESOURCE_EXHAUSTED,
        developer=DeveloperDiagnostic(summary=SANDBOX_DEATH_STEP_ERROR_SUMMARY),
        agent_sentence="The process ended.",
        location=location,
        expected=True,
    )


def interrupted_without_generation() -> ContextState:
    """A first Step replaced before it published a generation."""

    return _exit_active(
        state_with_active_step(),
        failed=True,
        terminal_update={
            "failure_origin": StepFailureOrigin.RUNTIME_INTERRUPTED,
            "interruption": _interruption(),
        },
    )


def interrupted_after_published_head() -> ContextState:
    """A later Step replaced after an earlier Step published the head."""

    published = _exit_active(
        state_with_active_step(),
        terminal_update={"namespace_manifest_sha256": _MANIFEST},
    )
    return _exit_active(
        _start_next(published),
        failed=True,
        terminal_update={
            "failure_origin": StepFailureOrigin.RUNTIME_INTERRUPTED,
            "interruption": _interruption(),
        },
    )


def test_a_fresh_step_and_an_ordinary_exception_keep_no_interruption_fact() -> None:
    fresh = state_with_active_step()
    ordinary = _exit_active(
        state_with_active_step(),
        failed=True,
        terminal_update={"namespace_manifest_sha256": _MANIFEST},
    )
    stopped = _exit_active(
        state_with_active_step(),
        failed=True,
        terminal_update={
            "error": _death_error(EXEC_DEADLINE_STOP_STEP_ERROR_LOCATION),
            "namespace_manifest_sha256": _MANIFEST,
        },
    )

    assert unsaved_interrupted_step(fresh) is False
    assert ordinary.namespace_head is not None
    assert unsaved_interrupted_step(ordinary) is False
    assert unsaved_interrupted_step(stopped) is False


def test_a_replaced_process_is_unsaved_until_its_own_generation_is_the_head() -> None:
    missing = interrupted_without_generation()
    later = interrupted_after_published_head()
    published_by_the_interrupted_step = _exit_active(
        state_with_active_step(),
        failed=True,
        terminal_update={
            "failure_origin": StepFailureOrigin.RUNTIME_INTERRUPTED,
            "interruption": _interruption(),
            "namespace_manifest_sha256": _MANIFEST,
        },
    )
    sandbox = _exit_active(
        _start_next(
            _exit_active(
                state_with_active_step(),
                terminal_update={"namespace_manifest_sha256": _MANIFEST},
            )
        ),
        failed=True,
        terminal_update={"error": _death_error(SANDBOX_DEATH_STEP_ERROR_LOCATION)},
    )
    followed_by_a_normal_step = _exit_active(
        _start_next(interrupted_without_generation()),
        terminal_update={
            "namespace_manifest_sha256": NamespaceManifestChecksum("b" * 64)
        },
    )

    assert missing.namespace_head is None
    assert unsaved_interrupted_step(missing) is True
    assert later.namespace_head is not None
    assert later.namespace_head.step_id != later.steps[-1].step_id
    assert unsaved_interrupted_step(later) is True
    assert (
        published_by_the_interrupted_step.namespace_head is not None
        and published_by_the_interrupted_step.namespace_head.step_id
        == published_by_the_interrupted_step.steps[-1].step_id
    )
    assert unsaved_interrupted_step(published_by_the_interrupted_step) is False
    assert unsaved_interrupted_step(sandbox) is True
    assert unsaved_interrupted_step(followed_by_a_normal_step) is False


def test_a_sandbox_death_sentence_does_not_repeat_the_namespace_recovery() -> None:
    recovery = render_namespace_recovery_section(
        AgentDataPlaneNamespaceRecovery(interrupted_step_unsaved=True)
    )
    facts = LostProcessFacts(
        restored_step_index=0,
        operations=(
            LostStepOperation(
                operation_id="operation-1",
                handle_type="ShellInvocationHandle",
                call="shell.spawn",
                outcome=OperationOutcome.SUCCEEDED,
            ),
        ),
    )
    crash = SandboxCrashError("ended", returncode=-9)
    statement = lost_process_statement(facts)
    death = sandbox_death_statement(crash)

    assert lost_process_statement(LostProcessFacts(restored_step_index=0)) == ""
    assert "ShellInvocationHandle" in statement
    assert death
    assert all(
        line and line not in statement and line not in death
        for line in recovery.splitlines()
    )


def _call(operation_id: str, to: str, *, step_id: StepId) -> OperationRecord:
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(operation_id),
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName("tool.transfer"),
            tool_name="bank.transfer",
            result_authority=MessageAuthority.RUNTIME,
            arguments={"to": to, "amount": 50},
        ),
        request_message_id=MessageId(f"{operation_id}-requested"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(4.0),
        phase=OperationPhase.EXECUTING,
    )


def test_the_recovery_names_each_call_of_the_interrupted_step_with_its_outcome() -> (
    None
):
    base = interrupted_without_generation()
    step_id = base.steps[-1].step_id
    bob = _call("op-bob", "Bob", step_id=step_id).model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId("op-bob-settled"),
            "terminal_at": OccurredAt(5.0),
            "result": SyscallResult(value={"ok": True}),
        }
    )
    carol = _call("op-carol", "Carol", step_id=step_id)
    dave = _call("op-dave", "Dave", step_id=step_id).model_copy(
        update={"phase": OperationPhase.REQUEST_COMMITTED}
    )
    state = base.model_copy(
        update={"operations": OperationState(operations=(bob, carol, dave))}
    )

    calls = interrupted_step_calls(state)
    rendered = render_namespace_recovery_section(
        AgentDataPlaneNamespaceRecovery(
            interrupted_step_unsaved=True, interrupted_calls=calls
        )
    ).splitlines()

    assert [call.outcome for call in calls] == [
        AgentInterruptedCallOutcome.SUCCEEDED,
        AgentInterruptedCallOutcome.OUTCOME_UNKNOWN,
        AgentInterruptedCallOutcome.NOT_STARTED,
    ]
    assert len({call.call for call in calls}) == 3
    assert all("bank.transfer(" in call.call for call in calls)
    assert "to='Carol'" in calls[1].call
    # One line per call, in issue order, after the existing recovery lines.
    assert all(line.startswith("# bank.transfer(") for line in rendered[-3:])
    assert not any(line.startswith("# bank.transfer(") for line in rendered[:-3])
    assert [line.rsplit(" → ", 1)[1] for line in rendered[-3:]] == [
        call.outcome.value for call in calls
    ]


def test_a_lost_operation_is_stated_in_call_outcome_words_not_persisted_values() -> (
    None
):
    facts = LostProcessFacts(
        restored_step_index=0,
        operations=tuple(
            LostStepOperation(
                operation_id=f"operation-{index}",
                handle_type="ShellInvocationHandle",
                call="shell.spawn",
                outcome=outcome,
            )
            for index, outcome in enumerate(
                (OperationOutcome.OUTCOME_UNKNOWN, OperationOutcome.TIMED_OUT, None)
            )
        ),
    )

    statement = lost_process_statement(facts)

    for persisted in ("outcome_unknown", "timed_out"):
        assert persisted not in statement
