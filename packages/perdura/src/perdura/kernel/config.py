"""Closed restart-required runtime configuration owned by the kernel."""

from __future__ import annotations

from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.abi.plugin.output_cap import DEFAULT_REPLY_OUTPUT_TOKENS
from perdura.kernel.security_config import SecurityConfig
from pydantic import BaseModel, Field, model_validator

__all__ = [
    "ExecutionConfig",
    "ResidencyConfig",
    "RuntimeConfig",
    "SecurityConfig",
]


class ResidencyConfig(BaseModel, frozen=True, extra="forbid"):
    """Volatile Task child residency policy."""

    # The CodeRun processes in which code works; one whose code only waits for
    # others, or whose Context rests, has no place.
    max_resident_tasks: int = Field(default=16, ge=1)
    # What the processes of resting Contexts may hold together before the one
    # idle longest ends; the namespace is already committed at each settlement.
    resting_code_max_bytes: int = Field(default=512 * 1024**2, ge=0)
    # How long a Context may commit nothing before the process and the sessions
    # its code opened end, and after them its owner.
    code_idle_reclaim_seconds: float = Field(default=15 * 60, gt=0, allow_inf_nan=False)
    namespace_generation_keep: int = Field(default=2, ge=1)
    # Sealed runtimes an Instance-owned Task-environment cache keeps, the
    # current one included, and the bytes its rebuildable Task build inputs may hold.
    task_environment_cache_keep: int = Field(default=2, ge=1)
    task_environment_uv_cache_max_bytes: int = Field(default=128 * 1024**2, ge=0)


_DEFAULT_SETTLEMENT_TIMEOUT_SECONDS = 5.0
# The literal default only for an input the resolver below cannot read as a
# mapping, or for static type-checking purposes (a bare `Field(gt=0)` with no
# default reads as a required constructor argument to a type checker, even
# though the "before" validator below always supplies one dynamically for
# ordinary dict-shaped construction -- every existing call site across this
# repository that states only `runtime_operation_timeout_seconds` relies on
# that, not on this literal). Every ordinary construction gets
# `runtime_operation_timeout_seconds` itself, matching this field's pre-split
# effective value exactly.
_SHIPPED_DECISION_PHASE_TIMEOUT_SECONDS = 300.0
# How long after the compute deadline the Host waits for a block's result
# before it kills the sandbox.
_COMPUTE_STOP_GRACE_SECONDS = 5.0


class ExecutionConfig(BaseModel, frozen=True, extra="forbid"):
    """Kernel-owned execution, idle Maintenance and recovery policy."""

    maintenance_idle_seconds: float = Field(default=30 * 60, gt=0, allow_inf_nan=False)
    # Idle Maintenance costs a whole inference; a tail shorter than this is
    # cheaper to keep than to fold. Requests and budget pressure ignore it.
    maintenance_idle_min_tail_chars: int = Field(default=16_000, ge=0)

    runtime_operation_timeout_seconds: float = Field(gt=0)
    # The decision phase (the model-completion call `_resolve_step_input`
    # resolves) and the compute phase (the sandboxed `exec_step`/`exec_block`
    # `runtime_operation_timeout_seconds` above bounds) are two sequential
    # operations within one Step, not one shared clock. Each is minted its own fresh
    # absolute deadline from its own budget, so a slow-but-progressing
    # completion can no longer starve the compute phase's budget, or be
    # starved by it. Unstated, this resolves to
    # `runtime_operation_timeout_seconds` (the resolver below), matching this
    # field's pre-split behavior exactly: decision and compute get equal
    # budgets, just no longer a shared one.
    decision_phase_timeout_seconds: float = Field(
        default=_SHIPPED_DECISION_PHASE_TIMEOUT_SECONDS, gt=0
    )
    # The most output tokens one model reply may use, reasoning included where
    # a provider counts it. A model that states a smaller maximum is sent
    # that instead; a model entry's `args.max_tokens` replaces this.
    max_output_tokens: int = Field(default=DEFAULT_REPLY_OUTPUT_TOKENS, ge=1)
    settlement_timeout_seconds: float = Field(
        default=_DEFAULT_SETTLEMENT_TIMEOUT_SECONDS, gt=0, allow_inf_nan=False
    )
    # How many consecutive CodeRuns without new input, state change or new
    # observation stop their progress chain. The retained Step execution path
    # uses this same ceiling for its consecutive no-progress outcomes.
    max_code_runs_without_progress: int = Field(default=5, ge=1)
    max_kernel_recovery_attempts: int = Field(default=3, ge=0)

    @model_validator(mode="before")
    @classmethod
    def _resolve_unstated_decision_phase_timeout(cls, data: object) -> object:
        if not isinstance(data, dict) or "decision_phase_timeout_seconds" in data:
            return data
        ceiling = data.get("runtime_operation_timeout_seconds")
        if not isinstance(ceiling, int | float):
            return data  # Let the field validator report the real problem.
        return {**data, "decision_phase_timeout_seconds": ceiling}

    @property
    def cancellation_escalation_seconds(self) -> float:
        """Past this a cancelling Task holds no legitimately running work.

        CANCELLED-STEP-011: a decision and a compute phase run one after the
        other, then the stop grace and the settlement budget, so raising a
        ceiling cannot start hard-cancelling work that is merely slow.
        """

        return (
            self.decision_phase_timeout_seconds
            + self.runtime_operation_timeout_seconds
            + _COMPUTE_STOP_GRACE_SECONDS
            + self.settlement_timeout_seconds
        )


class RuntimeConfig(BaseModel, frozen=True, extra="forbid"):
    """Sole static runtime configuration accepted before MessageLog startup."""

    residency: ResidencyConfig = Field(default_factory=ResidencyConfig)
    execution: ExecutionConfig
    mailbox_queue_maxsize: int = Field(default=512, ge=1)
    ingress_queues: IngressQueuesConfig = Field(default_factory=IngressQueuesConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    webhook_endpoints_per_job: int = Field(default=8, ge=1)
    webhook_owned_deliveries_per_minute: int = Field(default=60, ge=1)
