"""One invocation's output as ordered lines, and the order its result keeps.

A result stores ``stdout`` and ``stderr`` as two strings and, beside them, the
order their lines arrived in. The lines are never stored twice: a reader walks
the order over the two strings.
"""

from __future__ import annotations

import uuid
from bisect import bisect_left
from dataclasses import replace

from perdura.abi.json import JsonObject
from perdura.abi.tool.results import ShellOutput, ShellOutputRun, ShellStream
from perdura.primitive.text_redaction import redact_exact_text
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

# The key of a committed shell result that holds the arrival order.
OUTPUT_ORDER_KEY = "output_order"


class RecordedOutputRun(BaseModel):
    """One ``ShellOutputRun`` as a committed result stores it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stream: ShellStream
    lines: int = Field(gt=0)
    at: float


_RECORDED_ORDER = TypeAdapter(tuple[RecordedOutputRun, ...])


def shell_output_lines(text: str) -> list[str]:
    """The lines of one stream: text up to each newline, and an unterminated end."""

    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def ordered_lines(output: ShellOutput) -> list[tuple[ShellStream, str, float]]:
    """Every completed line of both streams in arrival order, with its time."""

    lines = {
        ShellStream.STDOUT: shell_output_lines(output.stdout),
        ShellStream.STDERR: shell_output_lines(output.stderr),
    }
    taken = dict.fromkeys(ShellStream, 0)
    ordered: list[tuple[ShellStream, str, float]] = []
    for run in output.order:
        begin = taken[run.stream]
        taken[run.stream] = begin + run.lines
        ordered.extend(
            (run.stream, line, run.at)
            for line in lines[run.stream][begin : begin + run.lines]
        )
    return ordered


def redacted_output(
    output: ShellOutput,
    replacements: tuple[tuple[str, str], ...],
) -> ShellOutput:
    """`output` with every injected secret masked, and its order still exact.

    Masking a secret that spans lines joins them into one, so the runs that
    counted those lines are recounted over the masked text.
    """

    if not replacements:
        return output
    stdout = redact_exact_text(output.stdout, replacements)
    stderr = redact_exact_text(output.stderr, replacements)
    if not any("\n" in plaintext for plaintext, _mark in replacements):
        return ShellOutput(stdout=stdout, stderr=stderr, order=output.order)
    seam = _absent_from(output.stdout, output.stderr)
    seamed = tuple(
        (plaintext, mark + seam * plaintext.count("\n"))
        for plaintext, mark in replacements
    )
    # For each stream, the index among the unmasked lines at which each masked
    # line begins.
    begins: dict[ShellStream, list[int]] = {}
    for stream, text in (
        (ShellStream.STDOUT, output.stdout),
        (ShellStream.STDERR, output.stderr),
    ):
        stream_begins: list[int] = []
        position = 0
        for line in shell_output_lines(redact_exact_text(text, seamed)):
            stream_begins.append(position)
            position += 1 + line.count(seam)
        begins[stream] = stream_begins
    taken = dict.fromkeys(ShellStream, 0)
    order: list[ShellOutputRun] = []
    for run in output.order:
        begin = taken[run.stream]
        end = begin + run.lines
        taken[run.stream] = end
        kept = bisect_left(begins[run.stream], end) - bisect_left(
            begins[run.stream], begin
        )
        if kept:
            order.append(replace(run, lines=kept))
    return ShellOutput(stdout=stdout, stderr=stderr, order=tuple(order))


def _absent_from(*texts: str) -> str:
    while True:
        seam = f"\x00{uuid.uuid4().hex}\x00"
        if not any(seam in text for text in texts):
            return seam


def committed_order(order: tuple[ShellOutputRun, ...]) -> list[JsonObject]:
    """The arrival order as a committed result stores it."""

    return [
        {"stream": run.stream.value, "lines": run.lines, "at": run.at} for run in order
    ]


def recorded_order(value: object) -> tuple[ShellOutputRun, ...] | None:
    """The arrival order a committed result holds, or None when it holds none."""

    if value is None:
        return None
    try:
        recorded = _RECORDED_ORDER.validate_python(value)
    except ValidationError as error:
        raise RuntimeError(
            "shell.output.recorded_order: committed output order is malformed; "
            f"errors={error.error_count()}"
        ) from error
    return tuple(
        ShellOutputRun(stream=run.stream, lines=run.lines, at=run.at)
        for run in recorded
    )


__all__ = [
    "OUTPUT_ORDER_KEY",
    "committed_order",
    "ordered_lines",
    "recorded_order",
    "redacted_output",
    "shell_output_lines",
]
