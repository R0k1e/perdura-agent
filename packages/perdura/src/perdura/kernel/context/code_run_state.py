"""Durable code queue owned by one Context."""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import NewType

from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.abi.execution.syscall import SyscallName
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.execution.namespace_generation import NamespaceGenerationCommit
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.idempotency import derive_downstream_command_id
from perdura.kernel.run.maintenance_round import MaintainedContextHistory
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

CodeRunId = NewType("CodeRunId", str)
SUBMIT_CODE_RUN = CommandName("code_run.submit")


def code_run_id_forms(command_id: CommandId) -> tuple[CodeRunId, CodeRunId]:
    """Return the short CodeRun identity of a command and its pre-short form.

    A CodeRun submitted before the short form carries the command identity
    itself; a retry or replay of it must keep resolving to that stored run.
    """

    return (
        CodeRunId(
            short_id_from_digest(
                ObjectKind.CODE_RUN, sha256_hex(f"code-run\x00{command_id}")
            )
        ),
        CodeRunId(str(command_id)),
    )


CODE_RUN_SETTLED = parse_message_name("code_run.settled")
WORKSPACE_HANDOFF_SYSCALL = SyscallName("workspace.handoff")


def event_code_command_id(fired_message_id: MessageId) -> CommandId:
    return derive_downstream_command_id(fired_message_id, SUBMIT_CODE_RUN)


class WorkspaceHandoffArguments(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    workspace_context_id: ContextId
    instruction: str = Field(min_length=1)


class ContextInferenceOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    operation_id: OperationId
    input_message_id: MessageId


class CodeRunSubmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId = Field(min_length=1)
    context_id: ContextId
    canonical_code: str = Field(min_length=1)
    inputs: CodeRuntimePreparation
    deadline_at: OccurredAt
    goal_revision: int = Field(default=0, ge=0)
    inference_origin: ContextInferenceOrigin | None = None
    maintenance_input: MaintainedContextHistory | None = None
    conversation_reply_to: MessageId | None = Field(
        default=None,
        validation_alias=AliasChoices("conversation_reply_to", "dashboard_reply_to"),
    )


class CodeRunClaim(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    context_id: ContextId
    claim_id: MessageId
    goal_revision: int = Field(default=0, ge=0)


class CodeRunOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    NEEDS_DECISION = "needs_decision"


class CodeDecisionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=2000)
    evidence: tuple[MessageId, ...] = Field(default=(), max_length=32)


class NeedsDecision(Exception):
    """Ask for a new inference after this code invocation settles."""

    def __init__(self, reason: str, *, evidence: Sequence[MessageId] = ()) -> None:
        self.request = CodeDecisionRequest(reason=reason, evidence=tuple(evidence))
        super().__init__(self.request.reason)


class CodeRunSettlement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    claim: CodeRunClaim
    outcome: CodeRunOutcome
    detail: str = ""
    result: PythonValueRef | HandleResultRef | None = None
    decision: CodeDecisionRequest | None = None
    conversation_reply_to: MessageId | None = None
    value_excerpt: str | None = None
    maintenance_output: MaintainedContextHistory | None = None
    namespace_commit: NamespaceGenerationCommit | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_decision(self) -> CodeRunSettlement:
        if (self.outcome is CodeRunOutcome.NEEDS_DECISION) != (
            self.decision is not None
        ):
            raise ValueError("A CodeRun judgment outcome requires its decision request")
        if self.namespace_commit is not None and self.outcome not in {
            CodeRunOutcome.SUCCEEDED,
            CodeRunOutcome.NEEDS_DECISION,
        }:
            raise ValueError("Only completed CodeRuns can commit a namespace")
        return self


class CodeGoalRevision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int = Field(ge=0)


class CodeRunState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    goal_revision: CodeGoalRevision = CodeGoalRevision(value=0)
    uses_stored_goal_revision: bool = False
    pending: tuple[CodeRunSubmission, ...] = ()
    active: CodeRunClaim | None = None
    settled: tuple[CodeRunSettlement, ...] = ()
