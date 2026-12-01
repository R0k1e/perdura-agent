"""One traced answer to whether a waiting Run will receive a wake."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.syscall import (
    OperationPhase,
)
from perdura.abi.notice.message_visibility import WakeNever
from perdura.abi.plugin.events import (
    EventSourceKind,
    EventSubscriptionStatus,
    MsgActionSpec,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.attention_queries import pending_owned_interaction
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.execution_input import pending_context_event_origins
from perdura.kernel.context.scheduling.models import (
    SuspendDeadlineTarget,
)
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.operation.handle_terminal_command import handle_public_identity
from perdura.kernel.run.commands import RecordStepExit, RunWait
from perdura.kernel.run.inbox_lane import (
    PendingLaneClassifier,
    next_step_wake_message_ids,
)
from perdura.kernel.run.inbox_projection import deliverable_pending
from perdura.primitive.identities import RunId

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


def operation_results_wake(definitions: EffectiveMessageDefinitionRegistry) -> bool:
    """Whether an Operation's readiness can wake its Task in this run.

    Read from the run's resolved `handle.ready` wake, so an unsettled
    Operation is counted as a waker exactly when its readiness would wake. A
    registry that presents no readiness declares no withdrawal either.
    """

    return not definitions.has_presentation(HANDLE_READY) or not isinstance(
        definitions.resolve_visibility(HANDLE_READY).wake, WakeNever
    )


def holds_a_declared_waker(
    state: ContextState,
    run_id: RunId,
    *,
    pending_lane: PendingLaneClassifier,
    operation_results_wake: bool,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Read pending event origins, deliveries, waits, timers and Operations."""
    run = state.run(run_id)

    def eligible_interaction(content: InteractionRequestContent) -> bool:
        if content.run_id is None or state.run_position(content.run_id) is None:
            return False
        if not isinstance(content.request, ApprovalRequest):
            return True
        return (
            state.record.goal_outcome is None
            and run.permission_goal_epoch == state.record.permission_goal_epoch
            and content.request.goal_epoch == state.record.permission_goal_epoch
        )

    if (
        pending_owned_interaction(
            state.communication,
            state.record.context_id,
            None,
            eligible=eligible_interaction,
        )
        is not None
    ):
        return True
    if pending_context_event_origins(state, definitions):
        return True
    if next_step_wake_message_ids(state, run, pending_lane, definitions):
        return True
    if any(
        item.active_wait is not None
        for item in state.work.open_items(state.record.context_id)
    ):
        return True
    for schedule in state.schedules.pending():
        if (
            isinstance(schedule.target, SuspendDeadlineTarget)
            and schedule.target.run_id == run_id
        ):
            return True
    for record in state.events.subscriptions:
        subscription = record.subscription
        if (
            record.status is EventSubscriptionStatus.ACTIVE
            and subscription.source.kind is EventSourceKind.TIMER
            and isinstance(subscription.action, MsgActionSpec)
        ):
            return True
    if not operation_results_wake:
        return False
    for operation in state.operations.operations:
        if operation.phase is OperationPhase.SETTLED:
            continue
        if handle_public_identity(operation) is not None:
            return True
    return False


def parks_until_a_deadline(command: RecordStepExit) -> bool:
    """Whether this exit parks under a timed suspend, which its deadline wakes."""

    transition = command.transition
    return (
        isinstance(transition, RunWait)
        and transition.reason is not None
        and transition.reason.timeout_seconds is not None
    )


def unread_at_park(
    command: RecordStepExit,
    state: ContextState,
    *,
    pending_lane: PendingLaneClassifier,
    operation_results_wake: bool,
    definitions: EffectiveMessageDefinitionRegistry,
) -> int:
    if not isinstance(command.transition, RunWait):
        return 0
    if parks_until_a_deadline(command):
        return 0
    if holds_a_declared_waker(
        state,
        command.run_id,
        pending_lane=pending_lane,
        operation_results_wake=operation_results_wake,
        definitions=definitions,
    ):
        return 0
    mode = state.step(command.step_id).mode
    return sum(
        1
        for delivery in deliverable_pending(state, state.run(command.run_id))
        if context_input_wakes(
            state, delivery.message_id, definitions, run_id=delivery.run_id
        )
        and pending_lane(state, command.run_id, delivery.message_id) is mode
    )
