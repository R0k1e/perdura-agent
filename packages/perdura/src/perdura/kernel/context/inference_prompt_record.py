"""The raw record of one request to a model, as that model received it.

A request is recorded just before it is sent, so a refused, interrupted or
unanswered request has a record too. Modern requests already have an immutable
admission. A retained request that predates this admission can establish its
historical authority when the original Run facts prove it. The runtime reads
the resulting admission; the Dashboard, trajectory export and raw history
read the request on demand. The message log keeps long texts once by content.
"""

from __future__ import annotations

from enum import StrEnum
from hashlib import sha256
from typing import Annotated

from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageMeta,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.inference_admission import retained_inference_admission
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

RECORD_INFERENCE_PROMPT = CommandName("inference.record_prompt")
INFERENCE_PROMPT_RECORDED = parse_message_name("inference.prompt_recorded")


class InferencePromptPurpose(StrEnum):
    REPLY = "reply"
    MAINTENANCE = "maintenance"
    NAMING = "naming"


class InferencePromptRecorded(BaseModel):
    """One request: its messages and tools in the shape every Provider adapter reads.

    Media stands as its path and digest, and a configured secret as its
    placeholder.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    purpose: InferencePromptPurpose
    # The inference whose turn sent it; a naming request belongs to none.
    inference_id: OperationId | None = None
    turn: int = Field(default=0, ge=0)
    model_id: str
    requested_at: OccurredAt
    # Names the exact content: two requests with one revision are the same.
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    messages: Annotated[JsonValue, ExternalProtocolData(protocol="provider.messages")]
    tools: Annotated[JsonValue, ExternalProtocolData(protocol="provider.tools")]

    @model_validator(mode="after")
    def _request_identity(self) -> InferencePromptRecorded:
        if self.run_id is None and self.inference_id is None:
            raise ValueError(
                "A recorded provider request requires its execution identity"
            )
        return self


class RecordInferencePrompt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource
    request: InferencePromptRecorded


def prompt_revision(messages: JsonValue, tools: JsonValue) -> str:
    return sha256(
        canonical_json({"messages": messages, "tools": tools}).encode()
    ).hexdigest()


def _reduce(state: ContextState, message: Message) -> ContextState:
    if (
        not isinstance(message.data, InferencePromptRecorded)
        or message.data.context_id != state.record.context_id
    ):
        raise ValueError("A request record belongs to the Context that sent it")
    if (
        message.data.purpose is InferencePromptPurpose.NAMING
        or message.data.inference_id is None
    ):
        return state
    if state.code_runs.inference_admission(message.data.inference_id) is not None:
        return state
    if message.data.run_id is None:
        raise ValueError(
            "A native model request requires its recorded Inference admission"
        )
    return retained_inference_admission(
        state,
        run_id=message.data.run_id,
        inference_id=message.data.inference_id,
        model_id=message.data.model_id,
        evidence_message_id=message.meta.id,
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return isinstance(data, RecordInferencePrompt) and isinstance(state, ContextState)


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    if not isinstance(state, ContextState) or not isinstance(
        data, RecordInferencePrompt
    ):
        raise TypeError("Recording a request requires its Context")
    request = data.request
    if (
        request.purpose is not InferencePromptPurpose.NAMING
        and request.inference_id is not None
    ):
        admission = state.code_runs.inference_admission(request.inference_id)
        if (
            admission is None
            or admission.lifecycle is None
            or admission.lifecycle.phase is not InferencePhase.QUEUED
            or admission.origin.run_id != request.run_id
            or admission.model_id != request.model_id
            or admission.maintenance
            != (request.purpose is InferencePromptPurpose.MAINTENANCE)
        ):
            raise ContextCommandRefused(
                "Model request must name the exact active Inference and admitted model"
            )
    message = Message(
        meta=MessageMeta(
            id=data.message_id,
            name=INFERENCE_PROMPT_RECORDED,
            at=data.occurred_at,
            source=data.source,
        ),
        data=data.request,
    )
    _reduce(state, message)
    return (message,)


def inference_prompt_message_definition() -> MessageDefinition:
    return MessageDefinition(
        name=INFERENCE_PROMPT_RECORDED,
        scope=MessageScope.CONTEXT,
        payload=InferencePromptRecorded,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )


def inference_prompt_command_definition() -> CommandDefinition:
    return CommandDefinition(
        name=RECORD_INFERENCE_PROMPT,
        actor_scope=ActorScope.CONTEXT,
        input_model=RecordInferencePrompt,
        fingerprint_projector=default_fingerprint_projector(RecordInferencePrompt),
        authorizer=_authorize,
        decision=_decide,
        emitted_message_names=(INFERENCE_PROMPT_RECORDED,),
    )
