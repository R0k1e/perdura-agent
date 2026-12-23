"""Canonical requests that open a native Run's isolated special Step lane."""

from __future__ import annotations

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.commands import RunCommand
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel

RUN_CONTEXT_BUDGET_UNRELIEVABLE = parse_message_name("run.context_budget_unrelievable")
RECORD_CONTEXT_BUDGET_UNRELIEVABLE = CommandName(
    "run.record_context_budget_unrelievable"
)


class RunContextBudgetUnrelievable(ContextBudgetCrossing):
    context_id: ContextId
    run_id: RunId


class RecordContextBudgetUnrelievable(RunCommand):
    crossing: ContextBudgetCrossing


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return (
        isinstance(data, RecordContextBudgetUnrelievable)
        and isinstance(state, ContextState)
        and data.context_id == state.record.context_id
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=RecordContextBudgetUnrelievable, location="run.budget.command"
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="run.budget.state"
    )
    run = run_by_id(context, command.run_id)
    if (
        run.phase is not RunPhase.RUNNING
        or legacy_steps.active_step(context, command.run_id) is not None
    ):
        raise ValueError("Budget crossing requires its Run between Steps")
    if legacy_steps.has_active_step(context):
        raise ValueError("Budget crossing requires the conversation between Steps")
    if command.crossing.step_index != legacy_steps.next_step_seq(context):
        raise ValueError("Budget crossing must name the actual next Step number")
    if any(
        entry.step_index == command.crossing.step_index
        for entry in legacy_steps.conversation_lineage(context).context_budget_crossings
    ):
        raise ValueError("This admission already recorded its budget crossing")
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=RUN_CONTEXT_BUDGET_UNRELIEVABLE,
                source=command.source,
                at=command.occurred_at,
            ),
            data=RunContextBudgetUnrelievable(
                context_id=command.context_id,
                run_id=command.run_id,
                **command.crossing.model_dump(),
            ),
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="run.budget.reduce"
    )
    fact = require_closed_frozen_model_instance(
        message.data,
        model_type=RunContextBudgetUnrelievable,
        location="run.budget.fact",
    )
    if fact.context_id != context.record.context_id:
        raise ValueError("Budget crossing belongs to another Context")
    run_by_id(context, fact.run_id)
    crossing = ContextBudgetCrossing(
        step_index=fact.step_index,
        projected_tokens=fact.projected_tokens,
        context_window=fact.context_window,
    )
    lineage = legacy_steps.conversation_lineage(context)
    return context.model_copy(
        update={
            "conversation": lineage.model_copy(
                update={
                    "context_budget_crossings": (
                        *lineage.context_budget_crossings,
                        crossing,
                    )
                }
            )
        }
    )


def context_budget_unrelievable_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=RUN_CONTEXT_BUDGET_UNRELIEVABLE,
            scope=MessageScope.CONTEXT,
            payload=RunContextBudgetUnrelievable,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )


def context_budget_unrelievable_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=RECORD_CONTEXT_BUDGET_UNRELIEVABLE,
            actor_scope=ActorScope.CONTEXT,
            input_model=RecordContextBudgetUnrelievable,
            fingerprint_projector=default_fingerprint_projector(
                RecordContextBudgetUnrelievable
            ),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(RUN_CONTEXT_BUDGET_UNRELIEVABLE,),
        ),
    )
