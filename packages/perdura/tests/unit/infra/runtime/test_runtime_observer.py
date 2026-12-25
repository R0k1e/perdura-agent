from __future__ import annotations

from dataclasses import dataclass, field

from perdura.abi.runtime_diagnostics import RuntimeDiagnosticDraft
from perdura.infra.runtime.runtime_observer import NamespaceGenerationObservation
from perdura.kernel.context.code_run_state import CodeRunId, ContextInferenceOrigin
from perdura.primitive.identities import ContextId, MessageId, OperationId


@dataclass
class _RecordingSink:
    published: list[RuntimeDiagnosticDraft] = field(default_factory=list)

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.published.append(diagnostic)


class _FailingSink:
    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        del diagnostic
        raise RuntimeError("diagnostic store unavailable")


def test_namespace_failure_summary_is_bounded_and_keeps_actionable_tail() -> None:
    sink = _RecordingSink()
    reason = "traceback\n" * 500 + "inspect the namespace generation artifact"

    NamespaceGenerationObservation(sink, lambda: 1.0).publish(
        OSError(reason),
        context_id=ContextId("context-1"),
        code_run_id=CodeRunId("code-1"),
        origin=ContextInferenceOrigin(
            operation_id=OperationId("inference-1"),
            input_message_id=MessageId("input-1"),
        ),
    )

    assert len(sink.published) == 1
    assert (
        sink.published[0].context_id,
        sink.published[0].inference_id,
        sink.published[0].operation_id,
        sink.published[0].code_run_id,
    ) == (ContextId("context-1"), "inference-1", "inference-1", "code-1")
    summary = sink.published[0].summary
    assert len(summary) <= 2048
    assert summary.startswith("OSError: ")
    assert "truncated" in summary


def test_namespace_diagnostic_failure_does_not_escape_observation() -> None:
    NamespaceGenerationObservation(_FailingSink(), lambda: 1.0).publish(
        OSError("write failed"),
        context_id=ContextId("context-1"),
        code_run_id=CodeRunId("code-1"),
        origin=None,
    )
