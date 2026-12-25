"""What a CodeRun's code shows the model, kept with the CodeRun that showed it.

A ``show`` call commits its fact as it runs. When the call belongs to a
running CodeRun, what it showed is also kept on that CodeRun's record. The
model reads it once, with the CodeRun's result: in the code tool result, or
with the input that reports its end. A restarted Host reads the same record.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.syscall import CodeRunOperationOrigin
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
    CODE_RUN_SETTLED,
    INFERENCE_CONTEXT_FULL,
    CodeRunSettlement,
    CodeRunShown,
    InferenceContextFull,
)
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INPUT,
    TURN,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId

# The images and PDF pages one request carries of one CodeRun at most. The Step
# path sets no such limit; the rest are named so the model can show them again.
SHOWN_MEDIA_LIMIT = 20
# What naming one shown item adds to a request beyond its content.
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


def record_code_run_shown(state: ContextState, message: Message) -> ContextState:
    """Keep a show fact on the record of the running CodeRun that committed it."""

    item = shown_item(message)
    if item is None:
        return state
    operation = state.operations.get(item.operation_id)
    if operation is None or not isinstance(operation.origin, CodeRunOperationOrigin):
        return state
    claim = state.code_runs.running_claim(operation.origin.claim_message_id)
    record = None if claim is None else state.code_runs.record(claim.code_run_id)
    if record is None:
        return state
    return state.model_copy(
        update={
            "code_runs": state.code_runs.with_record(
                record.model_copy(update={"shown": (*record.shown, item)})
            )
        }
    )


def code_run_shown(
    rows: RowReader, settlement: CodeRunSettlement
) -> tuple[CodeRunShown, ...]:
    """What the code of a settled CodeRun showed, in the order it showed it."""

    record = rows.get(CODE_RUN_RECORD, str(settlement.claim.code_run_id))
    return () if record is None else record.shown


def undelivered_shown(
    rows: RowReader, input_message_id: MessageId
) -> tuple[CodeRunShown, ...]:
    """What an inference's input has shown that no answered request carried.

    A settlement brings what its code showed. An input that continues an
    inference that ran full brings what that inference was given and never
    sent in an answered request: what the code of its last answered call
    showed inline, or, when no request of it was answered, what its own
    input brought.
    """

    entry = rows.get(INPUT, str(input_message_id))
    if entry is None:
        return ()
    if entry.name == CODE_RUN_SETTLED:
        return code_run_shown(rows, CodeRunSettlement.model_validate(entry.body))
    if entry.name != INFERENCE_CONTEXT_FULL:
        return ()
    origin = InferenceContextFull.model_validate(entry.body).inference_origin
    answered = [
        turn
        for turn in rows.where(TURN, "inference", str(origin.operation_id))
        if turn.finish_reason != "error"
    ]
    if not answered:
        return undelivered_shown(rows, origin.input_message_id)
    last = max(answered, key=lambda turn: turn.turn)
    settlement = (
        None
        if last.code_run_id is None
        else rows.get(CODE_RUN_SETTLEMENT, str(last.code_run_id))
    )
    if settlement is None or not settlement.claimed_inline:
        return ()
    return code_run_shown(rows, settlement)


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


def shown_delivery(
    shown: tuple[CodeRunShown, ...],
    *,
    media_chars: int,
    room: int | None = None,
) -> ShownDelivery:
    """Carry shown items in order while they fit, at most ``SHOWN_MEDIA_LIMIT`` media.

    ``room`` is the characters left in the request; an image takes
    ``media_chars`` of it. The first item that does not fit ends the run.
    """

    carried: list[CodeRunShown] = []
    media = 0
    for item in shown:
        cost = media_chars if item.media is not None else len(item.text or "")
        cost += len(item.shown) + _ITEM_OVERHEAD_CHARS
        if (item.media is not None and media == SHOWN_MEDIA_LIMIT) or (
            room is not None and cost > room
        ):
            break
        carried.append(item)
        media += item.media is not None
        if room is not None:
            room -= cost
    return ShownDelivery(carried=tuple(carried), left_out=shown[len(carried) :])


__all__ = [
    "SHOWN_MEDIA_LIMIT",
    "ShownDelivery",
    "code_run_shown",
    "record_code_run_shown",
    "shown_delivery",
    "shown_item",
    "undelivered_shown",
]
