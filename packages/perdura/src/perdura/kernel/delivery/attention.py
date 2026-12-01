"""Failed sends of a settled goal that no execution has read.

A failed send is its Context's notice, read by the Context's next execution.
Once a goal other than Personal's has settled, no runtime notice wakes it
(`resolve_run_delivery`), so such a notice waits for the next execution a
message or goal revision admits. Until one reads it, the failure is the
person's to see: the Dashboard lists it among its attention alerts and the
workspace is not reclaimed from under it.
"""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DeliveryAbandoned
from perdura.kernel.delivery.models import DeliveryRecord
from perdura.primitive.identities import OccurredAt


def unread_failed_sends(
    state: ContextState,
) -> tuple[tuple[DeliveryRecord, OccurredAt], ...]:
    """Each abandoned send of a settled goal whose notice no Step has read.

    Paired with when the failure was recorded, oldest first.
    """

    record = state.record
    if record.goal_outcome is None or record.layer is AgentRole.PERSONAL:
        return ()
    unread: list[tuple[DeliveryRecord, OccurredAt]] = []
    for frame in state.inbox.frames_named(DELIVERY_ABANDONED):
        deliveries = state.inbox.deliveries_of_message(frame.message_id)
        if not deliveries or any(
            item.phase is RunInboxDeliveryPhase.CONSUMED for item in deliveries
        ):
            continue
        notice = DeliveryAbandoned.model_validate(frame.payload)
        delivery = state.delivery.get(notice.delivery_id)
        if delivery is not None:
            unread.append((delivery, frame.meta.at))
    return tuple(unread)


__all__ = ["unread_failed_sends"]
