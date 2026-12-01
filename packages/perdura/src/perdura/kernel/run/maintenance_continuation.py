"""Plan Maintenance requests from the Context's durable conversation.

Ordinary window advances (MAINT-001) take precedence over budget remedies
with headroom (MAINT-002/003). The Host may also wake an idle Context for one
Maintenance Step. Each request names the ended NORMAL Steps across executions
since the last ended Maintenance Step, including a failed one.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.continuation import RunContinuation, required_attempt
from perdura.kernel.run.inbox_lane import (
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.maintenance_round import normal_steps_since_maintenance
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.special_requests import (
    REQUEST_RUN_MAINTENANCE,
    MaintenanceEvidenceStepRef,
    RequestRunMaintenance,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId


@runtime_checkable
class MaintenanceContinuationPlanner(Protocol):
    """Whether and how this run keeps its Runs on a maintenance cadence.

    Two named implementations live in this module and a run holds exactly one
    of them, selected once at the composition root. A run holding no
    commitment authority holds no cadence either. Neither
    implementation decides *whether* Maintenance is due -- a caller asks this
    Protocol only when it has already decided a Maintenance Step should ride
    the current admission.
    """

    def __call__(
        self,
        state: ContextState,
        run: RunRecord,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        enabling_message_id: MessageId,
        occurred_at: OccurredAt,
    ) -> RunContinuation | None: ...


def ceiling_triggered_maintenance_pending(
    *,
    upcoming_mode: StepMode,
    compression_just_ran: bool,
    current_window: RetainedTurnWindow,
    ceiling_window: RetainedTurnWindow,
    accumulated_normal_steps: int,
) -> bool:
    """Whether MAINT-001's ordinary-ceiling Maintenance request fires this
    admission. The Context's accumulated NORMAL Steps also carry the
    existing ceiling across floor advances and execution boundaries.

    An ordinary, non-forced ceiling advance asks for Maintenance
    unconditionally -- before the token budget is even considered -- because
    the ceiling alone evicts the same retained body a budget-triggered jump
    would, and there is no resource-scarcity reason to gate it on headroom
    the way the budget-triggered path (MAINT-002) is. `ceiling_window.floor
    != current_window.floor` is exactly the pure ceiling-crossing condition
    `RetainedTurnWindow.advance` answers; excluding `compression_just_ran`
    keeps this from ever firing on the Step whose own advance is already
    forced by `jump_to_bound` under an unrelated rule. When true, the caller
    rides `current_window` unchanged by returning without ever reaching
    `admitted_window`; the ceiling advance itself defers to the following
    admission, which recomputes it fresh from the still-unadvanced recorded
    floor. This precedes and, when the budget-triggered condition also holds
    the same admission, pre-empts it (MAINT-003): that path is simply never
    reached this admission, and re-derives fresh, unaffected, at the next
    one.
    """

    return (
        upcoming_mode is StepMode.NORMAL
        and not compression_just_ran
        and (
            ceiling_window.floor != current_window.floor
            or (
                current_window.ceiling is not None
                and accumulated_normal_steps > current_window.ceiling
            )
        )
    )


def no_maintenance_continuation(
    state: ContextState,
    run: RunRecord,
    *,
    definitions: EffectiveMessageDefinitionRegistry,
    enabling_message_id: MessageId,
    occurred_at: OccurredAt,
) -> RunContinuation | None:
    """Issue no maintenance cadence (the ablation opt-out)."""

    del state, run, definitions, enabling_message_id, occurred_at
    return None


def maintenance_request_continuation(
    state: ContextState,
    run: RunRecord,
    *,
    definitions: EffectiveMessageDefinitionRegistry,
    enabling_message_id: MessageId,
    occurred_at: OccurredAt,
) -> RunContinuation | None:
    """Request one Maintenance Step naming every NORMAL Step since the last.

    Never asks whether Maintenance is due -- the caller has already decided that. `None` when a maintenance-lane
    delivery is already pending, or when no NORMAL Step has run since the
    last Maintenance Step, whatever its exit.
    """

    pending = pending_inbox_ids_for_mode(
        state,
        run,
        StepMode.MAINTENANCE,
        pending_lane_from(definitions),
    )
    if pending:
        return None
    normal_steps = normal_steps_since_maintenance(state)
    if not normal_steps:
        return None
    command_id = derive_downstream_command_id(
        enabling_message_id,
        REQUEST_RUN_MAINTENANCE,
    )
    return RunContinuation(
        command=Command(
            command_id=command_id,
            name=REQUEST_RUN_MAINTENANCE,
            data=RequestRunMaintenance(
                context_id=run.invocation.context_id,
                run_id=run.invocation.run_id,
                effective_interval_steps=len(normal_steps),
                evidence_steps=tuple(
                    MaintenanceEvidenceStepRef(
                        step_id=step.step_id,
                        step_index=step.seq,
                    )
                    for step in normal_steps
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context:run-continuation"),
                ),
            ),
        ),
        context_id=run.invocation.context_id,
        run_id=run.invocation.run_id,
        attempt=required_attempt(run),
        occurred_at=occurred_at,
    )


__all__ = [
    "MaintenanceContinuationPlanner",
    "ceiling_triggered_maintenance_pending",
    "maintenance_request_continuation",
    "no_maintenance_continuation",
]
