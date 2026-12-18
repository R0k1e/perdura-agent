"""Finish each Context fact with its atomic inbox and wait-position projection."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.kernel.context.change_views import context_change_views
from perdura.kernel.context.conversation_projection import (
    assign_conversation_input,
    project_conversation_input,
    reconcile_settled_conversation_input,
)
from perdura.kernel.context.execution_input import release_ended_run_carries
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_WAIT_REGISTERED
from perdura.kernel.context.work.models import WorkWaitRegistered
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS, step_exit_receipt
from perdura.kernel.run.inbox_lane import settle_special_step_output
from perdura.kernel.run.inbox_projection import project_run_inbox
from perdura.kernel.run.messages import RunChanged, StepExitRecorded, StepStarted
from perdura.kernel.syscall.readiness import terminal_readiness
from perdura.primitive.identities import LogPosition, SchemaVersion
from pydantic import BaseModel


def finish_context_message(
    state: BaseModel,
    *,
    position: LogPosition,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.reduced_message"
    )
    if message.meta.name == WORK_WAIT_REGISTERED:
        registered = require_closed_frozen_model_instance(
            message.data,
            model_type=WorkWaitRegistered,
            location="context.reduced_message.wait",
        )
        item = context.work.require(registered.work_item_id)
        wait = item.active_wait
        if wait is None or wait.registration_id != message.meta.id:
            raise ValueError(
                "Reduced Work wait does not match its committed registration"
            )
        positioned = item.model_copy(
            update={
                "active_wait": wait.model_copy(
                    update={"registration_position": position}
                )
            }
        )
        context = context.model_copy(
            update={
                "work": context.work.replace(positioned),
            }
        )
    if isinstance(message.data, StepStarted) and message.data.step.seq > 0:
        for notice in context_change_views(message):
            context = require_closed_frozen_model_instance(
                finish_context_message(
                    context,
                    position=position,
                    schema_version=SchemaVersion(1),
                    message=notice,
                    definitions=definitions,
                ),
                model_type=ContextState,
                location="context.reduced_message.admission_notice",
            )
    context = project_conversation_input(
        context, position=position, message=message, definitions=definitions
    )
    context = assign_conversation_input(context, message)
    inbox = project_run_inbox(
        context,
        position=position,
        schema_version=schema_version,
        message=message,
        definitions=definitions,
    )
    delivered = reconcile_settled_conversation_input(
        context.model_copy(update={"inbox": inbox}), message
    )
    if isinstance(message.data, RunChanged):
        delivered = release_ended_run_carries(
            delivered, message.data.run.invocation.run_id
        )
    elif isinstance(message.data, StepExitRecorded):
        delivered = release_ended_run_carries(delivered, message.data.run_id)
    settled = settle_special_step_output(
        delivered, message.meta.name, message.meta.id, definitions
    )
    current = (
        delivered
        if settled is inbox
        else delivered.model_copy(update={"inbox": settled})
    )

    if isinstance(message.data, StepExitRecorded):
        views = tuple(
            view
            for name in EXIT_RECEIPT_FIELDS
            if (view := step_exit_receipt(message, name)) is not None
        )
    elif isinstance(message.data, StepStarted):
        views = ()
    else:
        readiness = terminal_readiness(message)
        views = context_change_views(message) if readiness is None else (readiness,)
    for view in views:
        current = finish_context_message(
            current,
            position=position,
            schema_version=SchemaVersion(1),
            message=view,
            definitions=definitions,
        )
    return current
