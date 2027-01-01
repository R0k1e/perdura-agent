"""The code of a CodeRun, which its row holds or, for a firing, names.

`titled_codes` is the one reader of it. The model's answer in the log leaves the code
out when the row says it as the model wrote it, and `whole_answer` puts it back.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import NamedTuple

from perdura.kernel.context.code_run_definitions import CodeRunSubmitted
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunSubmission
from perdura.kernel.context.events.models import EventActionId
from perdura.kernel.context.events.registration import (
    canonical_action_program,
    missing_action,
)
from perdura.kernel.context.rows import CODE_RUN, EVENT_ACTION
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from pydantic import JsonValue

_CODE = "code"


class TitledCode(NamedTuple):
    """A program and what the model called it."""

    title: str | None
    code: str


def titled_code(rows: RowReader, code_run_id: CodeRunId) -> TitledCode:
    """The program this CodeRun was submitted with, as it runs."""

    found = titled_codes(rows, (code_run_id,)).get(code_run_id)
    if found is None:
        raise LookupError(f"This Context holds no such code; {code_run_id=}")
    return found


def titled_codes(
    rows: RowReader, code_run_ids: Iterable[CodeRunId]
) -> dict[CodeRunId, TitledCode]:
    """The programs of those of these CodeRuns that this Context holds."""

    submitted = rows.named(CODE_RUN, map(str, code_run_ids))
    functions = rows.named(
        EVENT_ACTION,
        {
            submission.event_action
            for submission in submitted.values()
            if submission.event_action is not None
        },
    )
    called = {
        EventActionId(name): canonical_action_program(action)
        for name, action in functions.items()
    }
    return {
        CodeRunId(name): TitledCode(submission.title, _program(submission, called))
        for name, submission in submitted.items()
    }


def _program(submission: CodeRunSubmission, called: Mapping[EventActionId, str]) -> str:
    """The program of a CodeRun; one of a firing calls the function it names."""

    if submission.canonical_code is not None:
        return submission.canonical_code
    action_id = submission.event_action or EventActionId("")
    if (program := called.get(action_id)) is None:
        raise missing_action(action_id)
    return program


def code_of(rows: RowReader, code_run_id: CodeRunId) -> str:
    return titled_code(rows, code_run_id).code


def readable_code_of(rows: RowReader, code_run_id: CodeRunId) -> str | StoredRowInvalid:
    """The program, or the damage of the row that holds it."""

    try:
        return code_of(rows, code_run_id)
    except StoredRowInvalid as damage:
        return damage


def submitted_fact(
    code_run_id: CodeRunId, answer: JsonValue, code: str | None
) -> CodeRunSubmitted:
    """What the log keeps of a submission: the CodeRun, and the model's answer."""

    says_it = code is not None and _said_code(answer) == code
    return CodeRunSubmitted(
        code_run_id=code_run_id,
        provider_completion=_saying(answer, None) if says_it else answer,
        code_in_row=says_it,
    )


def whole_answer(rows: RowReader, submitted: CodeRunSubmitted) -> JsonValue:
    """The model's answer as the provider gave it; None when no model wrote it."""

    answer = submitted.provider_completion
    if not submitted.code_in_row:
        return answer
    return _saying(answer, code_of(rows, submitted.code_run_id))


def _said_code(answer: JsonValue) -> JsonValue:
    """The code in the call an answer makes, its first; None when it has none."""

    calls = answer.get("tool_calls") if isinstance(answer, dict) else None
    call = calls[0] if isinstance(calls, list) and calls else None
    arguments = call.get("arguments") if isinstance(call, dict) else None
    return arguments.get(_CODE) if isinstance(arguments, dict) else None


def _saying(answer: JsonValue, code: str | None) -> JsonValue:
    """The same answer with this code in its call, each key in its place."""

    if (
        not isinstance(answer, dict)
        or not isinstance(calls := answer.get("tool_calls"), list)
        or not isinstance(call := calls[0], dict)
        or not isinstance(arguments := call.get("arguments"), dict)
    ):
        raise ValueError("An answer that submitted code has no code call")
    said = {**call, "arguments": {**arguments, _CODE: code}}
    return {**answer, "tool_calls": [said, *calls[1:]]}


__all__ = [
    "TitledCode",
    "code_of",
    "readable_code_of",
    "submitted_fact",
    "titled_code",
    "titled_codes",
    "whole_answer",
]
