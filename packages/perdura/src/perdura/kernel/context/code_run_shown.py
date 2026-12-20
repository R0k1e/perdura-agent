"""What a CodeRun's code shows the model, kept with the CodeRun that showed it.

A ``show`` call commits its fact as it runs. When the call belongs to a
running CodeRun, what it showed is also kept on that CodeRun's record. The
model reads it once, with the CodeRun's result: in the code tool result, or
with the input that reports its end. A restarted Host reads the same record.
"""

from __future__ import annotations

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
from perdura.kernel.context.code_run_state import CodeRunSettlement, CodeRunShown
from perdura.kernel.context.state import ContextState


def _shown_item(message: Message) -> CodeRunShown | None:
    if message.meta.name == FILE_SHOWN:
        fact = revalidate_closed_frozen_model(
            message.data, model_type=FileShownFact, location="code_run_shown.file"
        )
        if fact.operation_id is None:
            return None
        return CodeRunShown(
            operation_id=fact.operation_id,
            shown=f"{fact.filename or fact.path} ({fact.media_type})",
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

    item = _shown_item(message)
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
    state: ContextState, settlement: CodeRunSettlement
) -> tuple[CodeRunShown, ...]:
    """What the code of a settled CodeRun showed, in the order it showed it."""

    record = state.code_runs.record(settlement.claim.code_run_id)
    return () if record is None else record.shown


def shown_lines(shown: tuple[CodeRunShown, ...]) -> list[JsonObject]:
    """What the model reads of each shown item: its name and any text page."""

    return [
        {
            "shown": item.shown,
            **({} if item.text is None else {"text": item.text}),
            **(
                {}
                if item.next_offset is None
                else {"next_page_offset": item.next_offset}
            ),
        }
        for item in shown
    ]


def shown_media(shown: tuple[CodeRunShown, ...]) -> tuple[MediaRefBlock, ...]:
    """The images and PDF pages among what code showed, in order."""

    return tuple(item.media for item in shown if item.media is not None)


__all__ = ["code_run_shown", "record_code_run_shown", "shown_lines", "shown_media"]
