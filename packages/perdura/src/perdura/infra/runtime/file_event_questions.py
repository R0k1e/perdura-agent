"""Which files a Context's active subscriptions watch, asked of its rows."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.events import (
    RUNTIME_INSTRUCTION_WATCH_ID_PREFIX,
    EventSubscriptionOrigin,
    FileEventSource,
    FileEventValue,
    SubscriptionId,
    WebhookEventSource,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    EventSubscriptionStatus,
)
from perdura.kernel.context.events.occurrences import EventOccurrence, file_lookup
from perdura.kernel.context.events.subscription_reads import (
    LIVE_SUBSCRIPTIONS,
    sound_subscription,
    sound_subscriptions,
    unavailable_file_events,
)
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows, StandingQuestion
from perdura.kernel.context.rows import (
    CODE_RUN_SETTLEMENT,
    EVENT_OCCURRENCE,
    INFERENCE,
    SUBSCRIPTION,
)
from perdura.kernel.messaging.rows import RowKind, RowPage, RowReader
from pydantic import BaseModel

RootKey = tuple[DataPlaneContentRoot, str | None]


@dataclass(frozen=True)
class FileEvents:
    """The active file subscriptions of one Context, in the order of registering."""

    now: ContextNow
    active: tuple[EventSubscriptionRecord, ...]
    # The place of each in the order of every subscription, ended ones included,
    # and the last place taken: a later place was registered after this answer.
    places: Mapping[SubscriptionId, int] = field(compare=False)
    last_place: int
    # Changes whenever a CodeRun settles.
    last_settled: int
    # The watches the Context was told are unavailable, "" for all of them.
    told_unavailable: frozenset[str]


@dataclass(frozen=True)
class ActiveWatch:
    """One watch that may be observed now, with the flags it observes under."""

    record: EventSubscriptionRecord
    flags: RequestFlags


def watched_root(record: EventSubscriptionRecord) -> RootKey | None:
    """The root key of an active file subscription, or `None` for any other."""

    source = record.subscription.source
    if record.status.value != "active" or not isinstance(source, FileEventSource):
        return None
    # Runtime-generated instruction watches survive as historical records only.
    # An Agent may still explicitly subscribe to the same path.
    if record.subscription.origin is EventSubscriptionOrigin.RUNTIME and str(
        record.subscription.subscription_id
    ).startswith(RUNTIME_INSTRUCTION_WATCH_ID_PREFIX):
        return None
    return (source.root, source.directory)


def file_events(rows: ContextRows) -> FileEvents:
    placed = tuple(
        (place, record)
        for place, record in rows.readable(SUBSCRIPTION, LIVE_SUBSCRIPTIONS)
        if isinstance(record, EventSubscriptionRecord)
        and watched_root(record) is not None
    )
    return FileEvents(
        now=context_now(rows),
        active=tuple(record for _, record in placed),
        places={record.subscription.subscription_id: place for place, record in placed},
        last_place=_last_place(rows, SUBSCRIPTION),
        last_settled=_last_place(rows, CODE_RUN_SETTLEMENT),
        told_unavailable=unavailable_file_events(rows),
    )


def last_told(
    rows: ContextRows, *, subscription_id: SubscriptionId, paths: tuple[str, ...]
) -> dict[str, int]:
    """When a subscription last told of each path, in nanoseconds, if it did."""

    told: dict[str, int] = {}
    for path in paths:
        lookup = ("file", file_lookup(subscription_id, path))
        page = rows.readable(
            EVENT_OCCURRENCE, RowPage(lookup=lookup, limit=1, newest_first=True)
        )
        for _number, occurrence in page:
            # Of a damaged one nothing is known: the file is told of once more.
            if isinstance(occurrence, EventOccurrence) and isinstance(
                occurrence.source, FileEventValue
            ):
                told[path] = int(float(occurrence.source.occurred_at) * 1_000_000_000)
    return told


def active_watches(
    rows: ContextRows, records: tuple[EventSubscriptionRecord, ...]
) -> tuple[ContextNow, tuple[ActiveWatch, ...]]:
    """Those of these watches that are still active as they were registered."""

    now = context_now(rows)
    active: list[ActiveWatch] = []
    for record in records:
        held = sound_subscription(rows, record.subscription.subscription_id)
        if (
            held is not None
            and held.status is EventSubscriptionStatus.ACTIVE
            and held.subscription.owner_context_id == now.record.context_id
            and held.subscription == record.subscription
            and record.subscription.filesystem_source is not None
        ):
            active.append(ActiveWatch(record, _watch_flags(rows, record)))
    return now, tuple(active)


@StandingQuestion
def webhook_subscriptions(rows: RowReader) -> frozenset[tuple[str, SubscriptionId]]:
    """Each active webhook subscription, beside the endpoint it listens to."""

    return frozenset(
        (source.endpoint_id, record.subscription.subscription_id)
        for record in sound_subscriptions(rows)
        if isinstance(source := record.subscription.source, WebhookEventSource)
    )


def _watch_flags(rows: RowReader, record: EventSubscriptionRecord) -> RequestFlags:
    """The flags a watch recorded, else those of the released Run that asked."""

    recorded = record.subscription.request_flags
    if recorded is not None:
        return recorded
    run_id = record.subscription.registered_by_run_id
    asked = () if run_id is None else rows.where(INFERENCE, "legacy_run", str(run_id))
    return asked[-1].request_flags if asked else RequestFlags()


def _last_place[RowT: BaseModel](rows: RowReader, kind: RowKind[RowT]) -> int:
    """The place of the newest row, which a damaged one keeps too."""

    newest = rows.readable(kind, RowPage(limit=1, newest_first=True))
    return next((place for place, _ in newest), 0)


__all__ = [
    "ActiveWatch",
    "FileEvents",
    "RootKey",
    "active_watches",
    "file_events",
    "last_told",
    "watched_root",
    "webhook_subscriptions",
]
