"""Kernel-only conversion of volatile Run child faults into durable commands."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.execution.execution_identity import derive_step_exit_command_id
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepExecutionRecord,
)
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
    TaskEnvironmentUnavailable,
    error_category,
)
from perdura.kernel.execution.step_interruption import StepExecutionEvidence
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
    derive_refused_command_settlement_id,
)
from perdura.kernel.run.commands import (
    FailRun,
)
from perdura.kernel.run.definitions import FAIL_RUN
from perdura.kernel.run.failure import (
    RunFailure,
    RunFailureClaimOrigin,
    RunPluginsUnavailable,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    StepId,
)
from pydantic import BaseModel, ConfigDict


@unique
class RunChildFaultStage(StrEnum):
    LIFECYCLE = "lifecycle"
    DISPATCH = "dispatch"


class RunChildFault(BaseModel):
    """Typed volatile child failure; it is not itself a durable fact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    attempt: AttemptOrdinal
    stage: RunChildFaultStage
    error_type: str
    category: ErrorCategory
    reason: str
    # Whether the Run runtime could not be built because the Host could not make
    # its environment or load its Plugins, which is a different thing to report than a dead actor.
    environment_unavailable: bool = False
    step_started_message_id: MessageId | None = None
    execution: StepExecutionRecord | None = None


def run_child_fault(
    *,
    context_id: ContextId,
    run_id: RunId,
    attempt: AttemptOrdinal,
    stage: RunChildFaultStage,
    error: BaseException,
    step_started_message_id: MessageId | None = None,
) -> RunChildFault:
    return RunChildFault(
        context_id=context_id,
        run_id=run_id,
        attempt=attempt,
        stage=stage,
        error_type=type(error).__name__,
        category=error_category(error),
        reason=str(error),
        environment_unavailable=isinstance(
            error, TaskEnvironmentUnavailable | RunPluginsUnavailable
        ),
        step_started_message_id=step_started_message_id,
        execution=(error.execution if isinstance(error, SandboxCrashError) else None),
    )


def build_pre_step_failure_command(
    *,
    anchor_message_id: MessageId,
    occurred_at: OccurredAt,
    fault: RunChildFault,
    execution_evidence: StepExecutionEvidence,
) -> Command:
    if fault.category is ErrorCategory.POLICY_DENIED:
        summary = f"Execution permission refused; stage={fault.stage.value} reason={fault.reason}"
    elif fault.environment_unavailable:
        summary = (
            "Run environment unavailable; "
            f"stage={fault.stage.value} reason={fault.reason}"
        )
    else:
        summary = (
            "PythonRuntimeActor exited unexpectedly; "
            f"stage={fault.stage.value} error_type={fault.error_type}"
        )
    return _fail_run_command(
        command_id=derive_downstream_command_id(anchor_message_id, FAIL_RUN),
        summary=summary,
        occurred_at=occurred_at,
        context_id=fault.context_id,
        run_id=fault.run_id,
        category=fault.category,
        execution_evidence=execution_evidence,
    )


def build_continuation_failure_command(
    *,
    refused_command_id: CommandId,
    occurred_at: OccurredAt,
    consecutive_refusals: int,
    context_id: ContextId,
    run_id: RunId,
    category: ErrorCategory,
    error_type: str,
    reason: str,
    execution_evidence: StepExecutionEvidence,
) -> Command:
    """Settle one Run whose continuation the Context refused up to the ceiling.

    The identity comes from the refused Command rather than from the Message it
    answers: a `run.start` continuation answers the very Message its Run's
    pre-Step failure Command anchors on, so sharing that anchor would offer one
    CommandId two payloads.
    """

    if consecutive_refusals < 1:
        raise ValueError(
            "fault_policy.build_continuation_failure_command: "
            "consecutive_refusals must be positive; "
            f"actual={consecutive_refusals}"
        )
    return _fail_run_command(
        command_id=derive_refused_command_settlement_id(refused_command_id, FAIL_RUN),
        summary=(
            "Run continuation refused "
            f"{consecutive_refusals} consecutive times; "
            f"command_id={refused_command_id!r} error_type={error_type} "
            f"reason={reason}"
        ),
        occurred_at=occurred_at,
        context_id=context_id,
        run_id=run_id,
        category=category,
        execution_evidence=execution_evidence,
    )


def build_unrecorded_step_exit_failure_command(
    *,
    step_started_message_id: MessageId,
    step_id: StepId,
    attempts: int,
    occurred_at: OccurredAt,
    fault: RunChildFault,
    execution_evidence: StepExecutionEvidence,
) -> Command:
    """Fail one Run whose Step exit the Context did not record on any attempt.

    The identity comes from the unrecorded exit's own CommandId, as for a
    refused continuation, so it is disjoint from the child's pre-Step failure.
    `fault` is the refusal the Context gave on the first attempt, which is the
    reason the Run failed.
    """

    if attempts < 1:
        raise ValueError(
            "fault_policy.build_unrecorded_step_exit_failure_command: "
            f"attempts must be positive; actual={attempts}"
        )
    return _fail_run_command(
        command_id=derive_refused_command_settlement_id(
            derive_step_exit_command_id(step_started_message_id), FAIL_RUN
        ),
        summary=(
            f"Execution permission refused; stage={fault.stage.value} reason={fault.reason}"
            if fault.category is ErrorCategory.POLICY_DENIED
            else (
                f"Step exit was not recorded after {attempts} attempts; "
                f"step_id={step_id!r} "
                f"step_started_message_id={step_started_message_id!r} "
                f"error_type={fault.error_type} reason={fault.reason}"
            )
        ),
        occurred_at=occurred_at,
        context_id=fault.context_id,
        run_id=fault.run_id,
        category=fault.category,
        execution_evidence=execution_evidence,
        open_step_id=step_id,
    )


def _fail_run_command(
    *,
    command_id: CommandId,
    summary: str,
    occurred_at: OccurredAt,
    context_id: ContextId,
    run_id: RunId,
    category: ErrorCategory,
    execution_evidence: StepExecutionEvidence,
    open_step_id: StepId | None = None,
) -> Command:
    return Command(
        command_id=command_id,
        name=FAIL_RUN,
        data=FailRun(
            context_id=context_id,
            run_id=run_id,
            error=RunFailure(
                category=category,
                developer=DeveloperDiagnostic(summary=summary),
                agent_sentence=stated_text_sentence(
                    None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
                ),
                exit_code=1,
            ),
            # A dead child, an unbuilt environment, a refused continuation and
            # an unrecorded Step exit are each a fault, never a declared limit.
            origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
            message_id=derive_message_id(command_id, 0),
            occurred_at=occurred_at,
            open_step_id=open_step_id,
            execution_evidence=execution_evidence,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("run-supervision"),
            ),
        ),
    )


__all__ = [
    "RunChildFault",
    "RunChildFaultStage",
    "build_continuation_failure_command",
    "build_pre_step_failure_command",
    "build_unrecorded_step_exit_failure_command",
    "run_child_fault",
]
