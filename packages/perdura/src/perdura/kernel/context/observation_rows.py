"""What an Agent is shown of a Context it may read, asked of its rows.

A result recorded before files had versions names its files only in the Message
that completed the work. So the question answers all but that one, and
`with_recorded_result` reads the Message when there is no newer result.
"""

from __future__ import annotations

from typing import NamedTuple, Protocol

from perdura.abi.context import ResultRef
from perdura.abi.context_observation import (
    ContextReadObservation,
    ContextResultObservation,
    ContextSubscriptionObservation,
    ContextWorkObservation,
    UnreadableSubscription,
)
from perdura.abi.plugin.events import EventSubscriptionOrigin, SubscriptionId
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.registration import readable_action
from perdura.kernel.context.events.subscription_reads import (
    LIVE_SUBSCRIPTIONS,
    sound_subscriptions,
    stopped_by_damage,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import WORK_ITEM
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.context.work.result_rows import current_results
from perdura.kernel.context.work.results import result_from_completion
from perdura.kernel.messaging.message_log import PositionedMessage, StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    WorkItemId,
)


class ContextObservationMessages(Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...


class ObservedContext(NamedTuple):
    observation: ContextReadObservation
    # The newest result whose files only its Message names, if none is newer in form.
    recorded: tuple[WorkItemId, WorkResultHead] | None


def context_read_observation(rows: ContextRows) -> ObservedContext:
    """The Context at one position, and the old result still to be read."""

    context = rows.context
    latest = _latest_result(rows)
    recorded = (
        None
        if latest is not None
        else max(
            (
                (item.work_item_id, item.results[-1])
                for item in rows.where(WORK_ITEM, "result", "1")
            ),
            key=lambda found: found[1].completed_at,
            default=None,
        )
    )
    return ObservedContext(
        ContextReadObservation(
            context_id=context.context_id,
            parent_context_id=context.parent_context_id,
            instructions=context.instructions,
            lifecycle=context.lifecycle,
            revision=context.revision,
            position=rows.position,
            control_revision=context.control_revision,
            paused=context.paused,
            plan=tuple(
                ContextWorkObservation(
                    work_item_id=item.work_item_id,
                    goal=item.goal,
                    done_when=item.done_when or (),
                    phase=item.phase.value,
                    references=tuple(ref.message_id for ref in item.refs),
                )
                for item in rows.all(WORK_ITEM)
            ),
            active_subscriptions=active_agent_subscriptions(rows),
            unreadable_subscriptions=tuple(
                UnreadableSubscription(
                    subscription_id=SubscriptionId(damage.key), unreadable=str(damage)
                )
                for damage in stopped_by_damage(rows)
            )
            or None,
            latest_result=latest,
        ),
        recorded,
    )


async def with_recorded_result(
    observed: ObservedContext, messages: ContextObservationMessages
) -> ContextReadObservation:
    """The whole observation, with the result only its Message tells."""

    observation, recorded = observed
    if recorded is None:
        return observation
    work_item_id, head = recorded
    found = await messages.get_message(observation.context_id, head.message_id)
    if found is None:
        raise ValueError("Latest result completion Message is absent")
    message = found[2]
    version = result_from_completion(message, work_item_id=work_item_id, head=head)
    return observation.model_copy(
        update={
            "latest_result": ContextResultObservation(
                ref=ResultRef(
                    context_id=observation.context_id,
                    work_item_id=work_item_id,
                    version=head.version,
                ),
                at=message.meta.at,
                title=version.title,
                resources=version.resources,
            )
        }
    )


def _latest_result(rows: RowReader) -> ContextResultObservation | None:
    for row in current_results(rows, limit=1):
        version = row.version
        return ContextResultObservation(
            ref=version.ref,
            at=version.occurred_at,
            title=row.attribution.title or version.ref.name,
            resources=(
                ResourceAttachment(
                    resource_id=version.file.resource.resource_id, name=version.ref.name
                ),
            ),
        )
    return None


def active_agent_subscriptions(
    rows: RowReader,
) -> tuple[ContextSubscriptionObservation, ...]:
    """The Agent's own subscriptions that still fire, with their next time."""

    return tuple(shown for _record, shown in agent_subscriptions(rows))


def agent_subscriptions(
    rows: RowReader, page: RowPage = LIVE_SUBSCRIPTIONS
) -> tuple[tuple[EventSubscriptionRecord, ContextSubscriptionObservation], ...]:
    """The Agent's own subscriptions of a lookup that read, as it is shown them."""

    observed = []
    for record in sound_subscriptions(rows, page):
        subscription = record.subscription
        if subscription.origin is not EventSubscriptionOrigin.AGENT:
            continue
        action = readable_action(rows, subscription.action)
        damaged = isinstance(action, StoredRowInvalid)
        shown = ContextSubscriptionObservation(
            subscription_id=subscription.subscription_id,
            source=subscription.source,
            action=None if damaged else action,
            unreadable=str(action) if damaged else None,
            notify=subscription.notify,
            origin=subscription.origin,
            fire_count=record.fire_count,
            name=subscription.name,
            next_fire_at=record.waits_until,
        )
        observed.append((record, shown))
    return tuple(observed)


__all__ = [
    "ContextObservationMessages",
    "ObservedContext",
    "active_agent_subscriptions",
    "agent_subscriptions",
    "context_read_observation",
    "with_recorded_result",
]
