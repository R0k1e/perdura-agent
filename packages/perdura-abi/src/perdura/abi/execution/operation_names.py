"""Operation names for reading recorded Operation state and results."""

from __future__ import annotations

from enum import StrEnum


class OperationOperation(StrEnum):
    RESULT_READ = "operation.result.read"
    STATE_READ = "operation.state.read"
    CANCEL = "operation.cancel"


__all__ = ["OperationOperation"]
