"""One ledger Operation as the Dashboard states it."""

from __future__ import annotations

from perdura.abi.execution.syscall import (
    OperationRecord,
    operation_outcome_certainty,
)
from perdura.abi.json import JsonValue
from perdura.contracts.dashboard.code_runs import DashboardOperationView
from perdura.kernel.execution.long_text import project_long_text_displays
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    trunc_repr,
)
from perdura.kernel.execution.usage import operation_duration_ms
from perdura.primitive.json import canonical_json


def payload_excerpt(value: JsonValue) -> str:
    """Bounded canonical JSON; a cut excerpt keeps its exact marker."""

    return trunc_repr(
        canonical_json(project_long_text_displays(value)), VALUE_EXCERPT_CHARS
    )


def operation_view(
    operation: OperationRecord, *, parent_operation_id: str | None = None
) -> DashboardOperationView:
    result = operation.result
    return DashboardOperationView(
        operation_id=str(operation.operation_id),
        parent_operation_id=parent_operation_id,
        name=str(operation.request.tool_name or operation.request.name),
        outcome=operation.outcome,
        certainty=operation_outcome_certainty(operation.phase, operation.outcome),
        args_excerpt=payload_excerpt(operation.request.arguments),
        result_excerpt=None if result is None else payload_excerpt(result.value),
        error_summary=None
        if operation.error is None
        else operation.error.developer.summary,
        requested_at=operation.requested_at,
        duration_ms=operation_duration_ms(operation),
        committed_message_ids=() if result is None else result.committed_message_ids,
    )


__all__ = ["operation_view", "payload_excerpt"]
