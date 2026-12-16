"""Durable Maintenance round and idle wake identity."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import ChannelId, ContextId, MessageId, RunId
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.run.models import RunInvocation
    from perdura.kernel.run.projections import StepProjection


def normal_steps_since_maintenance(state: ContextState) -> tuple[StepProjection, ...]:
    return tuple(
        state.step(step_id)
        for step_id in state.step_progress_history().normal_since_maintenance
    )


def idle_maintenance_run_id(context_id: ContextId, settlement: MessageId) -> RunId:
    return RunId(
        derive_intent_digest(
            "context.idle-maintenance", str(context_id), str(settlement)
        )
    )


def is_idle_maintenance(invocation: RunInvocation) -> bool:
    settlement = invocation.wake_message_id
    return settlement is not None and invocation.run_id == idle_maintenance_run_id(
        invocation.context_id, settlement
    )


class MaintainedContextHistory(BaseModel):
    """The Agent's derived notes and the conversation range they replace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision: int = Field(ge=1)
    channel_id: ChannelId
    through_message_id: MessageId
    entries: tuple[Annotated[str, Field(max_length=24000)], ...] = Field(max_length=128)
