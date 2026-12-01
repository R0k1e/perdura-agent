"""Durable Maintenance round and idle wake identity."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import ContextId, MessageId, RunId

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
