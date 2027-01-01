"""The model requests of a Context, which every output of usage counts."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import (
    InferenceFigures,
    TurnFigures,
    inference_turn_public_id,
)
from perdura.kernel.context.rows import INFERENCE, TURN
from perdura.kernel.execution.usage import (
    ModelCall,
    RecordedRequest,
    turn_calls,
    turn_duration_ms,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import InferenceAddress


def recorded_requests(
    rows: RowReader,
    inference_id: InferenceAddress | None = None,
    *,
    figures: tuple[InferenceFigures, ...] | None = None,
) -> tuple[RecordedRequest, ...]:
    """Every settled model request of a Context, or of one Inference.

    An Inference that was a released Run is found by either of its ids. The
    naming of such a Run was a request of its own.
    """

    turns = (
        rows.figures(TURN, TurnFigures)
        if inference_id is None
        else {
            turn.message_id: turn
            for lookup in ("inference", "legacy_run")
            for turn in rows.where(TURN, lookup, inference_id)
        }.values()
    )
    if figures is None:
        figures = rows.figures(INFERENCE, InferenceFigures)
    return (
        *(
            RecordedRequest(
                inference_turn_public_id(turn),
                float(turn.completed_at),
                turn_calls(turn),
                maintenance=turn.maintenance,
                duration_ms=turn_duration_ms(turn),
            )
            for turn in turns
        ),
        *(
            RecordedRequest(
                InferenceAddress(str(naming.run_id)),
                float(naming.at),
                (ModelCall(model_id=naming.model_id, usage=naming.usage),),
            )
            for naming in figures
            if naming.usage is not None
            and naming.run_id is not None
            and (
                inference_id is None
                or inference_id in (naming.run_id, naming.inference_id)
            )
        ),
    )


__all__ = ["recorded_requests"]
