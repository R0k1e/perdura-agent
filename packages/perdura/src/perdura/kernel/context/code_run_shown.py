"""What a CodeRun's code shows the model, kept with the CodeRun that showed it.

A ``show`` call commits its fact as it runs. When the call belongs to a
running CodeRun, what it showed is also kept on that CodeRun's record. The
model reads it with the CodeRun result and in the tail until Maintenance.
A restarted Host reads the same record.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from perdura.abi.json import JsonObject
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
from perdura.kernel.context.context_sections import ContextEntry, context_entry_id
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
)
from perdura.kernel.messaging.rows import RowReader

# The images and PDF pages one request carries of one CodeRun at most. The Step
# path sets no such limit; the rest are named so the model can show them again.
SHOWN_MEDIA_LIMIT = 20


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
            next_offset=value.next_offset,
        )
    return None


def code_run_shown(
    rows: RowReader, settlement: CodeRunSettlement
) -> tuple[CodeRunShown, ...]:
    """What the code of a settled CodeRun showed, in the order it showed it."""

    record = rows.get(CODE_RUN_RECORD, str(settlement.claim.code_run_id))
    return () if record is None else record.shown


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
    if delivery.left_out:
        entries.append(
            ContextEntry(
                id=context_entry_id(
                    "shown", str(settlement.claim.code_run_id), "remaining"
                ),
                kind="shown",
                text=json.dumps(delivery.view()[-1], ensure_ascii=False),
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

        lines: list[JsonObject] = [
            {
                "shown": item.shown,
                **({} if item.text is None else {"text": item.text}),
                **(
                    {}
                    if item.next_offset is None
                    else {"next_page_offset": item.next_offset}
                ),
            }
            for item in self.carried
        ]
        if self.left_out:
            lines.append(
                {
                    "left_out": len(self.left_out),
                    "items": [item.path or item.shown for item in self.left_out],
                    "note": "These were shown but not sent; show them again "
                    "to see them.",
                }
            )
        return lines


def shown_delivery(shown: tuple[CodeRunShown, ...]) -> ShownDelivery:
    """One CodeRun may give the model at most twenty media items."""

    media = 0
    for index, item in enumerate(shown):
        if item.media is not None:
            if media == SHOWN_MEDIA_LIMIT:
                return ShownDelivery(shown[:index], shown[index:])
            media += 1
    return ShownDelivery(shown, ())


__all__ = [
    "SHOWN_MEDIA_LIMIT",
    "ShownDelivery",
    "code_run_shown",
    "shown_delivery",
    "shown_entries",
    "shown_item",
]
