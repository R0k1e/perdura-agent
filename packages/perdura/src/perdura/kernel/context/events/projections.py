"""Public Events views of a Context: its subscriptions, and what occurred for them."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
)
from perdura.kernel.context.code_run_state import (
    FIRING_CODE_FOLLOWS,
    FIRING_EVENT_FOLLOWS,
    CodeRunId,
)
from perdura.kernel.context.events.firing_rows import last_judged_firing
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.registration import readable_action
from perdura.kernel.context.events.released_commands import (
    RELEASED_COMMAND_FUNCTION,
    last_command_error,
)
from perdura.kernel.context.events.subscription_reads import (
    sound_subscription,
    sound_subscriptions,
)
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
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


def subscription_ended_by(
    rows: RowReader, code_run_id: CodeRunId
) -> SubscriptionId | None:
    """The subscription whose last firing this CodeRun is of, if it is of one.

    An occurrence or a subscription that is stored damaged says nothing here.
    """

    found = rows.readable(
        EVENT_OCCURRENCE, RowPage(lookup=("code_run", str(code_run_id)))
    )
    if not found or isinstance(found[0][1], StoredRowInvalid):
        return None
    occurrence = found[0][1]
    record = sound_subscription(rows, occurrence.subscription_id)
    if record is None or not _is_last_firing(rows, occurrence, record):
        return None
    return occurrence.subscription_id


def firing_notify(
    rows: RowReader, occurrence: EventOccurrence, record: EventSubscriptionRecord
) -> CodeRunNotify:
    """Which ends of this firing's code wake the model.

    The function of a released command tells its last end whatever it is, as the
    release did. An Agent that subscribed a function chose its `notify`.
    """

    chosen = record.subscription.notify
    if (
        chosen is not CodeRunNotify.ON_FAILURE
        or occurrence.action is None
        or not _is_last_firing(rows, occurrence, record)
    ):
        return chosen
    action = readable_action(rows, occurrence.action)
    return (
        CodeRunNotify.ALWAYS
        if isinstance(action, EventFunctionAction)
        and action.name.startswith(RELEASED_COMMAND_FUNCTION)
        else chosen
    )


def _is_last_firing(
    rows: RowReader, occurrence: EventOccurrence, record: EventSubscriptionRecord
) -> bool:
    """Whether its subscription fires no more and nothing that runs came after."""

    if not record.used_up:
        return False
    subscription_id = str(occurrence.subscription_id)
    before = None
    while page := rows.readable(
        EVENT_OCCURRENCE,
        RowPage(
            lookup=("subscription", subscription_id),
            before=before,
            limit=_PAGE,
            newest_first=True,
        ),
    ):
        before = page[-1][0]
        for _, firing in page:
            if isinstance(firing, StoredRowInvalid):
                return False
            if firing.message_id == occurrence.message_id:
                return True
            if (
                firing.waits
                or firing.command_selected
                or rows.get(CODE_RUN_RECORD, str(firing.code_run_id)) is not None
            ):
                return False
    return False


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
    "firing_notify",
    "next_agent_timer_fire_at",
    "occurrences",
    "pause_error",
    "readable_occurrence",
    "subscription_ended_by",
]
