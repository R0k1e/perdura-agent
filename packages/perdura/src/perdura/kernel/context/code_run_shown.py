"""What a CodeRun's code shows the model, kept with the CodeRun that showed it.

A ``show`` call commits its fact as it runs. When the call belongs to a
running CodeRun, what it showed is also kept on that CodeRun's record. The
model reads it with the CodeRun result and in the tail until Maintenance.
A restarted Host reads the same record.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import Message, revalidate_closed_frozen_model
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.plugin.file_shown import (
    FILE_SHOWN,
    FileShownFact,
    media_ref_for_file_shown,
)
from perdura.abi.plugin.observation_shown import (
    OBSERVATION_SHOWN,
    ObservationShownFact,
)
from perdura.kernel.context.code_run_state import (
    CodeRunSettlement,
    CodeRunShown,
)
from perdura.kernel.context.context_sections import (
    MEDIA_CHARS,
    ContextEntry,
    context_entry_id,
)
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT

# The images and PDF pages one request carries of one CodeRun at most. The Step
# path sets no such limit; the rest are named so the model can show them again.
SHOWN_MEDIA_LIMIT = 20
_ITEM_OVERHEAD_CHARS = 40


def shown_item(message: Message) -> CodeRunShown | None:
    """What a fact shows the model; None when no call showed it."""

    if message.meta.name == FILE_SHOWN:
        fact = revalidate_closed_frozen_model(
            message.data, model_type=FileShownFact, location="code_run_shown.file"
        )
        if fact.operation_id is None:
            return None
        return CodeRunShown(
            operation_id=fact.operation_id,
            shown=f"{fact.filename or fact.path} ({fact.media_type})",
            path=fact.path,
            media=media_ref_for_file_shown(fact),
            text=fact.text,
            offset=fact.offset or 0,
            total=fact.total,
            limit=fact.limit,
            next_offset=fact.next_offset,
        )
    if message.meta.name == OBSERVATION_SHOWN:
        value = revalidate_closed_frozen_model(
            message.data,
            model_type=ObservationShownFact,
            location="code_run_shown.value",
        )
        if value.operation_id is None:
            return None
        return CodeRunShown(
            operation_id=value.operation_id,
            shown=value.source_name or "value",
            text=value.text[value.offset : value.next_offset],
            offset=value.offset,
            total=value.total,
            limit=value.limit,
            next_offset=value.next_offset,
        )
    return None


@dataclass(frozen=True)
class ShownPages:
    items: tuple[CodeRunShown, ...]
    stdout_chars: int


def code_run_shown(
    rows: RowReader, settlement: CodeRunSettlement
) -> tuple[ShownPages, ...]:
    """What the code of a settled CodeRun showed, in the order it showed it."""

    record = rows.get(CODE_RUN_RECORD, str(settlement.claim.code_run_id))
    return (
        ()
        if record is None or not record.shown
        else (ShownPages(record.shown, len(settlement.stdout_tail)),)
    )


def shown_entries(
    rows: RowReader, settlement: CodeRunSettlement
) -> tuple[ContextEntry, ...]:
    """The same showings the tool result carries, in the order code showed them."""

    shown = code_run_shown(rows, settlement)
    if not shown:
        return ()
    delivery = shown_delivery(shown)
    entries = []
    for index, (item, line) in enumerate(
        zip(delivery.carried, delivery.view(), strict=False)
    ):
        text = json.dumps(line, ensure_ascii=False)
        if item.media is not None:
            text += f"\nTo see it again, await show(path={item.path!r})."
        entries.append(
            ContextEntry(
                id=context_entry_id("shown", str(item.operation_id), str(index)),
                kind="shown",
                text=text,
                media=item.media,
                sources=(str(settlement.claim.code_run_id),),
            )
        )
    for index, line in enumerate(delivery.view()[len(delivery.carried) :]):
        entries.append(
            ContextEntry(
                id=context_entry_id(
                    "shown", str(settlement.claim.code_run_id), "remaining", str(index)
                ),
                kind="shown",
                text=json.dumps(line, ensure_ascii=False),
                sources=(str(settlement.claim.code_run_id),),
            )
        )
    return tuple(entries)


@dataclass(frozen=True)
class ShownDelivery:
    """What one request carries of what code showed, and what it leaves out."""

    carried: tuple[CodeRunShown, ...]
    left_out: tuple[CodeRunShown, ...]

    @property
    def media(self) -> tuple[MediaRefBlock, ...]:
        """The images and PDF pages carried, in order."""

        return tuple(item.media for item in self.carried if item.media is not None)

    def view(self) -> list[JsonObject]:
        """What the model reads: each carried item, then what was left out."""

        lines = [_page(item, displayed=True) for item in self.carried]
        lines.extend(
            _page(item, displayed=False)
            for item in self.left_out
            if item.text is not None
        )
        media: list[JsonValue] = [
            item.path or item.shown for item in self.left_out if item.media is not None
        ]
        if media:
            lines.append(
                {
                    "left_out": len(media),
                    "items": media,
                    "note": "These were shown but not sent; show them again to see them.",
                }
            )
        return lines


def _page(item: CodeRunShown, *, displayed: bool) -> JsonObject:
    result: JsonObject = {"shown": item.shown}
    if item.text is None:
        return result
    end = item.offset + len(item.text)
    result.update(offset=item.offset, end=end, total=item.total)
    if displayed:
        result["text"] = item.text
        if item.next_offset is not None:
            result["next_page_offset"] = item.next_offset
    offset = item.next_offset if displayed else item.offset
    if offset is not None:
        source = f"path={item.path!r}" if item.path is not None else item.shown
        result["next"] = f"await show({source}, offset={offset}, limit={item.limit})"
    return result


def shown_delivery(
    shown: tuple[ShownPages, ...],
    *,
    media_chars: int = MEDIA_CHARS,
    room: int | None = None,
) -> ShownDelivery:
    """Spend each CodeRun's text allowance in order, within the request budget."""

    carried: list[CodeRunShown] = []
    left_out: list[CodeRunShown] = []
    media = 0
    for batch in shown:
        remaining = OBSERVATION_TEXT_CHAR_LIMIT - batch.stdout_chars
        for index, item in enumerate(batch.items):
            cost = (
                media_chars + len(item.shown) + _ITEM_OVERHEAD_CHARS
                if item.media is not None
                else len(json.dumps(_page(item, displayed=True), ensure_ascii=False))
                + 2
            )
            if (item.media is not None and media == SHOWN_MEDIA_LIMIT) or (
                room is not None and cost > room
            ):
                left_out.extend(batch.items[index:])
                room = 0
                break
            if item.text is not None:
                if cost > remaining:
                    left_out.extend(batch.items[index:])
                    break
                remaining -= cost
            carried.append(item)
            media += item.media is not None
            if room is not None:
                room -= cost
    return ShownDelivery(carried=tuple(carried), left_out=tuple(left_out))


__all__ = [
    "SHOWN_MEDIA_LIMIT",
    "ShownDelivery",
    "ShownPages",
    "code_run_shown",
    "shown_delivery",
    "shown_entries",
    "shown_item",
]
