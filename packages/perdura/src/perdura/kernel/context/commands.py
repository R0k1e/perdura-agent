"""Typed requests for the sole Context command writer."""

from __future__ import annotations

from perdura.abi.notice.message import MessageSource
from perdura.kernel.communication.history_import_commands import ImportChannelHistory
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.conversation import (
    InferenceInvocation,
    RunCommunicationOrigin,
)
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field


class ContextCommandRefused(CommandRefusal, ValueError):
    """A valid Context request conflicts with the current domain state."""


class OpenContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    provisioning_message_id: MessageId
    initial_responsible: ContextEndpointDescriptor
    parent_endpoint: ContextEndpointDescriptor | None
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class AdmitRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    invocation: RunInvocation
    lineage: ContextLineage
    configuration: ResolvedContext
    system_recovery_ceiling: int = Field(ge=0)
    responsible: ContextEndpointDescriptor
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class AdmitConversationRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    invocation: RunInvocation
    configuration: ResolvedContext
    system_recovery_ceiling: int = Field(ge=0)
    instruction: PostCommunicationMessage | None = None
    imported_history: ImportChannelHistory | None = None
    additional_inputs: tuple[PostCommunicationMessage, ...] = ()
    initial_skills: tuple[InitialRunSkill, ...] = ()
    responsible: ContextEndpointDescriptor
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class AdmitInference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    invocation: InferenceInvocation
    lineage: ContextLineage
    configuration: ResolvedContext
    responsible: ContextEndpointDescriptor
    # The other waking inputs pending beside the wake: the inference claims
    # them all, and its end consumes them.
    additional_input_ids: tuple[MessageId, ...] = ()
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class AdmitConversationInference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    invocation: InferenceInvocation
    configuration: ResolvedContext
    instruction: PostCommunicationMessage | None = None
    imported_history: ImportChannelHistory | None = None
    additional_inputs: tuple[PostCommunicationMessage, ...] = ()
    # Pending waking inputs the inference reads beside the message, such as
    # the settlements committed before it was admitted.
    claimed_input_ids: tuple[MessageId, ...] = ()
    initial_skills: tuple[InitialRunSkill, ...] = ()
    responsible: ContextEndpointDescriptor
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class AssignConversationInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    origin: RunCommunicationOrigin
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
