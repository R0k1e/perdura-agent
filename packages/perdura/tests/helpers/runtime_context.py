from __future__ import annotations

from typing import Self

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.execution.models import (
    StepTerminal,
)
from perdura.kernel.execution.runtime_context import (
    RecordedStepRuntimeContext,
    StepContextBinding,
    StepDashboardBinding,
    StepRuntimeContext,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class RecordedStepReplayRecord(BaseModel):
    """One committed code boundary a test re-executes to rebuild a namespace.

    Test-owned carrier over recorded Step facts that survive on
    ``StepProjection``. The runtime no longer replays Steps itself, so no
    production type mirrors this shape.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    step_index: StepSeq
    terminal_message_id: MessageId
    exit_command_id: CommandId
    canonical_code: str = Field(min_length=1)
    runtime_context: RecordedStepRuntimeContext
    terminal: StepTerminal

    @model_validator(mode="after")
    def _require_aligned_runtime_context(self) -> Self:
        context = self.runtime_context.decode()
        if context.step != self.step_index:
            raise ValueError(
                "RecordedStepReplayRecord.runtime_context Step index mismatch; "
                f"step_id={self.step_id!r} expected={self.step_index!r} "
                f"actual={context.step!r}"
            )
        return self


def runtime_context(
    *,
    step_index: int = 0,
    context_id: ContextId,
    run_id: RunId,
    step_id: StepId,
) -> RecordedStepRuntimeContext:
    context = StepRuntimeContext(
        context_id=context_id,
        run_id=run_id,
        step_id=step_id,
        endpoint_id=context_endpoint_id(context_id),
        step=StepSeq(step_index),
        started_at=OccurredAt(1.0),
        context=StepContextBinding(
            revision=ContextRevision(context_id=context_id, revision=0),
            instructions="Run",
        ),
        mailbox=(),
        dashboard=StepDashboardBinding(
            session_id="dashboard",
            channel_id="dashboard-1",
            context_id=context_id,
            owner_context_id=context_id,
            status="ready",
            display_name="Dashboard",
        ),
        work_item_bindings=(),
    )
    return RecordedStepRuntimeContext.record(context)


__all__ = ["RecordedStepReplayRecord", "runtime_context"]
