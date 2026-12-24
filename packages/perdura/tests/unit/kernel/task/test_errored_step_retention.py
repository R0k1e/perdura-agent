"""A recorded Step that ended without success keeps the evidence it reported."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.python_values import python_value_ref
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.codec import StoredRow, decode_stored_message
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationReason,
    ErrorCategory,
    StepError,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceManifestChecksum,
)
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    StepExitRecorded,
)
from perdura.primitive.identities import (
    ContextId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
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


def _step_output() -> StepOutput:
    return StepOutput(value=python_value_ref("step-result"))


def _step_error() -> StepError:
    return StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="agent code failed"),
        agent_sentence="agent code failed",
        location="agent_code:1",
    )


def _closed_registry() -> MessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    return registry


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
