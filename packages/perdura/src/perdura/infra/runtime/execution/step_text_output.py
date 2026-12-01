"""Build one Step's durable text output, publishing the body it cannot inline.

LARGE-VALUE-001 (a-large-durable-value-is-stored-once). One place decides both
halves of `StepTextOutput`: the bounded display every reader takes, and whether
the whole body goes to the Context's value store. Keeping the decision here rather
than at each construction site is what makes the model's invariant -- a body
reference exists exactly when the display omitted characters -- true by
construction instead of by convention.

When the display omitted characters, this writer also puts the full UTF-8 body
under `me.agentdir` so the Agent can `show` or pathlib-read it.
"""

from __future__ import annotations

from pathlib import Path

from perdura.infra.persistence.context.layout import (
    folded_stdout_path,
    folded_stdout_relative,
)
from perdura.kernel.execution.models import (
    StepTextOutput,
    text_sha256,
)
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueRepository,
    PythonValueSlot,
)
from perdura.primitive import text as primitive_text
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import OccurredAt
from perdura.primitive.text import Keep, fold_text, whole_at


def folded_stdout_agent_place(step_index: int) -> str:
    """The Agent expression that evaluates to this Step's folded-stdout file."""

    return f"me.agentdir / '{folded_stdout_relative(step_index).as_posix()}'"


def build_step_text_output(
    text: str,
    *,
    producer: PythonValueProducer,
    repository: PythonValueRepository,
    created_at: OccurredAt,
    private_root: Path,
    step_index: int,
) -> StepTextOutput:
    """Render the display once, and publish the body only when one was omitted.

    The threshold is not a second number: it is the display bound itself. A
    body is published exactly when the display could not carry the whole
    output, so nothing is ever dropped and nothing under the bound pays for a
    store object. A published body is also the file under `me.agentdir` whose
    path the omission line names.
    """

    display = fold_text(
        text,
        limit=primitive_text.OBSERVATION_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=whole_at(folded_stdout_agent_place(step_index)),
    )
    if display.omitted_characters == 0:
        return StepTextOutput(
            display=display.text,
            total_characters=display.total_characters,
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


__all__ = ["build_step_text_output", "folded_stdout_agent_place"]
