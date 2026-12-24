"""Seed the text output an old Step stored, as its retired writer stored it."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from perdura.kernel.execution.models import StepTextOutput, text_sha256
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueRepository,
    PythonValueSlot,
)
from perdura.primitive import text as primitive_text
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import OccurredAt
from perdura.primitive.text import Keep, fold_text, whole_at


def folded_stdout_path(agentdir: Path, step_seq: int) -> Path:
    """The file beneath `me.agentdir` that held one old Step's folded stdout."""
    return agentdir / PurePosixPath("stdout") / f"{int(step_seq)}.txt"


def build_step_text_output(
    text: str,
    *,
    producer: PythonValueProducer,
    repository: PythonValueRepository,
    created_at: OccurredAt,
    private_root: Path,
    step_index: int,
) -> StepTextOutput:
    """The display an old Step kept, with its body stored when it was folded."""
    display = fold_text(
        text,
        limit=primitive_text.OBSERVATION_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=whole_at(f"me.agentdir / 'stdout/{int(step_index)}.txt'"),
    )
    if display.omitted_characters == 0:
        return StepTextOutput(
            display=display.text, total_characters=display.total_characters
        )
    path = folded_stdout_path(private_root, step_index)
    make_directories(path.parent)
    path.write_text(text, encoding="utf-8")
    reference = repository.write_text(
        text,
        producer=producer,
        slot=PythonValueSlot.STEP_TEXT_OUTPUT,
        created_at=created_at,
    )
    return StepTextOutput(
        display=display.text,
        total_characters=display.total_characters,
        body_ref=reference,
        content_sha256=text_sha256(text),
    )
