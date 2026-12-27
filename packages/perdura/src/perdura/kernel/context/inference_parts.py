"""The Inferences one piece of work went through because its context ran full."""

from __future__ import annotations

from collections.abc import Iterator

from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    ContextInferenceOrigin,
    InferenceContextFull,
)
from perdura.kernel.inbox.claims import sound_input
from perdura.kernel.messaging.rows import RowReader


def inference_parts(
    rows: RowReader, origin: ContextInferenceOrigin
) -> Iterator[ContextInferenceOrigin]:
    """This Inference, then each that ran full before it, the first of them last.

    A damaged hand-over ends the walk: what stood before it is not known.
    """

    yield origin
    while (
        woken_by := sound_input(rows, origin.input_message_id)
    ) is not None and woken_by.name == INFERENCE_CONTEXT_FULL:
        origin = InferenceContextFull.model_validate(woken_by.body).inference_origin
        yield origin


def first_part(
    rows: RowReader, origin: ContextInferenceOrigin
) -> ContextInferenceOrigin:
    """The Inference that began this work; its input is what asked for it."""

    *_, first = inference_parts(rows, origin)
    return first


__all__ = ["first_part", "inference_parts"]
