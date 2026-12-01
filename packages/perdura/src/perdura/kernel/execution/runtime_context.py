"""Portable immutable facts required to recreate one Step runtime origin."""

from __future__ import annotations

from typing import Annotated, Self

from perdura.abi.context import ContextRevision
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.reference_input import StepReferenceInput
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


class StepContextBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    revision: ContextRevision
    goal: str
    arguments_ref: PythonValueRef | None = None
    return_contract_ref: PythonValueRef | None = None
    return_contract_excerpt: str | None = None
    opened_message_id: MessageId | None = None
    reference_inputs: tuple[StepReferenceInput, ...] = ()


class StepSettingsBinding(BaseModel):
    """The effective execution setting the Agent reads as an ambient value.

    Exactly one field, and deliberately not a projection of the whole
    ``ExecutionSettings``: the sandbox mode and the code-program budget are not
    resident disclosure because a restart-required constant does not earn per-Step cost, and they
    stay reachable only through ``workspace.settings.read()``. Adding one here
    would disclose it as a rendering side effect, so the model shape is
    what refuses it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_timezone: str | None = None


class StepDashboardBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    channel_id: str
    context_id: ContextId
    owner_context_id: ContextId
    status: str
    display_name: str


class StepParentBinding(BaseModel):
    """Identity of the canonical parent Channel exposed as ``me.parent``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    channel_id: ChannelId
    owner_context_id: ContextId


class StepRuntimeWorkItemBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    public_name: str = Field(min_length=1)
    handle_type: str = Field(min_length=1)
    data: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="run.step_runtime_context.work_item"),
    ]

    @field_validator("data")
    @classmethod
    def _require_object_data(cls, value: JsonValue) -> JsonValue:
        if not isinstance(value, dict):
            raise ValueError("StepRuntimeWorkItemBinding.data must be a JSON object")
        return value

    def object_data(self) -> JsonObject:
        return _JSON_OBJECT_ADAPTER.validate_python(self.data)


class StepRuntimeContext(BaseModel):
    """Path-free logical namespace inputs used by one exact Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    step_id: StepId
    endpoint_id: EndpointId
    step: StepSeq
    context: StepContextBinding
    started_at: OccurredAt
    mailbox: tuple[AgentVisibleMessage, ...] = ()
    dashboard: StepDashboardBinding
    parent: StepParentBinding | None = None
    work_item_bindings: tuple[StepRuntimeWorkItemBinding, ...] = ()

    @model_validator(mode="after")
    def _require_exact_owner(self) -> Self:
        if (
            self.context.revision.context_id != self.context_id
            or self.dashboard.context_id != self.context_id
            or self.dashboard.owner_context_id != self.context_id
            or (
                self.parent is not None
                and self.parent.owner_context_id != self.context_id
            )
        ):
            raise ValueError("Step runtime bindings belong to another Context or Run")
        return self


class RecordedStepRuntimeContext(BaseModel):
    """Message-safe encoding of one validated portable Step runtime context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="run.step_runtime_context"),
    ]

    @field_validator("data")
    @classmethod
    def _require_runtime_context(cls, value: JsonValue) -> JsonValue:
        StepRuntimeContext.model_validate(value)
        return value

    @classmethod
    def record(cls, context: StepRuntimeContext) -> RecordedStepRuntimeContext:
        payload = context.model_dump(mode="json")
        payload.pop("mailbox", None)
        if context.parent is None:
            payload.pop("parent", None)
        return cls(data=payload)

    def decode(self) -> StepRuntimeContext:
        return StepRuntimeContext.model_validate(self.data)


__all__ = [
    "RecordedStepRuntimeContext",
    "StepContextBinding",
    "StepDashboardBinding",
    "StepParentBinding",
    "StepRuntimeContext",
    "StepRuntimeWorkItemBinding",
    "StepSettingsBinding",
]
