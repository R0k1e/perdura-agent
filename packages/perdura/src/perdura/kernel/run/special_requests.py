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
from perdura.kernel.execution.code_history_compaction import CodeHistoryCompactionPlan
from perdura.kernel.inbox.entries import require_inbox_entry
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.run.commands import RunCommand
from perdura.kernel.run.inbox_projection import deliverable_pending
from perdura.kernel.run.maintenance_round import normal_steps_since_maintenance
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    RunId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, Field

RUN_COMPRESSION_REQUESTED = parse_message_name("run.compression_requested")
RUN_MAINTENANCE_REQUESTED = parse_message_name("run.maintenance_requested")
REQUEST_RUN_COMPRESSION = CommandName("run.request_compression")
REQUEST_RUN_MAINTENANCE = CommandName("run.request_maintenance")


class MaintenanceEvidenceStepRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    step_id: StepId
    step_index: StepSeq


class RunCompressionRequested(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    plan: CodeHistoryCompactionPlan


class RunMaintenanceRequested(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    effective_interval_steps: int = Field(gt=0)
    evidence_steps: tuple[MaintenanceEvidenceStepRef, ...]


class RequestRunCompression(RunCommand):
    plan: CodeHistoryCompactionPlan


class RequestRunMaintenance(RunCommand):
    effective_interval_steps: int = Field(gt=0)
    evidence_steps: tuple[MaintenanceEvidenceStepRef, ...]


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return (
        isinstance(data, RunCommand)
        and isinstance(state, ContextState)
        and data.context_id == state.record.context_id
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="run.special_request.state"
    )
    if not isinstance(data, RequestRunCompression | RequestRunMaintenance):
        raise TypeError("Expected a native Run special request")
    run = run_by_id(context, data.run_id)
    if (
        run.phase is not RunPhase.RUNNING
        or legacy_steps.active_step(context, data.run_id) is not None
    ):
        raise ValueError("Special request requires its Run between active Steps")
    if isinstance(data, RequestRunCompression):
        name = RUN_COMPRESSION_REQUESTED
        payload = RunCompressionRequested(
            context_id=data.context_id, run_id=data.run_id, plan=data.plan
        )
    else:
        name = RUN_MAINTENANCE_REQUESTED
        evidence = tuple(
            MaintenanceEvidenceStepRef(step_id=step.step_id, step_index=step.seq)
            for step in normal_steps_since_maintenance(context)
        )
        if (
            not evidence
            or data.evidence_steps != evidence
            or (data.effective_interval_steps != len(evidence))
        ):
            raise ValueError(
                "Maintenance evidence must name the Context's ended normal Steps"
            )
        payload = RunMaintenanceRequested(
            context_id=data.context_id,
            run_id=data.run_id,
            effective_interval_steps=data.effective_interval_steps,
            evidence_steps=data.evidence_steps,
        )
    if any(
        require_inbox_entry(context, delivery.message_id).name == name
        for delivery in deliverable_pending(context, run)
    ):
        raise ValueError("The Run already has this special request pending")
    return (
        Message(
            meta=MessageMeta(
                id=data.message_id, name=name, at=data.occurred_at, source=data.source
            ),
            data=payload,
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="run.special_request.reduce"
    )
    if not isinstance(message.data, RunCompressionRequested | RunMaintenanceRequested):
        raise TypeError("Expected a native special request fact")
    if message.data.context_id != context.record.context_id:
        raise ValueError("Special request belongs to another Context")
    run_by_id(context, message.data.run_id)
    return context


def special_run_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=model,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
        for name, model in (
            (RUN_COMPRESSION_REQUESTED, RunCompressionRequested),
            (RUN_MAINTENANCE_REQUESTED, RunMaintenanceRequested),
        )
    )


def special_run_command_definitions() -> tuple[CommandDefinition, ...]:
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=model,
            fingerprint_projector=default_fingerprint_projector(model),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(message,),
        )
        for name, model, message in (
            (REQUEST_RUN_COMPRESSION, RequestRunCompression, RUN_COMPRESSION_REQUESTED),
            (REQUEST_RUN_MAINTENANCE, RequestRunMaintenance, RUN_MAINTENANCE_REQUESTED),
        )
    )
