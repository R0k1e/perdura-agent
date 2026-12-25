"""Canonical Context facts reduced into the owning current state."""

from __future__ import annotations

from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, EndpointId, MessageId, RunId
from pydantic import BaseModel, ConfigDict

CONTEXT_OPENED = parse_message_name("context.opened")
CONVERSATION_INPUT_ASSIGNED = parse_message_name("context.conversation_input_assigned")


class ContextOpened(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    provisioning_message_id: MessageId
    responsible_endpoint_id: EndpointId


class RunAdmitted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run: RunRecord


class ConversationInputAssigned(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    origin: RunCommunicationOrigin
