"""How a CodeRun ended, for a reader that holds only the fact or the input of it."""

from __future__ import annotations

from perdura.kernel.context.code_run_state import CodeRunSettled, CodeRunSettlement
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT
from perdura.kernel.messaging.rows import RowReader


def settlement_of(rows: RowReader, settled: object) -> CodeRunSettlement:
    """The settlement that this fact, or the body of this input, names."""

    code_run_id = CodeRunSettled.model_validate(settled).code_run_id
    settlement = rows.get(CODE_RUN_SETTLEMENT, str(code_run_id))
    if settlement is None:
        raise LookupError(f"A settled CodeRun has no settlement; {code_run_id=}")
    return settlement


__all__ = ["settlement_of"]
