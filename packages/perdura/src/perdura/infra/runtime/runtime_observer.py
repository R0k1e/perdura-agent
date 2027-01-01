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
from perdura.kernel.actor.log_advance_observer import ObserverPublishFailure
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    ContextInferenceOrigin,
    inference_public_id,
)
from perdura.primitive.identities import ContextId, LogPosition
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
    """Report a namespace that could not be saved, beside the failure itself."""

    def __init__(
        self,
        sink: RuntimeDiagnosticSink,
        clock: Callable[[], float],
    ) -> None:
        self._sink = sink
        self._clock = clock

    def publish(
        self,
        error: Exception,
        *,
        context_id: ContextId,
        code_run_id: CodeRunId,
        origin: ContextInferenceOrigin | None,
    ) -> None:
        """Name the CodeRun and, when a model asked for it, its Inference."""

        logger.warning(
            "Namespace generation write failed | context_id={} code_run_id={} "
            "error_type={} reason={}",
            context_id,
            code_run_id,
            type(error).__name__,
            error,
        )
        _publish_best_effort(
            self._sink,
            lambda: RuntimeDiagnosticDraft(
                severity=RuntimeDiagnosticSeverity.WARNING,
                code=RuntimeDiagnosticCode.NAMESPACE_GENERATION_WRITE_FAILED,
                occurred_at=self._clock(),
                summary=_bounded_diagnostic_summary(type(error).__name__, str(error)),
                context_id=context_id,
                inference_id=None if origin is None else inference_public_id(origin),
                operation_id=None if origin is None else origin.operation_id,
                code_run_id=str(code_run_id),
            ),
            location="NamespaceGenerationObservation.publish",
        )


__all__ = [
    "LogAdvanceObservation",
    "NamespaceGenerationObservation",
]
