"""The Inference whose request a piece of code came from."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import CodeRunId, InferenceAdmission
from perdura.kernel.context.rows import CODE_RUN, CODE_RUN_RECORD, INFERENCE, TURN
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import RunId


def inference_of_code(
    rows: RowReader, code_run_id: CodeRunId
) -> InferenceAdmission | None:
    """The Inference that submitted this code, or None when none did.

    A subscription's code has none. Code of a released build may name only the
    Run it belonged to, which one Inference took over.
    """

    submission = rows.get(CODE_RUN, str(code_run_id))
    origin = None if submission is None else submission.inference_origin
    if origin is not None:
        direct = rows.get(INFERENCE, str(origin.operation_id))
        if direct is None and origin.run_id is None:
            raise ValueError("CodeRun requires its recorded Inference admission")
        return direct or _of_released_run(rows, origin.run_id)
    record = rows.get(CODE_RUN_RECORD, str(code_run_id))
    if record is None:
        return None
    if record.inference_id is not None:
        direct = rows.get(INFERENCE, str(record.inference_id))
        if direct is None:
            raise ValueError("CodeRun requires its recorded Inference admission")
        return direct
    turn = (
        None
        if record.turn_message_id is None
        else rows.get(TURN, str(record.turn_message_id))
    )
    direct = None if turn is None else rows.get(INFERENCE, str(turn.inference_id))
    return direct or _of_released_run(rows, record.run_id)


def _of_released_run(
    rows: RowReader, run_id: RunId | None
) -> InferenceAdmission | None:
    if run_id is None:
        return None
    held = rows.where(INFERENCE, "legacy_run", str(run_id))
    return held[-1] if held else None


__all__ = ["inference_of_code"]
