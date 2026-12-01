"""Recorded evidence for a Run admission whose budget cannot be compacted."""

from perdura.primitive.identities import StepSeq
from pydantic import BaseModel, ConfigDict, Field


class ContextBudgetCrossing(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    step_index: StepSeq
    projected_tokens: int = Field(ge=0)
    context_window: int = Field(ge=1)
