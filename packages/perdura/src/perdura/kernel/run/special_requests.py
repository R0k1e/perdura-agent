"""Recorded requests of a Run for its special Steps."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.execution.code_history_compaction import CodeHistoryCompactionPlan
from perdura.kernel.run.definitions import refuse_recorded_message
from perdura.primitive.identities import (
    ContextId,
    RunId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, Field

RUN_COMPRESSION_REQUESTED = parse_message_name("run.compression_requested")
RUN_MAINTENANCE_REQUESTED = parse_message_name("run.maintenance_requested")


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


def special_run_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=model,
            schema_version=SchemaVersion(1),
            reducer=refuse_recorded_message,
        )
        for name, model in (
            (RUN_COMPRESSION_REQUESTED, RunCompressionRequested),
            (RUN_MAINTENANCE_REQUESTED, RunMaintenanceRequested),
        )
    )
