"""Reopen current work without changing historical completion facts."""

from perdura.kernel.context.models import ContextRecord


def reopen_goal(record: ContextRecord) -> ContextRecord:
    if record.goal_outcome is None:
        return record
    return record.model_copy(update={"goal_outcome": None})
