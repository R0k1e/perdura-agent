"""Failed sends no execution has read.

A failed send is its Context's notice, read by the Context's next execution,
which the notice itself admits. While no live execution holds it to read, the
failure is the person's to see: the Dashboard lists it among its attention
alerts and the workspace is not reclaimed from under it.
"""

from __future__ import annotations

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DeliveryAbandoned
from perdura.kernel.delivery.models import DeliveryRecord
from perdura.kernel.inbox.inputs import conversation_input
from perdura.kernel.legacy.runs import run_by_id, run_position
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import OccurredAt


def unread_failed_sends(
    state: ContextState,
) -> tuple[tuple[DeliveryRecord, OccurredAt], ...]:
    """Each abandoned send of a workspace or child whose notice no Run will read.

    A notice delivered to a Run that has not ended is that Run's to read; a
    notice a native Context received as an input is read once it is claimed.

    Paired with when the failure was recorded, oldest first.
    """

    record = state.record
    if record.layer is AgentRole.PERSONAL:
        return ()
    unread: list[tuple[DeliveryRecord, OccurredAt]] = []
    for frame in state.inbox.frames_named(DELIVERY_ABANDONED):
        deliveries = state.inbox.deliveries_of_message(frame.message_id)
        if deliveries:
            if any(
                item.phase is RunInboxDeliveryPhase.CONSUMED
                or (
                    run_position(state, item.run_id) is not None
                    and run_by_id(state, item.run_id).phase not in SETTLED_RUN_PHASES
                )
                for item in deliveries
            ):
                continue
        else:
            # A native Context reads the notice as an Inbox input: it is read
            # once a consumer claimed that input.
            notice_input = conversation_input(state, frame.message_id)
            if notice_input is not None and notice_input.claimed:
                continue
        notice = DeliveryAbandoned.model_validate(frame.payload)
        delivery = state.delivery.get(notice.delivery_id)
        if delivery is not None:
            unread.append((delivery, frame.meta.at))
    return tuple(unread)


__all__ = ["unread_failed_sends"]
