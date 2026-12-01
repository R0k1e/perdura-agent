"""Context scheduling observations, independent of function outcomes."""

from perdura.abi.context import ContextExecutionStatus, ContextGoalStatus
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field


class ContextControlRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    expected_revision: int = Field(ge=0, strict=True)


class ContextSchedulingView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    control_revision: int = Field(ge=0)
    status: ContextExecutionStatus
    goal_status: ContextGoalStatus
