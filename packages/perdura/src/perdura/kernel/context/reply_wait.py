"""Whether an idle Agent waits for nothing but a person's answer.

The one rule every Dashboard surface reads an idle Agent from. An Agent waits
only for a reply when nothing of it runs or is queued, it holds no Event
subscription it registered and no unsettled Operation, it has open work, and
every open WorkItem declares that it waits for a message or card of this
Context that a person answers. An Agent with no open work waits for nothing.
"""

from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.kernel.communication.channel_rows import channel_members
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.events.subscription_reads import sound_subscriptions
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    MESSAGE,
    OPERATION,
    WORK_ITEM,
    active_inference,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkWaitKind
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.endpoint_identity import EndpointKind


def waits_only_for_reply(rows: RowReader) -> bool:
    """Whether the Agent is idle with nothing to await but a person's answer."""

    if active_inference(rows) is not None or any(
        rows.count(kind, lookup, "1")
        for kind, lookup in (
            (CODE_RUN_RECORD, "live"),
            (OPERATION, "open"),
        )
    ):
        return False
    open_items = rows.where(WORK_ITEM, *WORK_ITEM.unfinished)
    return (
        bool(open_items)
        and all(_awaits_a_person(rows, item) for item in open_items)
        and not rests_on_events(rows)
    )


def rests_on_events(rows: RowReader) -> bool:
    """Whether an Event the Agent registered, such as a timer, goes on with its work."""

    return any(
        record.subscription.origin is EventSubscriptionOrigin.AGENT
        for record in sound_subscriptions(rows)
    )


def _awaits_a_person(rows: RowReader, item: WorkItemRecord) -> bool:
    """Whether an open WorkItem declares it waits for a person's answer.

    A card is always answered by a person. A message is when its Channel has
    a member that is not an Agent: the Dashboard, a chat or a mail address.
    """

    wait = item.waiting_for
    if wait is None or wait.kind is not WorkWaitKind.MESSAGE:
        return False
    message = rows.get(MESSAGE, wait.target_id)
    return message is not None and (
        isinstance(message.content, InteractionRequestContent)
        or any(
            member.descriptor.kind is not EndpointKind.CONTEXT
            for member in channel_members(rows, message.channel_id)
        )
    )


__all__ = ["rests_on_events", "waits_only_for_reply"]
