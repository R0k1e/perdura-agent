"""Typed native runtime diagnostic records and capture configuration."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, unique

from perdura.primitive.identities import ContextId, InferenceAddress, OperationId
from pydantic import BaseModel, ConfigDict, Field, model_validator

RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS = 2048


@unique
class RuntimeDiagnosticSeverity(StrEnum):
    WARNING = "warning"
    ERROR = "error"


@unique
class RuntimeDiagnosticCode(StrEnum):
    NAMESPACE_GENERATION_WRITE_FAILED = "namespace_generation.write_failed"
    RUN_CHILD_FAULT = "run.child_fault"
    CONTEXT_OWNER_FAILED = "context.owner_failed"
    CONTEXT_RESIDENCY_FAILED = "context.residency_failed"
    CONTEXT_EXECUTION_FAILED = "context.execution_failed"
    CONTEXT_BUILTIN_PIN_RETAINED = "context.builtin_pin_retained"
    SANDBOX_RESTART = "sandbox.restart"
    INFERENCE_RETRY = "inference.retry"
    INFERENCE_RETRY_EXHAUSTED = "inference.retry_exhausted"
    INFERENCE_FAILED = "inference.failed"
    SCHEDULE_RECONCILE_FAILED = "schedule.reconcile_failed"
    HOST_HEARTBEAT_OVERDUE = "host.heartbeat_overdue"


class RuntimeDiagnosticDraft(BaseModel):
    """One validated diagnostic before storage assigns its identity.

    Scoped diagnostics carry their exact Context and any recorded Inference or
    CodeRun. System diagnostics carry none; an opaque identity is never parsed
    to recover another owner.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: RuntimeDiagnosticSeverity
    code: RuntimeDiagnosticCode
    occurred_at: float = Field(ge=0.0)
    summary: str = Field(
        min_length=1,
        max_length=RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS,
    )
    context_id: ContextId | None = None
    inference_id: InferenceAddress | None = None
    code_run_id: str | None = Field(default=None, min_length=1)
    operation_id: OperationId | None = None
    trace_id: str | None = None
    # Retry-diagnostic detail (INFERENCE_RETRY / INFERENCE_RETRY_EXHAUSTED):
    # which attempt failed, which provider it was retried against, and how
    # long the next backoff waits. `delay_ms` is absent on
    # INFERENCE_RETRY_EXHAUSTED, since no further attempt follows.
    attempt: int | None = None
    provider: str | None = None
    delay_ms: float | None = None
    # Terminal-failure classification (INFERENCE_FAILED): the same
    # ProviderError category/code/cause-type-or-error-type
    # _provider_error() already derives for the Agent-visible SyscallError,
    # read here instead of re-derived, so the two never diverge. Closed
    # StrEnum/exception-class-name values, never raw upstream text.
    provider_category: str | None = None
    provider_code: str | None = None
    # Exception class for owner failures; never raw exception text.
    cause_type: str | None = None

    @model_validator(mode="after")
    def _require_exact_owner(self):
        if self.context_id is None and (
            self.inference_id is not None or self.code_run_id is not None
        ):
            raise ValueError(
                "An Inference or CodeRun diagnostic requires its Context identity"
            )
        return self


class RuntimeDiagnosticRecord(RuntimeDiagnosticDraft):
    """One stored diagnostic, with what storage assigned when it recorded it.

    `host_runtime_id` names the Host run whose store recorded it: the runtime
    identity the Instance lock holder carries. A record stored before Hosts
    stamped one, or by a store opened outside a Host, has none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    diagnostic_id: str = Field(min_length=1)
    host_runtime_id: str | None = None


DEFAULT_RETENTION_MAX_TRACES = 500

__all__ = [
    "DEFAULT_RETENTION_MAX_TRACES",
    "RUNTIME_DIAGNOSTIC_SUMMARY_MAX_CHARS",
    "RuntimeDiagnosticCode",
    "RuntimeDiagnosticDraft",
    "RuntimeDiagnosticRecord",
    "RuntimeDiagnosticSeverity",
    "TracingCaptureRuntimeConfig",
]


@dataclass(frozen=True, slots=True)
class TracingCaptureRuntimeConfig:
    trace_enabled: bool
    retention_max_traces: int
    retention_max_diagnostics: int
    evaluation_preset: bool
