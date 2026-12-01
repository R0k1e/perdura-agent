from __future__ import annotations

from dataclasses import dataclass, field

from perdura.abi.runtime_diagnostics import RuntimeDiagnosticDraft
from perdura.infra.runtime.runtime_observer import NamespaceGenerationObservation
from perdura.kernel.execution.namespace_generation import NamespaceGenerationFailure
from perdura.primitive.identities import ContextId, MessageId, RunId, StepId


@dataclass
class _RecordingSink:
    published: list[RuntimeDiagnosticDraft] = field(default_factory=list)

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.published.append(diagnostic)


class _FailingSink:
    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        del diagnostic
        raise RuntimeError("diagnostic store unavailable")


def _namespace_failure(reason: str) -> NamespaceGenerationFailure:
    return NamespaceGenerationFailure(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        step_id=StepId("step-1"),
        step_terminal_message_id=MessageId("terminal-1"),
        error_type="OSError",
        reason=reason,
    )


def test_namespace_failure_summary_is_bounded_and_keeps_actionable_tail() -> None:
    sink = _RecordingSink()
    reason = "traceback\n" * 500 + "inspect the namespace generation artifact"

    NamespaceGenerationObservation(sink, lambda: 1.0).publish(
        _namespace_failure(reason)
    )

    assert len(sink.published) == 1
    assert (
        sink.published[0].context_id,
        sink.published[0].run_id,
        sink.published[0].step_id,
    ) == (ContextId("context-1"), RunId("run-1"), StepId("step-1"))
    summary = sink.published[0].summary
    assert len(summary) <= 2048
    assert summary.startswith("OSError: ")
    assert "truncated" in summary


def test_namespace_diagnostic_failure_does_not_escape_observation() -> None:
    NamespaceGenerationObservation(_FailingSink(), lambda: 1.0).publish(
        _namespace_failure("write failed")
    )
