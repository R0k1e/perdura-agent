"""Failed sends no execution has read.

A failed send is its Context's notice, read by the Context's next execution,
which the notice itself admits. While no execution has taken it in, the
failure is the person's to see: the Dashboard lists it among its attention
alerts and the workspace is not reclaimed from under it.

The delivery record keeps both: when the send was abandoned, and whether a
consumer has taken its notice as an input since. A notice that is no input
of the Context is read by nobody, so its failure stays the person's.
"""

from __future__ import annotations

from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DeliveryAbandoned
from perdura.kernel.delivery.models import DeliveryRecord
from perdura.primitive.identities import OccurredAt


def unread_failed_sends(
    state: ContextState,
) -> tuple[tuple[DeliveryRecord, OccurredAt], ...]:
    """Each abandoned send of a workspace or child whose notice no consumer read.

    Paired with when the failure was recorded, oldest first.
    """

    if state.record.layer is AgentRole.PERSONAL:
        return ()
    unread = [
        (record, record.abandoned_at)
        for record in state.delivery.deliveries
        if record.abandoned_at is not None and not record.failure_read
    ]
    return tuple(sorted(unread, key=lambda item: float(item[1])))


def mark_failed_send_notices(state: ContextState) -> ContextState:
    """This state with each claimed failed-send notice marked read on its delivery.

    Only live inputs change, so only they are read.
    """

    delivery = state.delivery
    for entry in state.inbox.entries:
        if entry.name != DELIVERY_ABANDONED or not entry.claimed:
            continue
        notice = DeliveryAbandoned.model_validate(entry.body)
        record = delivery.get(notice.delivery_id)
        if record is None:
            continue
        if not record.failure_read:
            delivery = delivery.with_replaced(
                record.model_copy(update={"failure_read": True})
            )
    if delivery is state.delivery:
        return state
    return state.model_copy(update={"delivery": delivery})


__all__ = ["mark_failed_send_notices", "unread_failed_sends"]
