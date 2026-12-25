"""Serialized Context scheduling controls."""

from __future__ import annotations

from perdura.abi.context import ContextControlAction
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTROL_CONTEXT = CommandName("context.control")
CONTEXT_CONTROLLED = parse_message_name("context.controlled")


class ControlContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int | None = Field(default=None, ge=0)
    action: ContextControlAction
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ContextControlled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    action: ContextControlAction
    execution_id: RunId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    inference_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _one_execution(self) -> ContextControlled:
        if self.execution_id is not None and self.inference_id is not None:
            raise ValueError("Context control names one execution identity")
        return self
