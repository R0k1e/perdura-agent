"""Observation-only adapter for Actor and namespace-generation signals."""

from __future__ import annotations

from collections.abc import Callable

from loguru import logger
from perdura.abi.runtime_diagnostics import (
    RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS,
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.execution.namespace_generation import NamespaceGenerationFailure
from perdura.primitive.identities import InferenceAddress, LogPosition
from returns.result import Result, Success

_DIAGNOSTIC_TRUNCATION_MARKER = "…[truncated]…"


def _bounded_diagnostic_summary(error_type: str, reason: str) -> str:
    """Keep diagnostic identity and the actionable tail within the contract."""

    prefix = f"{error_type}: "
    if len(prefix) >= RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS:
        return prefix[:RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS]
    full_summary = f"{prefix}{reason}"
    if len(full_summary) <= RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS:
        return full_summary
    tail_length = (
        RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS
        - len(prefix)
        - len(_DIAGNOSTIC_TRUNCATION_MARKER)
    )
    return f"{prefix}{_DIAGNOSTIC_TRUNCATION_MARKER}{reason[-tail_length:]}"


def _publish_best_effort(
    sink: RuntimeDiagnosticSink,
    build: Callable[[], RuntimeDiagnosticDraft],
    *,
    location: str,
) -> None:
    """Keep diagnostic projection failures outside runtime control flow."""

    try:
        sink.publish(build())
    except Exception as error:
        logger.error(
            "Runtime diagnostic observation failed | location={} "
            "exception_type={} reason={}",
            location,
            type(error).__qualname__,
            str(error),
        )


class LogAdvanceObservation:
    """Discard body-free availability hints after successful publication."""

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        return Success(None)


class NamespaceGenerationObservation:
    """Log optional namespace-generation failures without affecting execution."""

    def __init__(
        self,
        sink: RuntimeDiagnosticSink,
        clock: Callable[[], float],
    ) -> None:
        self._sink = sink
        self._clock = clock

    def publish(self, failure: NamespaceGenerationFailure) -> None:
        logger.warning(
            "Namespace generation write failed | context_id={} run_id={} step_id={} "
            "step_terminal_message_id={} error_type={} reason={}",
            failure.context_id,
            failure.run_id,
            failure.step_id,
            failure.step_terminal_message_id,
            failure.error_type,
            failure.reason,
        )
        _publish_best_effort(
            self._sink,
            lambda: RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.WARNING,
                code=RuntimeDiagnosticCode.NAMESPACE_GENERATION_WRITE_FAILED,
                occurred_at=self._clock(),
                summary=_bounded_diagnostic_summary(
                    failure.error_type,
                    failure.reason,
                ),
                context_id=failure.context_id,
                inference_id=InferenceAddress(str(failure.run_id)),
                code_run_id=str(failure.step_id),
            ),
            location="NamespaceGenerationObservation.publish",
        )


__all__ = [
    "LogAdvanceObservation",
    "NamespaceGenerationObservation",
]
