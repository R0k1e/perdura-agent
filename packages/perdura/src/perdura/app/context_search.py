"""Search canonical retained Context records without a second index."""

from __future__ import annotations

from functools import partial
from typing import NamedTuple

from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.search_plane import (
    OBSERVATION_EXCERPT_RADIUS,
    OBSERVATION_MAX_EXCERPTS_PER_STEP,
    SearchPlane,
)
from perdura.app.archived_code_runs import archived_text
from perdura.app.context_history_records import (
    EndedCodeRun,
    UnreadableCodeRun,
    code_run_history_item,
    ended_or_unreadable,
)
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.context_tail import settlement_text
from perdura.kernel.context.message_entry import said_parts
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, MESSAGE
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import ContextId
from pydantic import TypeAdapter

_JSON_VALUE = TypeAdapter(JsonValue)


# How many rows one step of a search reads.
_PAGE = 100


class _EndedPage(NamedTuple):
    ended: tuple[EndedCodeRun | UnreadableCodeRun, ...]
    # Where to go on, None after the last row.
    after: int | None


def _ended_page(rows: ContextRows, after: int | None) -> _EndedPage:
    """CodeRuns that ended, in the order they were submitted."""

    page = rows.readable(CODE_RUN_RECORD, RowPage(after=after, limit=_PAGE))
    found = (
        UnreadableCodeRun(CodeRunId(record.key), record)
        if isinstance(record, StoredRowInvalid)
        else ended_or_unreadable(rows, record.code_run_id)
        for _number, record in page
    )
    return _EndedPage(
        tuple(ended for ended in found if ended is not None),
        page[-1][0] if len(page) == _PAGE else None,
    )


def _matching_messages(
    rows: ContextRows, *, needle: str, limit: int | None
) -> list[JsonValue]:
    """The Messages whose text, as the model reads it, holds the query."""

    context = rows.context
    items: list[JsonValue] = []
    after: int | None = None
    while page := rows.page(MESSAGE, RowPage(after=after, limit=_PAGE)):
        after = page[-1][0]
        for _number, posted in page:
            if needle not in "".join(said_parts(context, posted)).casefold():
                continue
            items.append(
                {
                    "context_id": str(context.context_id),
                    "message_id": str(posted.message_id),
                    "message": _JSON_VALUE.validate_python(
                        posted.model_dump(mode="json")
                    ),
                }
            )
            if limit is not None and len(items) >= limit:
                return items
    return items


class ContextHistorySearch:
    """Searches one Context the caller was admitted to."""

    def __init__(self, reads: ContextReads) -> None:
        self._reads = reads

    async def search(
        self,
        *,
        context_id: ContextId,
        query: str,
        plane: SearchPlane,
        limit: int | None,
    ) -> JsonObject:
        if not query.strip() or (limit is not None and limit < 1):
            raise ValueError("Search requires a query and a positive optional limit")
        needle = query.casefold()
        items = (
            await self._reads.read(
                context_id, partial(_matching_messages, needle=needle, limit=limit)
            )
            if plane is SearchPlane.MESSAGES
            else await self._matching_code_runs(
                context_id, plane=plane, needle=needle, limit=limit
            )
        )
        return {
            "query": query,
            "plane": plane.value,
            "n": len(items),
            "steps": [
                item["step"]
                for item in items
                if isinstance(item, dict) and "step" in item
            ],
            "items": items,
        }

    async def _matching_code_runs(
        self,
        context_id: ContextId,
        *,
        plane: SearchPlane,
        needle: str,
        limit: int | None,
    ) -> list[JsonValue]:
        items: list[JsonValue] = []
        after: int | None = None
        # What does not read is told beside the matches and is none of them.
        matches = 0
        while True:
            ended, after = await self._reads.read(
                context_id, partial(_ended_page, after=after)
            )
            for code_run in ended:
                if isinstance(code_run, UnreadableCodeRun):
                    items.append({"context_id": str(context_id), **code_run.item()})
                    continue
                item = await self._code_run_item(
                    context_id, code_run, plane=plane, needle=needle
                )
                if item is None:
                    continue
                items.append(item)
                matches += "unreadable" not in item
                if limit is not None and matches >= limit:
                    return items
            if after is None:
                return items

    async def _code_run_item(
        self,
        context_id: ContextId,
        ended: EndedCodeRun,
        *,
        plane: SearchPlane,
        needle: str,
    ) -> JsonObject | None:
        if ended.archived is not None:
            return _archived_item(context_id, ended, plane=plane, needle=needle)
        excerpts = (
            _observation_excerpts(settlement_text(ended.outcome), needle=needle)
            if plane is SearchPlane.RESULTS
            else []
        )
        if plane is SearchPlane.RESULTS and not excerpts:
            return None
        item = await self._reads.read(
            context_id, partial(code_run_history_item, ended=ended)
        )
        item.update(context_id=str(context_id), intent=ended.record.title)
        if plane is SearchPlane.RESULTS:
            item["observation"] = excerpts
        elif "unreadable" not in item and needle not in _code_text(item).casefold():
            return None
        return item


def _archived_item(
    context_id: ContextId, ended: EndedCodeRun, *, plane: SearchPlane, needle: str
) -> JsonObject | None:
    """A CodeRun a released build ran, read from its archive."""

    record, outcome, archived = ended
    if archived is None:
        raise ValueError("Only a CodeRun of a released build has an archive")
    item: JsonObject = {
        "context_id": str(context_id),
        "code_run_id": str(record.code_run_id),
        "step": record.seq,
        "source_message_id": str(record.submitted_message_id),
        "terminal_message_id": str(ended.terminal_id),
        "intent": record.title,
        "code": archived.code or "",
        "result": archived.value,
        "error": outcome.detail or None,
        "status": outcome.outcome.value,
    }
    if plane is SearchPlane.RESULTS:
        excerpts = _observation_excerpts(archived_text(archived), needle=needle)
        return {**item, "observation": excerpts} if excerpts else None
    return item if needle in _code_text(item).casefold() else None


def _code_text(item: JsonObject) -> str:
    return f"{item.get('intent') or ''}\n{item.get('code') or ''}"


def _observation_excerpts(body: str, *, needle: str) -> list[JsonValue]:
    """Bounded excerpts around each match, each at most one window wide.

    A match whose window would overlap the previously emitted window is
    skipped rather than merged into it, so every excerpt stays at most
    ``2 * OBSERVATION_EXCERPT_RADIUS + len(needle)`` characters even when
    matches recur densely.
    """

    if not needle or not body:
        return []
    folded = body.casefold()
    cursor = 0
    step = max(len(needle), 1)
    excerpts: list[JsonValue] = []
    previous_window_end: int | None = None
    while len(excerpts) < OBSERVATION_MAX_EXCERPTS_PER_STEP:
        found = folded.find(needle, cursor)
        if found == -1:
            break
        cursor = found + step
        window_start = max(0, found - OBSERVATION_EXCERPT_RADIUS)
        window_end = min(len(body), found + len(needle) + OBSERVATION_EXCERPT_RADIUS)
        if previous_window_end is not None and window_start <= previous_window_end:
            continue
        excerpts.append({"at": found, "text": body[window_start:window_end]})
        previous_window_end = window_end
    return excerpts


__all__ = ["ContextHistorySearch"]
