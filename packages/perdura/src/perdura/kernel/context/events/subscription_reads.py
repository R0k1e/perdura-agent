"""Subscriptions that read, and those whose own row is stored damaged.

A damaged one fires nothing, and only the lookups beside its row still tell of
it. A reader of several goes on with the others; its Agent is told of it once.
"""

from __future__ import annotations

from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.source_failure import SourceKind
from perdura.kernel.context.rows import SUBSCRIPTION, UNAVAILABLE_SOURCE
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader

LIVE_SUBSCRIPTIONS = RowPage(lookup=SUBSCRIPTION.unfinished)
PAUSED_SUBSCRIPTIONS = RowPage(lookup=("paused", "1"))


def sound_subscriptions(
    rows: RowReader, page: RowPage = LIVE_SUBSCRIPTIONS
) -> tuple[EventSubscriptionRecord, ...]:
    """The subscriptions that read; without a page those that still fire."""

    return tuple(
        record
        for _number, record in rows.readable(SUBSCRIPTION, page)
        if isinstance(record, EventSubscriptionRecord)
    )


def unavailable_file_events(rows: RowReader) -> frozenset[str]:
    """The file subscriptions told to be unavailable, "" when it is all of them."""

    return frozenset(
        row.name
        for row in rows.all(UNAVAILABLE_SOURCE)
        if row.kind is SourceKind.FILE_EVENTS
    )


def damaged_subscriptions(
    rows: RowReader, *pages: RowPage
) -> tuple[StoredRowInvalid, ...]:
    """The damage of each subscription that does not read, all of them or these."""

    return tuple(
        record
        for page in pages or (RowPage(),)
        for _number, record in rows.readable(SUBSCRIPTION, page)
        if isinstance(record, StoredRowInvalid)
    )


def stopped_by_damage(rows: RowReader) -> tuple[StoredRowInvalid, ...]:
    """The damaged ones that had not ended: their Agent still counts on them."""

    return damaged_subscriptions(rows, LIVE_SUBSCRIPTIONS, PAUSED_SUBSCRIPTIONS)


def readable_subscription(
    rows: RowReader, subscription_id: SubscriptionId | str
) -> EventSubscriptionRecord | StoredRowInvalid | None:
    try:
        return rows.get(SUBSCRIPTION, str(subscription_id))
    except StoredRowInvalid as damage:
        return damage


def sound_subscription(
    rows: RowReader, subscription_id: SubscriptionId | str
) -> EventSubscriptionRecord | None:
    """This subscription; None also for a damaged one, which its lists name."""

    found = readable_subscription(rows, subscription_id)
    return None if isinstance(found, StoredRowInvalid) else found


__all__ = [
    "LIVE_SUBSCRIPTIONS",
    "PAUSED_SUBSCRIPTIONS",
    "damaged_subscriptions",
    "readable_subscription",
    "sound_subscription",
    "sound_subscriptions",
    "stopped_by_damage",
    "unavailable_file_events",
]
