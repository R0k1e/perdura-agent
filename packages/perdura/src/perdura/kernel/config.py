"""Closed restart-required runtime configuration owned by the kernel."""

from __future__ import annotations

from typing import Self

from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.abi.plugin.output_cap import DEFAULT_REPLY_OUTPUT_TOKENS
from perdura.kernel.ablation import AblationPolicy
from perdura.kernel.security_config import SecurityConfig
from pydantic import BaseModel, Field, model_validator

__all__ = [
    "ResidencyConfig",
    "RuntimeConfig",
    "SecurityConfig",
    "StepExecutionConfig",
    "SyscallLimitConfig",
    "default_syscall_limits",
]


class SyscallLimitConfig(BaseModel, frozen=True, extra="forbid"):
    """Rate and concurrency limit for one host-owned Syscall."""

    max_concurrent: int = Field(default=0, ge=0)
    rate: int = Field(default=0, ge=0)
    window_secs: float = Field(default=60.0, gt=0)


class ResidencyConfig(BaseModel, frozen=True, extra="forbid"):
    """Volatile Task child residency policy."""

    max_resident_tasks: int = Field(default=16, ge=1)
    # How long a resident CodeRun process may sit with no CodeRun before the
    # Host reclaims it; its namespace is already committed at each settlement.
    code_idle_reclaim_seconds: float = Field(default=15 * 60, gt=0, allow_inf_nan=False)
    namespace_generation_keep: int = Field(default=2, ge=1)
    # Sealed runtimes an Instance-owned Task-environment cache keeps, the
    # current one included, and the bytes its rebuildable Task build inputs may hold.
    task_environment_cache_keep: int = Field(default=2, ge=1)
    task_environment_uv_cache_max_bytes: int = Field(default=128 * 1024**2, ge=0)


# The shipped settlement budget, named so the escalation default below and
# the field itself resolve it from one place.
_DEFAULT_STEP_SETTLEMENT_TIMEOUT_SECONDS = 5.0
# How long after the compute deadline the Host waits for a block's result
# before it kills the sandbox, named so the escalation default below and the
# field itself resolve it from one place.
_DEFAULT_COMPUTE_STOP_GRACE_SECONDS = 5.0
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
# What the shipped budgets resolve to (300.0 + 300.0 + 5.0 + 5.0). It is the
# literal default only for an input the resolver below cannot read as a
# mapping; every ordinary construction gets the sum of its own four budgets.
_SHIPPED_CANCELLATION_ESCALATION_SECONDS = 610.0


class StepExecutionConfig(BaseModel, frozen=True, extra="forbid"):
    """Kernel-owned Step, idle Maintenance and recovery policy."""

    maintenance_idle_seconds: float = Field(default=30 * 60, gt=0, allow_inf_nan=False)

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
    step_settlement_timeout_seconds: float = Field(
        default=_DEFAULT_STEP_SETTLEMENT_TIMEOUT_SECONDS, gt=0, allow_inf_nan=False
    )
    # At the compute deadline the sandbox stops the Step's code by raising
    # into it; this is how long the Host then waits for the Step's result
    # before it kills the process. `runtime_operation_timeout_seconds` stays
    # the one authority for when the code is stopped.
    compute_stop_grace_seconds: float = Field(
        default=_DEFAULT_COMPUTE_STOP_GRACE_SECONDS, gt=0
    )
    # How many consecutive Steps without new input, state change or new
    # observation end a Run (kernel/run/no_progress.py); also how many
    # consecutive refusals of one continuation fail its Run.
    max_steps_without_progress: int = Field(default=5, ge=1)
    max_kernel_recovery_attempts: int = Field(default=3, ge=0)
    max_system_recovery_restarts: int = Field(default=3, ge=0)
    # Past this a CANCELLING Task can hold no legitimately running Step: the
    # execution ceiling has elapsed and so has the budget for recording that
    # Step's outcome (CANCELLED-STEP-011). Declared rather than derived at its
    # construction site, so the property the validator below enforces --
    # raising the execution ceiling cannot start hard-cancelling Steps that
    # are merely slow -- is a stated bound instead of a hidden expression.
    #
    # Stating the bound is what CANCELLED-STEP-011 moved here; it did not mean
    # to make every configuration restate it. An unstated value resolves to the
    # same sum the validator requires, which is what a construction site used
    # to compute, so raising either ceiling alone stays a legal change rather
    # than becoming a refused one. A Step's decision and compute phases run
    # sequentially, not concurrently, so their worst-case total is their sum, not their
    # max. Package defaults.yml states decision 300, compute 60, grace 5 and
    # settlement 5, so the shipped sum is 370.0; a construction that only sets
    # compute 300 and leaves the rest unstated resolves to 610.0.
    cancellation_escalation_seconds: float = Field(
        default=_SHIPPED_CANCELLATION_ESCALATION_SECONDS, gt=0
    )

    @model_validator(mode="before")
    @classmethod
    def _resolve_unstated_decision_phase_timeout(cls, data: object) -> object:
        if not isinstance(data, dict) or "decision_phase_timeout_seconds" in data:
            return data
        ceiling = data.get("runtime_operation_timeout_seconds")
        if not isinstance(ceiling, int | float):
            return data  # Let the field validator report the real problem.
        return {**data, "decision_phase_timeout_seconds": ceiling}

    @model_validator(mode="before")
    @classmethod
    def _resolve_unstated_escalation(cls, data: object) -> object:
        if not isinstance(data, dict) or "cancellation_escalation_seconds" in data:
            return data
        ceiling = data.get("runtime_operation_timeout_seconds")
        # Falls back to `ceiling` directly rather than relying on
        # `_resolve_unstated_decision_phase_timeout` having already run first
        # (pydantic does not guarantee an order between two `mode="before"`
        # validators): an unstated decision-phase timeout always resolves to
        # `ceiling`, so reading it here with that same fallback is correct
        # whichever validator pydantic runs first.
        decision = data.get("decision_phase_timeout_seconds", ceiling)
        settlement = data.get(
            "step_settlement_timeout_seconds", _DEFAULT_STEP_SETTLEMENT_TIMEOUT_SECONDS
        )
        grace = data.get(
            "compute_stop_grace_seconds", _DEFAULT_COMPUTE_STOP_GRACE_SECONDS
        )
        if (
            not isinstance(ceiling, int | float)
            or not isinstance(decision, int | float)
            or not isinstance(settlement, int | float)
            or not isinstance(grace, int | float)
        ):
            return data  # Let the field validators report the real problem.
        return {
            **data,
            "cancellation_escalation_seconds": (
                decision + ceiling + grace + settlement
            ),
        }

    @model_validator(mode="after")
    def _require_escalation_covers_settlement_budget(self) -> Self:
        minimum = (
            self.decision_phase_timeout_seconds
            + self.runtime_operation_timeout_seconds
            + self.compute_stop_grace_seconds
            + self.step_settlement_timeout_seconds
        )
        if self.cancellation_escalation_seconds < minimum:
            raise ValueError(
                "StepExecutionConfig.cancellation_escalation_seconds must be at "
                "least decision_phase_timeout_seconds + "
                "runtime_operation_timeout_seconds + "
                "compute_stop_grace_seconds + "
                "step_settlement_timeout_seconds; "
                f"actual={self.cancellation_escalation_seconds!r} "
                f"minimum={minimum!r}"
            )
        return self


def default_syscall_limits() -> dict[str, SyscallLimitConfig]:
    # web_fetch carries no limiter, like its structurally identical siblings
    # (web_search, web_request, web.download).
    return {
        "shell": SyscallLimitConfig(
            max_concurrent=0,
            rate=0,
            window_secs=60.0,
        ),
    }


class RuntimeConfig(BaseModel, frozen=True, extra="forbid"):
    """Sole static runtime configuration accepted before MessageLog startup."""

    residency: ResidencyConfig = Field(default_factory=ResidencyConfig)
    step_execution: StepExecutionConfig
    mailbox_queue_maxsize: int = Field(default=512, ge=1)
    ingress_queues: IngressQueuesConfig = Field(default_factory=IngressQueuesConfig)
    syscall_limits: dict[str, SyscallLimitConfig] = Field(
        default_factory=default_syscall_limits
    )
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    # Restart-required for the same reason every field above it is: a run that
    # could change which tenses of state it holds mid-flight would produce a
    # trajectory no single manifest describes.
    ablation: AblationPolicy = Field(default_factory=AblationPolicy)
    webhook_endpoints_per_job: int = Field(default=8, ge=1)
    webhook_owned_deliveries_per_minute: int = Field(default=60, ge=1)
