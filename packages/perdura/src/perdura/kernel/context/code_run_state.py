"""Durable code queue owned by one Context."""

from collections.abc import Sequence
from enum import StrEnum
from typing import NewType

from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict, Field

CodeRunId = NewType("CodeRunId", str)


class CodeRunSubmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId = Field(min_length=1)
    context_id: ContextId
    canonical_code: str = Field(min_length=1)
    inputs: CodeRuntimePreparation
    deadline_at: OccurredAt


class CodeRunClaim(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    context_id: ContextId
    claim_id: MessageId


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


class CodeRunState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pending: tuple[CodeRunSubmission, ...] = ()
    active: CodeRunClaim | None = None
    settled: tuple[CodeRunSettlement, ...] = ()
