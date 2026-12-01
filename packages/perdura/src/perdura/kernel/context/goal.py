"""Context function signature and its committed outcome.

Arguments and return shape are fixed at creation. The operator may revise
the goal text; a revision or actionable message clears a settled outcome so the function is
pending again.
"""

from typing import Annotated, Literal, Self

from perdura.abi.context import ContextGoalStatus
from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.kernel.execution.public_value_projection import PythonValuePublicProjection
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    StepId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ContextGoalCreator(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    execution_id: RunId
    operation_id: OperationId


class ContextGoalSignature(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    arguments: PythonValueRef | None = None
    arguments_excerpt: str | None = None
    return_contract: PythonValueRef | None = None
    # The return contract as the Agent reads it, computed once at creation by
    # return_contract_excerpt: [Me] and the bare-return refusal both
    # state this text.
    return_contract_excerpt: str | None = None
    inputs: tuple[ResourceId, ...] = ()
    creator: ContextGoalCreator | None = None

    @model_validator(mode="after")
    def _require_creation_identity(self) -> Self:
        if len(self.inputs) != len(set(self.inputs)):
            raise ValueError("Context goal input resources must be unique")
        if (self.return_contract is None) != (self.return_contract_excerpt is None):
            raise ValueError(
                "A Context return contract and its excerpt are declared together"
            )
        return self


class _GoalOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    occurred_at: OccurredAt
    execution_id: RunId


class ContextGoalReturned(_GoalOutcome):
    kind: Literal[ContextGoalStatus.RETURNED] = ContextGoalStatus.RETURNED
    step_id: StepId
    value: PythonValueRef | HandleResultRef | None = None
    excerpt: str | None = None
    public_projection: PythonValuePublicProjection | None = None


class ContextGoalFailed(_GoalOutcome):
    """A finally failed Run's outcome; `step_id` is None when it failed between Steps."""

    kind: Literal[ContextGoalStatus.FAILED] = ContextGoalStatus.FAILED
    step_id: StepId | None
    error: RunFailure
    origin: RunFailureClaimOrigin


ContextGoalOutcome = Annotated[
    ContextGoalReturned | ContextGoalFailed,
    Field(discriminator="kind"),
]
