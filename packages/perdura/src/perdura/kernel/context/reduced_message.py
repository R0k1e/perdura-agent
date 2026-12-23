"""Finish each Context fact with its atomic inbox projection."""

from __future__ import annotations

from perdura.abi.execution.syscall import CodeRunOperationOrigin
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.kernel.context.change_views import context_change_views
from perdura.kernel.context.code_run_shown import record_code_run_shown
from perdura.kernel.context.context_tail import record_context_section_facts
from perdura.kernel.context.conversation_projection import (
    assign_conversation_input,
    project_conversation_input,
    reconcile_settled_conversation_input,
    settle_awaited_inputs,
)
from perdura.kernel.context.delegation import AWAIT_WORK_COMPLETION
from perdura.kernel.context.events.pending_firings import project_pending_event_firings
from perdura.kernel.context.execution_input import release_ended_run_carries
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_commands import record_message_values
from perdura.kernel.context.work.waits import clear_ended_work_waits
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS, step_exit_receipt
from perdura.kernel.run.inbox_lane import settle_special_step_output
from perdura.kernel.run.inbox_projection import project_run_inbox
from perdura.kernel.run.messages import RunChanged, StepExitRecorded, StepStarted
from perdura.kernel.syscall.messages import SyscallRequested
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
    context = record_message_values(context, message)
    if (
        isinstance(message.data, SyscallRequested)
        and isinstance(message.data.origin, CodeRunOperationOrigin)
        and message.data.request.name == AWAIT_WORK_COMPLETION
    ):
        operation = context.operations.require(message.data.operation_id)
        context = context.model_copy(
            update={
                "operations": context.operations.replace(
                    operation.model_copy(update={"request_position": position})
                )
            }
        )
    context = project_pending_event_firings(context, position=position, message=message)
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
    delivered = settle_awaited_inputs(delivered, message)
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
    current = clear_ended_work_waits(current, message)
    current = record_context_section_facts(current, message)
    current = record_code_run_shown(current, message)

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
            schema_version=context_message_version(view.meta.name),
            message=view,
            definitions=definitions,
        )
    return current
