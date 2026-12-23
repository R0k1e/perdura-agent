"""Event subscriptions, their pending firings and timers."""

from __future__ import annotations

from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.pending_firings import PendingEventFiring
from perdura.kernel.context.scheduling.models import ScheduleRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import actor_state_record_key
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import ActorStatePartitionProjection

CONTEXT_EVENT_SUBSCRIPTION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_EVENT_SUBSCRIPTION,
    EventSubscriptionRecord,
    lambda item: actor_state_record_key(str(item.subscription.subscription_id)),
)

CONTEXT_PENDING_EVENT_FIRING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PENDING_EVENT_FIRING,
    PendingEventFiring,
    lambda item: actor_state_record_key(str(item.message_id)),
)

CONTEXT_SCHEDULE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SCHEDULE,
    ScheduleRecord,
    lambda item: actor_state_record_key(str(item.schedule_id)),
)


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    CONTEXT_EVENT_SUBSCRIPTION,
    CONTEXT_PENDING_EVENT_FIRING,
    CONTEXT_SCHEDULE,
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_EVENT_SUBSCRIPTION.partition,
        read_segments=lambda state: (
            CONTEXT_EVENT_SUBSCRIPTION.segment(state.events.subscriptions),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_PENDING_EVENT_FIRING.partition,
        read_segments=lambda state: (
            CONTEXT_PENDING_EVENT_FIRING.segment(state.pending_event_firings),
        ),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_SCHEDULE.partition,
        read_segments=lambda state: (
            CONTEXT_SCHEDULE.segment(state.schedules.schedules),
        ),
    ),
)
