"""One page of the deliveries across Contexts, from their derived per-Context lists.

Each Context hands over its deliveries already sorted by `(occurred_at, message_id)`
and split into unread and read, so a page is a k-way merge that starts after the
continuation key and stops at the limit. Nothing here reads a Context's history.
"""

from __future__ import annotations

import heapq
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum, unique
from itertools import chain, islice

from perdura.contracts.dashboard.deliveries import (
    DashboardDeliveryPage,
    DashboardDeliveryView,
)
from perdura.kernel.communication.channel_rows import message_row
from perdura.kernel.communication.deliveries import (
    DeliveredMessage,
    DeliveredMessages,
)
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict, Field, ValidationError


@unique
class _Phase(StrEnum):
    UNREAD = "unread"
    READ = "read"


@dataclass(frozen=True)
class DeliverySource:
    """One readable Context and what it has delivered."""

    context_id: ContextId
    deliveries: DeliveredMessages


class _Cursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    phase: _Phase
    occurred_at: float = Field(ge=0, allow_inf_nan=False)
    context_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)


def _encode(phase: _Phase, context_id: ContextId, entry: DeliveredMessage) -> str:
    cursor = _Cursor(
        phase=phase,
        occurred_at=float(entry.occurred_at),
        context_id=str(context_id),
        message_id=str(entry.message_id),
    )
    return urlsafe_b64encode(cursor.model_dump_json().encode()).decode()


def _decode(value: str) -> _Cursor:
    try:
        return _Cursor.model_validate_json(urlsafe_b64decode(value.encode()))
    except (ValueError, Base64Error, ValidationError) as error:
        raise ValueError(
            "Delivery cursor is not a continuation of this read"
        ) from error


def _time(entry: DeliveredMessage) -> float:
    return entry.occurred_at


def _order(entry: DeliveredMessage) -> tuple[float, str]:
    return entry.occurred_at, str(entry.message_id)


def _window(
    entries: Sequence[DeliveredMessage], since: float | None, until: float | None
) -> tuple[int, int]:
    """The slice of ascending entries recorded in `[since, until)`."""

    low = 0 if since is None else bisect_left(entries, since, key=_time)
    high = len(entries) if until is None else bisect_left(entries, until, key=_time)
    return low, max(low, high)


def _after(
    entries: Sequence[DeliveredMessage], context_id: str, cursor: _Cursor | None
) -> int:
    """How many ascending entries sort below the continuation key.

    The global order is `(occurred_at, context_id, message_id)`, so a Context
    before the cursor's keeps entries recorded at the cursor's instant.
    """

    if cursor is None:
        return len(entries)
    if context_id == cursor.context_id:
        return bisect_left(entries, (cursor.occurred_at, cursor.message_id), key=_order)
    if context_id < cursor.context_id:
        return bisect_right(entries, cursor.occurred_at, key=_time)
    return bisect_left(entries, cursor.occurred_at, key=_time)


def _newest_first(
    phase: _Phase,
    context_id: ContextId,
    entries: Sequence[DeliveredMessage],
    low: int,
    high: int,
) -> Iterator[tuple[_Phase, ContextId, DeliveredMessage]]:
    for index in range(high - 1, low - 1, -1):
        yield phase, context_id, entries[index]


def _stream(
    sources: Sequence[DeliverySource],
    phase: _Phase,
    cursor: _Cursor | None,
    since: float | None,
    until: float | None,
) -> Iterator[tuple[_Phase, ContextId, DeliveredMessage]]:
    streams: list[Iterator[tuple[_Phase, ContextId, DeliveredMessage]]] = []
    for source in sources:
        context_id = source.context_id
        entries = (
            source.deliveries.unread
            if phase is _Phase.UNREAD
            else source.deliveries.read
        )
        low, high = (
            (0, len(entries))
            if phase is _Phase.UNREAD
            else _window(entries, since, until)
        )
        start = min(high, _after(entries, str(context_id), cursor))
        streams.append(_newest_first(phase, context_id, entries, low, start))
    return heapq.merge(
        *streams,
        key=lambda item: (item[2].occurred_at, str(item[1]), str(item[2].message_id)),
        reverse=True,
    )


type _Entry = tuple[_Phase, ContextId, DeliveredMessage]


@dataclass(frozen=True)
class DeliveryPage:
    """The deliveries one page shows, before their Messages are read."""

    entries: tuple[_Entry, ...]
    more: bool
    unread_count: int
    period_count: int
    # Whether a Context holds older deliveries than its bounded read examined.
    truncated: bool

    def view(
        self,
        excerpts: Mapping[tuple[ContextId, MessageId], str],
        *,
        unreadable: bool,
        observed_at: OccurredAt,
    ) -> DashboardDeliveryPage:
        return DashboardDeliveryPage(
            observed_at=observed_at,
            items=tuple(
                DashboardDeliveryView(
                    context_id=context_id,
                    channel_id=entry.channel_id,
                    message_id=entry.message_id,
                    occurred_at=entry.occurred_at,
                    excerpt=excerpts[context_id, entry.message_id],
                    unread=phase is _Phase.UNREAD,
                )
                for phase, context_id, entry in self.entries
            ),
            unread_count=self.unread_count,
            period_count=self.period_count,
            incomplete=unreadable or self.truncated,
            next_cursor=_encode(*self.entries[-1]) if self.more else None,
        )


def delivery_page(
    sources: Sequence[DeliverySource],
    *,
    since: float | None,
    until: float | None,
    limit: int,
    cursor: str | None,
) -> DeliveryPage:
    """The next `limit` deliveries after `cursor`: unread first, then the period's."""

    position = None if cursor is None else _decode(cursor)
    unread_stream = (
        iter(())
        if position is not None and position.phase is _Phase.READ
        else _stream(sources, _Phase.UNREAD, position, since, until)
    )
    read_stream = _stream(
        sources,
        _Phase.READ,
        position if position and position.phase is _Phase.READ else None,
        since,
        until,
    )
    taken = tuple(islice(chain(unread_stream, read_stream), limit + 1))
    return DeliveryPage(
        entries=taken[:limit],
        more=len(taken) > limit,
        unread_count=sum(len(source.deliveries.unread) for source in sources),
        period_count=sum(_count(source.deliveries, since, until) for source in sources),
        truncated=any(_truncated(source.deliveries, since) for source in sources),
    )


def delivery_excerpts(
    rows: RowReader, *, identities: tuple[MessageId, ...]
) -> dict[MessageId, str]:
    """The words by which a page names each of these Messages."""

    return {
        identity: message_preview_text(message_row(rows, identity))
        for identity in identities
    }


def _count(
    deliveries: DeliveredMessages, since: float | None, until: float | None
) -> int:
    return sum(
        high - low
        for low, high in (
            _window(deliveries.unread, since, until),
            _window(deliveries.read, since, until),
        )
    )


def _truncated(deliveries: DeliveredMessages, since: float | None) -> bool:
    """Whether the period reaches past the oldest Message the bounded read examined."""

    if not deliveries.truncated:
        return False
    oldest = min(
        (
            entries[0].occurred_at
            for entries in (deliveries.unread, deliveries.read)
            if entries
        ),
        default=None,
    )
    return since is None or oldest is None or since < oldest
