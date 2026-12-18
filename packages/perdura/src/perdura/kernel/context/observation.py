"""Project one authorized canonical snapshot without storing a second view."""

from typing import Protocol

from perdura.abi.context import ResultRef
from perdura.abi.context_observation import (
    ContextReadObservation,
    ContextResultObservation,
    ContextSubscriptionObservation,
    ContextWorkObservation,
)
from perdura.abi.plugin.events import EventSubscriptionOrigin, EventSubscriptionStatus
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.context.events.projections import next_fire_at_for_subscription
from perdura.kernel.context.goal_status import context_goal_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.results import result_from_completion
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.primitive.identities import ContextId, MessageId, OccurredAt


class ContextObservationMessages(Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...


async def context_read_observation(
    state: ContextState, messages: ContextObservationMessages
) -> ContextReadObservation:
    latest_result = None
    heads = tuple((item, item.results[-1]) for item in state.work.items if item.results)
    if current := state.results.current():
        version = current[0]
        completion = state.results.latest_completion(version.ref.result_id)
        latest_result = ContextResultObservation(
            ref=version.ref,
            at=version.occurred_at,
            title=(completion.title if completion else None) or version.ref.name,
            resources=(
                ResourceAttachment(
                    resource_id=version.file.resource.resource_id, name=version.ref.name
                ),
            ),
        )
    elif heads:
        item, head = max(heads, key=lambda entry: entry[1].completed_at)
        positioned = await messages.get_message(
            state.record.context_id, head.message_id
        )
        if positioned is None:
            raise ValueError("Latest result completion Message is absent")
        _, _, message = positioned
        version = result_from_completion(
            message, work_item_id=item.work_item_id, head=head
        )
        latest_result = ContextResultObservation(
            ref=ResultRef(
                context_id=state.record.context_id,
                work_item_id=item.work_item_id,
                version=head.version,
            ),
            at=message.meta.at,
            title=version.title,
            resources=version.resources,
        )
    return ContextReadObservation(
        context_id=state.record.context_id,
        parent_context_id=state.record.parent_context_id,
        goal=state.record.goal,
        lifecycle=state.record.lifecycle,
        revision=state.record.revision,
        position=state.log_position,
        goal_status=context_goal_status(state),
        control_revision=state.record.control_revision,
        paused=state.record.paused,
        plan=tuple(
            ContextWorkObservation(
                work_item_id=item.work_item_id,
                goal=item.goal,
                done_when=item.done_when or (),
                phase=item.phase.value,
                references=tuple(ref.message_id for ref in item.refs),
            )
            for item in state.work.items
        ),
        active_subscriptions=active_agent_subscriptions(state),
        latest_result=latest_result,
    )


def active_agent_subscriptions(
    state: ContextState,
) -> tuple[ContextSubscriptionObservation, ...]:
    """Observe active Agent subscriptions from canonical state and schedules."""
    return tuple(
        ContextSubscriptionObservation(
            subscription_id=record.subscription.subscription_id,
            source=record.subscription.source,
            action=record.subscription.action,
            notify=record.subscription.notify,
            origin=record.subscription.origin,
            fire_count=record.fire_count,
            name=record.subscription.name,
            next_fire_at=OccurredAt(instant)
            if (
                instant := next_fire_at_for_subscription(
                    record.subscription.subscription_id, state.schedules
                )
            )
            is not None
            else None,
        )
        for record in state.events.subscriptions
        if record.status is EventSubscriptionStatus.ACTIVE
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
    )
