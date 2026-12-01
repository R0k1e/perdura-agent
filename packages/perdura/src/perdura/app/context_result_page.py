"""One page of result heads across Contexts, filtered, searched and ordered by last update.

Every readable Context hands over its latest result heads from the same cached rows
the attention read uses. A page orders them by `(committed_at, context_id, result_id)`
newest first, applies the filters, and starts after the continuation key.

By default a page leaves out the results of a workspace a person archived. A
workspace Perdura reclaimed is closed too, but a message reopens it, so its
results stay listed; `include_archived` lists both.
"""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from collections.abc import Sequence
from dataclasses import dataclass
from heapq import nlargest

from perdura.abi.context import ContextLifecycle
from perdura.abi.tool.availability import AgentRole
from perdura.contracts.dashboard.contexts import (
    DashboardContextDirectoryItemView,
    DashboardContextResultView,
)
from perdura.contracts.dashboard.result_page import DashboardResultPage
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import BaseModel, ConfigDict, Field, ValidationError


@dataclass(frozen=True)
class ResultSource:
    """One readable Context and the latest result heads it holds."""

    item: DashboardContextDirectoryItemView
    heads: tuple[DashboardContextResultView, ...]
    # Perdura reclaimed this closed workspace; a message reopens it.
    reclaimed: bool = False


class _Cursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    committed_at: float = Field(ge=0, allow_inf_nan=False)
    context_id: str = Field(min_length=1)
    result_id: str = Field(min_length=1)


def _key(head: DashboardContextResultView) -> tuple[float, str, str]:
    return float(head.committed_at), str(head.context_id), str(head.result_id)


def _encode(head: DashboardContextResultView) -> str:
    committed_at, context_id, result_id = _key(head)
    cursor = _Cursor(
        committed_at=committed_at, context_id=context_id, result_id=result_id
    )
    return urlsafe_b64encode(cursor.model_dump_json().encode()).decode()


def _decode(value: str) -> tuple[float, str, str]:
    try:
        cursor = _Cursor.model_validate_json(urlsafe_b64decode(value.encode()))
    except (ValueError, Base64Error, ValidationError) as error:
        raise ValueError("Result cursor is not a continuation of this read") from error
    return cursor.committed_at, cursor.context_id, cursor.result_id


def _matches(
    head: DashboardContextResultView, source_title: str | None, needle: str
) -> bool:
    return (
        needle in head.title.casefold()
        or any(needle in resource.name.casefold() for resource in head.resources)
        or (source_title is not None and needle in source_title.casefold())
    )


def _archived_by_person(
    source: ResultSource, sources: dict[ContextId, ResultSource]
) -> bool:
    """Whether a person archived the workspace this source belongs to.

    A Context outside every workspace answers for itself.
    """

    owner: ResultSource | None = source
    while owner is not None and owner.item.layer is not AgentRole.WORKSPACE:
        parent = owner.item.parent_context_id
        owner = None if parent is None else sources.get(parent)
    deciding = source if owner is None else owner
    return deciding.item.lifecycle is ContextLifecycle.CLOSED and not deciding.reclaimed


def read_result_page(
    sources: Sequence[ResultSource],
    *,
    unreadable: int,
    observed_at: OccurredAt,
    query: str | None,
    context_id: ContextId | None,
    include_archived: bool,
    limit: int,
    cursor: str | None,
) -> DashboardResultPage:
    """The next `limit` heads after `cursor` among those the filters keep."""

    needle = (query or "").strip().casefold()
    kept: list[DashboardContextResultView] = []
    by_id = {source.item.context_id: source for source in sources}
    for source in sources:
        if context_id is not None and source.item.context_id != context_id:
            continue
        if (
            not include_archived
            and context_id is None
            and _archived_by_person(source, by_id)
        ):
            continue
        kept.extend(
            head
            for head in source.heads
            if not needle or _matches(head, source.item.title, needle)
        )
    after = None if cursor is None else _decode(cursor)
    eligible = (head for head in kept if after is None or _key(head) < after)
    ordered = nlargest(limit + 1, eligible, key=_key)
    page, more = ordered[:limit], len(ordered) > limit
    return DashboardResultPage(
        observed_at=observed_at,
        items=tuple(page),
        total_count=len(kept),
        unavailable_count=unreadable,
        next_cursor=_encode(page[-1]) if more else None,
    )
