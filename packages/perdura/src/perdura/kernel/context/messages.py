"""Canonical Context facts reduced into the owning current state."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.execution_input import carry_pending_input
from perdura.kernel.context.goal_reopening import reopen_goal
from perdura.kernel.context.models import retain_definition_pins
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_publication_names import RUN_ADMITTED
from perdura.kernel.resource.messages import (
    reduce_resource_message,
    resource_registered_name,
    resource_removed_name,
)
from perdura.kernel.resource.models import ResourceScope
from perdura.kernel.run.maintenance_round import is_idle_maintenance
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


def reduce_context_message(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state,
        model_type=ContextState,
        location="reduce_context_message.state",
    )
    if message.meta.name == CONVERSATION_INPUT_ASSIGNED:
        return context
    if message.meta.name in {
        resource_registered_name(ResourceScope.CONTEXT),
        resource_removed_name(ResourceScope.CONTEXT),
    }:
        return context.model_copy(
            update={"resources": reduce_resource_message(context.resources, message)}
        )
    if message.meta.name == CONTEXT_OPENED:
        opened = require_closed_frozen_model_instance(
            message.data,
            model_type=ContextOpened,
            location="reduce_context_message.opened",
        )
        if (
            opened.context_id != context.record.context_id
            or opened.provisioning_message_id != context.record.provisioning_message_id
        ):
            raise ValueError(
                "Context opening must acknowledge its own provisioning intent"
            )
        if context.record.opened_message_id is not None:
            raise ValueError("Context is already opened")
        return context.model_copy(
            update={
                "record": context.record.model_copy(
                    update={
                        "opened_message_id": message.meta.id,
                        "responsible_endpoint_id": opened.responsible_endpoint_id,
                    }
                )
            }
        )
    if message.meta.name == RUN_ADMITTED:
        admitted = require_closed_frozen_model_instance(
            message.data,
            model_type=RunAdmitted,
            location="reduce_context_message.run",
        )
        admitted_context = context.with_admitted_run(
            admitted.run.model_copy(
                update={
                    "admitted_message_id": message.meta.id,
                    "admitted_at": message.meta.at,
                }
            ),
            definition_pins=retain_definition_pins(
                context.definition_pins,
                (
                    item.binding
                    for item in admitted.run.configuration.plugins
                    if item.binding is not None
                ),
            ),
        )
        if is_idle_maintenance(admitted.run.invocation):
            return admitted_context
        if (
            admitted.run.invocation.communication_origin is not None
            or admitted.run.invocation.wake_message_id is not None
        ):
            admitted_context = admitted_context.model_copy(
                update={"record": reopen_goal(admitted_context.record)}
            )
        return carry_pending_input(admitted_context, admitted.run.invocation.run_id)
    raise ValueError(f"Context reducer does not own this fact: {message.meta.name}")
