"""Public Events views of a Context: its subscriptions, and what occurred for them."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
)
from perdura.kernel.context.code_run_state import (
    FIRING_CODE_FOLLOWS,
    FIRING_EVENT_FOLLOWS,
)
from perdura.kernel.context.events.firing_rows import last_judged_firing
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.released_commands import last_command_error
from perdura.kernel.context.events.subscription_reads import sound_subscriptions
from perdura.kernel.context.rows import (
    EVENT_OCCURRENCE,
    SUBSCRIPTION,
)
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import MessageId, OccurredAt

# Occurrences read at a time.
_PAGE = 64


def next_agent_timer_fire_at(rows: RowReader) -> OccurredAt | None:
    """The earliest next time of the Context's active Agent timers.

    None when it has none: file and webhook sources, cancelled or exhausted
    timers and runtime instruction watches do not count.
    """

    return min(
        (
            record.due_at
            for record in sound_subscriptions(rows)
            if record.subscription.origin is EventSubscriptionOrigin.AGENT
            and record.due_at is not None
        ),
        default=None,
    )


def pause_error(rows: RowReader, subscription_id: SubscriptionId) -> str | None:
    """How the run that paused this subscription failed."""

    last = last_judged_firing(rows, subscription_id)
    if last is None or not last.progress_limited:
        return last_command_error(rows, subscription_id)
    failed = last.detail.partition(FIRING_CODE_FOLLOWS)[0]
    return failed.partition(FIRING_EVENT_FOLLOWS)[0] or None


def readable_occurrence(
    rows: RowReader, message_id: MessageId
) -> EventOccurrence | StoredRowInvalid:
    """What a fact names, or its damage; a row that is gone reads like a damaged one."""

    try:
        found = rows.get(EVENT_OCCURRENCE, str(message_id))
    except StoredRowInvalid as damage:
        return damage
    return found or StoredRowInvalid(
        kind=EVENT_OCCURRENCE.name,
        key=str(message_id),
        reason="The store holds no such row",
    )


def occurrences(
    rows: RowReader,
    *,
    subscription_id: SubscriptionId | None = None,
    before: MessageId | None = None,
    within: Callable[[OccurredAt], bool] = lambda _at: True,
    limit: int | None = None,
) -> tuple[EventOccurrence | StoredRowInvalid, ...]:
    """What occurred, newest first: for one subscription or for all of them.

    A damaged row is in its place, within a range if the row before it is.
    `before` names the last occurrence of an earlier answer, to go on from.
    """

    if (
        subscription_id is not None
        and rows.number(SUBSCRIPTION, str(subscription_id)) is None
    ):
        # An absent subscription is the caller's error, not an empty result.
        raise KeyError(
            f"Event subscription does not exist; subscription_id={subscription_id!r}"
        )
    place = None
    if before is not None:
        place = rows.number(EVENT_OCCURRENCE, str(before))
        if place is None:
            raise KeyError(f"Event activity does not exist; activity_id={before!r}")
    found: list[EventOccurrence | StoredRowInvalid] = []
    inside = True
    while limit is None or len(found) < limit:
        page = rows.readable(
            EVENT_OCCURRENCE,
            RowPage(
                lookup=None
                if subscription_id is None
                else ("subscription", str(subscription_id)),
                before=place,
                limit=_PAGE if limit is None else min(_PAGE, limit - len(found)),
                newest_first=True,
            ),
        )
        if not page:
            break
        place = page[-1][0]
        for _number, row in page:
            if isinstance(row, EventOccurrence):
                inside = within(row.occurred_at)
            if inside:
                found.append(row)
    return tuple(found)


__all__ = [
    "next_agent_timer_fire_at",
    "occurrences",
    "pause_error",
    "readable_occurrence",
]
