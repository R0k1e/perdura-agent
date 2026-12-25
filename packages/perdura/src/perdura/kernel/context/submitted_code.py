"""The code of a CodeRun, which its row alone holds.

`titled_codes` is the one reader of it. The model's answer in the log leaves the code
out when the row says it as the model wrote it, and `whole_answer` puts it back.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

from perdura.kernel.context.code_run_definitions import CodeRunSubmitted
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.rows import CODE_RUN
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

    return {
        CodeRunId(name): TitledCode(submission.title, submission.canonical_code)
        for name, submission in rows.named(CODE_RUN, map(str, code_run_ids)).items()
    }


def code_of(rows: RowReader, code_run_id: CodeRunId) -> str:
    return titled_code(rows, code_run_id).code


def submitted_fact(
    code_run_id: CodeRunId, answer: JsonValue, code: str
) -> CodeRunSubmitted:
    """What the log keeps of a submission: the CodeRun, and the model's answer."""

    says_it = _said_code(answer) == code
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
    "submitted_fact",
    "titled_code",
    "titled_codes",
    "whole_answer",
]
