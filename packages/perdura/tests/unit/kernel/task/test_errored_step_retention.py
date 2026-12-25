"""Errored native Step facts retain only execution evidence actually reported."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.long_context_history import long_context
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.codec import StoredRow, decode_stored_message
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.execution.execution_identity import derive_step_terminal_message_id
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    CancellationReason,
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationRef,
    NamespaceManifestChecksum,
)
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import (
    FailRun,
    RecordStepExit,
    RunContinue,
    RunFail,
    RunReturn,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.generation_recovery import namespace_lineage
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.reducer import reduce_run_message
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from pydantic import ValidationError

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")
_STEP_ID = StepId("step-1")
_MANIFEST = NamespaceManifestChecksum("a" * 64)
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:retention"),
)


def _state_with_active_step() -> ContextState:
    base = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    step = base.steps[0].model_copy(
        update={
            "step_id": _STEP_ID,
            "started_message_id": MessageId("step-started"),
            "inbox_message_ids": (),
            "wake_message_ids": (),
        }
    )
    run = base.runs[0].model_copy(
        update={
            "step_ids": (step.step_id,),
            "admitted_message_id": MessageId("admitted"),
        }
    )
    return base.model_copy(
        update={
            "runs": (run,),
            "steps": (step,),
            "operations": OperationState(),
            "step_prompts": StepPromptState(),
            "work": WorkState(),
        }
    )


def _step_output() -> StepOutput:
    return StepOutput(value=python_value_ref("step-result"))


def _execution(
    *, step_id: StepId = _STEP_ID, step_index: int = 0
) -> StepExecutionRecord:
    return StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=step_id,
            step_index=step_index,
        ),
        canonical_code="result = await tool.work()\n",
        execution_result=_step_output(),
        text_output="worked\n",
    )


def _step_error() -> StepError:
    return StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="agent code failed"),
        agent_sentence="agent code failed",
        location="agent_code:1",
    )


def _failing_exit_command() -> RecordStepExit:
    return RecordStepExit(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=_STEP_ID,
        attempt=AttemptOrdinal(1),
        message_id=derive_step_terminal_message_id(MessageId("step-started")),
        occurred_at=OccurredAt(4),
        source=_SOURCE,
        terminal=StepTerminal(
            kind=StepTerminalKind.FAILED,
            failure_origin=StepFailureOrigin.LIVE,
            output=None,
            error=_step_error(),
            execution_result=_step_output(),
            namespace_manifest_sha256=_MANIFEST,
        ),
        execution=_execution(),
        transition=RunContinue(),
    )


def _decide(
    command: RecordStepExit | FailRun, state: ContextState
) -> tuple[Message, ...]:
    name = "run.record_step_exit" if isinstance(command, RecordStepExit) else "run.fail"
    definition = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == name
    )
    return definition.decision(command, state)


def _fact(batch: tuple[Message, ...]) -> StepExitRecorded:
    message = next(
        message for message in batch if message.meta.name == STEP_EXIT_RECORDED
    )
    assert isinstance(message.data, StepExitRecorded)
    return message.data


def _reduce_batch(state: ContextState, batch: tuple[Message, ...]) -> ContextState:
    registry = {item.name: item for item in context_message_definitions()}
    for message in batch:
        reduced = registry[message.meta.name].reducer(state, message)
        assert isinstance(reduced, ContextState)
        state = reduced
    return state


def _closed_registry() -> MessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    return registry


def test_errored_step_retains_the_manifest_and_result_its_step_produced() -> None:
    state = _state_with_active_step()
    command = _failing_exit_command()
    command = command.model_copy(
        update={
            "terminal": command.terminal.model_copy(
                update={"kind": StepTerminalKind.ERROR}
            ),
            "transition": RunFail(
                error=RunFailure(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="agent code failed"),
                    agent_sentence="agent code failed",
                    exit_code=1,
                ),
                origin=RunFailureClaimOrigin.AGENT_CLAIMED,
            ),
        }
    )
    batch = _decide(command, state)
    fact = _fact(batch)
    assert fact.terminal.execution_result == _step_output()
    assert fact.terminal.namespace_manifest_sha256 == _MANIFEST
    terminal = _reduce_batch(state, batch).step(_STEP_ID).terminal
    assert terminal is not None
    assert terminal.kind is StepTerminalKind.ERROR
    assert terminal.execution_result == _step_output()
    assert terminal.namespace_manifest_sha256 == _MANIFEST


def test_step_terminal_error_forbids_neither_execution_fact() -> None:
    terminal = StepTerminal(
        kind=StepTerminalKind.ERROR,
        output=None,
        error=_step_error(),
        execution_result=_step_output(),
        namespace_manifest_sha256=_MANIFEST,
    )
    assert terminal.execution_result == _step_output()
    assert terminal.namespace_manifest_sha256 == _MANIFEST
    with pytest.raises(ValidationError):
        StepTerminal(
            kind=StepTerminalKind.ERROR, output=_step_output(), error=_step_error()
        )


def test_runtime_interruption_evidence_is_exactly_scoped_to_runtime_losses() -> None:
    evidence = StepInterruptionEvidence(
        recovered_by=RuntimeComponentId("actor:context:recovery"),
        execution=StepExecutionEvidence(
            code_began=False,
            outcome_unknown_operation_ids=(),
        ),
        inbox_disposition=InterruptedInboxDisposition.REQUEUED,
    )
    interrupted = StepTerminal(
        kind=StepTerminalKind.FAILED,
        output=None,
        error=_step_error(),
        failure_origin=StepFailureOrigin.RUNTIME_INTERRUPTED,
        interruption=evidence,
    )
    assert interrupted.interruption == evidence

    with pytest.raises(ValidationError, match="exactly for runtime_interrupted"):
        StepTerminal.model_validate(
            {
                **interrupted.model_dump(mode="python"),
                "failure_origin": StepFailureOrigin.LIVE,
            }
        )

    live = StepTerminal(
        kind=StepTerminalKind.FAILED,
        output=None,
        error=_step_error(),
        failure_origin=StepFailureOrigin.LIVE,
    )
    with pytest.raises(ValidationError, match="exactly for runtime_interrupted"):
        StepTerminal.model_validate(
            {
                **live.model_dump(mode="python"),
                "failure_origin": StepFailureOrigin.RUNTIME_INTERRUPTED,
            }
        )


def test_a_succeeded_execution_cannot_be_settled_again() -> None:
    state = _state_with_active_step()
    command = _failing_exit_command().model_copy(
        update={
            "terminal": StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=_step_output(),
                error=None,
            ),
            "transition": RunReturn(value=_step_output().value),
        }
    )
    succeeded = _reduce_batch(state, _decide(command, state))
    assert run_by_id(succeeded, _RUN_ID).phase is RunPhase.SUCCEEDED

    assert succeeded.step(_STEP_ID).terminal is not None
    with pytest.raises(ValueError, match="active Step"):
        _decide(
            command.model_copy(update={"message_id": MessageId("duplicate-return")}),
            succeeded,
        )


def test_run_failure_interrupting_an_open_step_carries_neither_fact() -> None:
    state = _state_with_active_step()
    command = FailRun(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        open_step_id=_STEP_ID,
        message_id=MessageId("run-failed"),
        occurred_at=OccurredAt(4),
        source=_SOURCE,
        error=RunFailure(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(
                summary="Run failed before the Step reported"
            ),
            agent_sentence="Run failed before the Step reported",
            exit_code=1,
        ),
        origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
        execution_evidence=StepExecutionEvidence(
            code_began=False, outcome_unknown_operation_ids=()
        ),
    )
    batch = _decide(command, state)
    terminal = _fact(batch).terminal
    assert terminal.execution_result is None
    assert terminal.namespace_manifest_sha256 is None
    reduced = _reduce_batch(state, batch)
    retained = reduced.step(_STEP_ID).terminal
    assert retained is not None
    assert retained.execution_result is None
    assert retained.namespace_manifest_sha256 is None
    assert run_by_id(reduced, _RUN_ID).phase is RunPhase.FAILED
    assert reduced.namespace_head is None


def test_context_projection_rejects_a_result_the_execution_record_disagrees_with() -> (
    None
):
    command = _failing_exit_command()
    terminal = command.terminal.model_copy(
        update={
            "kind": StepTerminalKind.ERROR,
            "execution_result": StepOutput(value=python_value_ref("other-result")),
        }
    )
    fact = StepExitRecorded(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=_STEP_ID,
        attempt=AttemptOrdinal(1),
        terminal=terminal,
        execution=command.execution,
        transition=RunFail(
            error=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="failed"),
                agent_sentence="failed",
                exit_code=1,
            ),
            origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
        ),
        phase=RunPhase.FAILED,
    )
    state = _state_with_active_step()
    message = Message(
        meta=MessageMeta(
            id=command.message_id,
            name=STEP_EXIT_RECORDED,
            source=_SOURCE,
            at=command.occurred_at,
        ),
        data=fact,
    )
    with pytest.raises((ValueError, ValidationError)):
        reduced = reduce_run_message(state, message)
        ContextState.model_validate(reduced.model_dump(mode="python"))


def _minimal_native_payload() -> dict[str, object]:
    return {
        "context_id": str(_CONTEXT_ID),
        "run_id": str(_RUN_ID),
        "step_id": str(_STEP_ID),
        "attempt": 1,
        "terminal": {
            "kind": "error",
            "output": None,
            "error": _step_error().model_dump(mode="json"),
        },
        "execution": None,
        "transition": {"kind": "continue"},
        "phase": RunPhase.RUNNING.value,
    }


def test_native_error_fact_without_optional_execution_evidence_validates() -> None:
    payload = _minimal_native_payload()
    decoded = StepExitRecorded.model_validate(payload)
    assert decoded.terminal.execution_result is None
    assert decoded.terminal.namespace_manifest_sha256 is None
    registry = _closed_registry()
    assert registry.resolve_current(STEP_EXIT_RECORDED).schema_version == SchemaVersion(
        2
    )
    assert (
        registry.decode_payload(STEP_EXIT_RECORDED, SchemaVersion(1), payload)
        == decoded
    )


def test_native_error_row_without_optional_execution_evidence_decodes() -> None:
    row = StoredRow(
        seq=1,
        command_id="record-step-exit",
        command_name="run.record_step_exit",
        command_fingerprint="0" * 64,
        batch_index=0,
        batch_size=1,
        message_id="step-terminal",
        name=str(STEP_EXIT_RECORDED),
        source=_SOURCE.model_dump_json(),
        occurred_at=4,
        reply_to=None,
        caused_by=None,
        schema_version=1,
        data_json=json.dumps(_minimal_native_payload()),
    )
    message = decode_stored_message(
        row,
        path=Path("domain.db"),
        owner_database=Path("domain.db"),
        scope=MessageScope.CONTEXT,
        definitions=EffectiveMessageDefinitionRegistry(_closed_registry()),
    )
    assert isinstance(message.data, StepExitRecorded)
    assert message.data.terminal.execution_result is None
    assert message.data.terminal.namespace_manifest_sha256 is None


def test_cancelled_terminal_keeps_optional_evidence_absent_and_refuses_invented_result() -> (
    None
):
    terminal = StepTerminal(
        kind=StepTerminalKind.CANCELLED,
        output=None,
        error=None,
        cancellation_reason=CancellationReason.USER_REQUESTED,
        cancellation_mode=CancellationMode.HARD,
    )
    assert terminal.execution is None
    assert terminal.execution_result is None
    assert terminal.namespace_manifest_sha256 is None
    for evidence in (
        {"execution_result": _step_output()},
        {"namespace_manifest_sha256": _MANIFEST},
    ):
        with pytest.raises(ValidationError):
            StepTerminal.model_validate({**terminal.model_dump(), **evidence})


def _state_with_completed_then_errored_step() -> ContextState:
    state = _state_with_active_step()
    (first,) = state.steps
    completed = StepExitRecorded(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=first.step_id,
        attempt=first.attempt,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=_step_output(),
            error=None,
            namespace_manifest_sha256=NamespaceManifestChecksum("b" * 64),
        ),
        execution=None,
        transition=RunContinue(),
        phase=RunPhase.RUNNING,
    )
    state = _reduce_batch(
        state,
        (
            Message(
                meta=MessageMeta(
                    id=MessageId("step-terminal-0"),
                    name=STEP_EXIT_RECORDED,
                    source=_SOURCE,
                    at=OccurredAt(4),
                ),
                data=completed,
            ),
        ),
    )
    second = first.model_copy(
        update={
            "step_id": StepId("step-2"),
            "seq": StepSeq(1),
            "started_message_id": MessageId("step-started-2"),
            "started_at": OccurredAt(5),
        }
    )
    state = _reduce_batch(
        state,
        (
            Message(
                meta=MessageMeta(
                    id=second.started_message_id,
                    name=STEP_STARTED,
                    source=_SOURCE,
                    at=second.started_at,
                ),
                data=StepStarted(step=second),
            ),
        ),
    )
    command = _failing_exit_command().model_copy(
        update={
            "step_id": second.step_id,
            "message_id": derive_step_terminal_message_id(second.started_message_id),
            "occurred_at": OccurredAt(6),
            "execution": _execution(step_id=second.step_id, step_index=1),
            "terminal": _failing_exit_command().terminal.model_copy(
                update={"kind": StepTerminalKind.ERROR, "failure_origin": None}
            ),
            "transition": RunFail(
                error=RunFailure(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="agent code failed"),
                    agent_sentence="agent code failed",
                    exit_code=1,
                ),
                origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
            ),
        }
    )
    return _reduce_batch(state, _decide(command, state))


def test_recovery_selection_admits_an_errored_terminal_that_carries_a_manifest() -> (
    None
):
    state = _state_with_completed_then_errored_step()
    assert tuple(entry.generation for entry in namespace_lineage(state, 8)) == (
        NamespaceGenerationRef(
            step_terminal_message_id=derive_step_terminal_message_id(
                MessageId("step-started-2")
            ),
            manifest_sha256=_MANIFEST,
        ),
        NamespaceGenerationRef(
            step_terminal_message_id=MessageId("step-terminal-0"),
            manifest_sha256=NamespaceManifestChecksum("b" * 64),
        ),
    )


def test_a_run_recovered_after_an_errored_step_restores_that_steps_generation() -> None:
    state = _state_with_completed_then_errored_step()
    assert state.namespace_head is not None
    assert state.namespace_head.generation == NamespaceGenerationRef(
        step_terminal_message_id=derive_step_terminal_message_id(
            MessageId("step-started-2")
        ),
        manifest_sha256=_MANIFEST,
    )
