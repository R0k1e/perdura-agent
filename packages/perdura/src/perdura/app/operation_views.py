"""One ledger Operation as the Dashboard states it."""

from __future__ import annotations

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.file_read_capture import FILE_READ_OPERATION
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    InteractionOperation,
    RunOperation,
    SkillOperation,
    WorkOperation,
)
from perdura.abi.execution.syscall import (
    OperationRecord,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.json import JsonValue
from perdura.abi.tool.effect import ToolEffect
from perdura.contracts.dashboard.code_runs import DashboardOperationView
from perdura.kernel.execution.long_text import project_long_text_displays
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    trunc_repr,
)
from perdura.kernel.execution.usage import operation_duration_ms
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.json import canonical_json

_INTERNAL_OPERATIONS: frozenset[str] = frozenset(
    {
        *(item.value for item in WorkOperation),
        EventOperation.REGISTER.value,
        EventOperation.CANCEL.value,
        EventOperation.RESUME.value,
        EventOperation.LIST.value,
        EventOperation.WEBHOOK_LIST.value,
        *(item.value for item in SkillOperation),
        *(item.value for item in OperationOperation),
        *(item.value for item in RunOperation),
        InteractionOperation.GET.value,
        InteractionOperation.STATE.value,
        ContextHostOperation.LIST.value,
        ContextHostOperation.SEARCH.value,
        ContextHostOperation.SETTINGS_SCHEMA.value,
        ContextHostOperation.SETTINGS.value,
        ContextHostOperation.CAPABILITIES.value,
        ContextHostOperation.SECRETS.value,
        ContextHostOperation.HISTORY.value,
        ContextHostOperation.DELIVERIES.value,
        FILE_READ_OPERATION,
        TOOL_OUTCOME_SYSCALL,
        "object.get",
    }
)


def is_internal_operation_name(name: str) -> bool:
    """Whether a syscall or tool name only reads or updates Context-internal state."""

    return name in _INTERNAL_OPERATIONS


def operation_has_external_effect(operation: OperationRecord) -> bool:
    """Whether a recorded Operation mutates state outside the Context."""

    if operation.request.tool_effect is ToolEffect.OBSERVE:
        return False
    if is_internal_operation_name(str(operation.request.name)):
        return False
    if operation.request.tool_name is not None and is_internal_operation_name(
        operation.request.tool_name
    ):
        return False
    return True


def payload_excerpt(value: JsonValue) -> str:
    """Bounded canonical JSON; a cut excerpt keeps its exact marker."""

    return trunc_repr(
        canonical_json(project_long_text_displays(value)), VALUE_EXCERPT_CHARS
    )


def operation_view(
    operation: NativeOperationRecord, *, parent_operation_id: str | None = None
) -> DashboardOperationView:
    result = operation.result
    return DashboardOperationView(
        operation_id=str(operation.operation_id),
        parent_operation_id=parent_operation_id,
        source_line=operation.request.source_line,
        name=str(operation.request.tool_name or operation.request.name),
        outcome=operation.outcome,
        certainty=operation.certainty,
        tool_call=operation.request.name == TOOL_OUTCOME_SYSCALL,
        args_excerpt=payload_excerpt(operation.request.arguments),
        result_excerpt=None if result is None else payload_excerpt(result.value),
        error_summary=None
        if operation.error is None
        else operation.error.developer.summary,
        requested_at=operation.requested_at,
        duration_ms=operation_duration_ms(operation),
        external_effect=operation_has_external_effect(operation),
        committed_message_ids=() if result is None else result.committed_message_ids,
    )


__all__ = [
    "is_internal_operation_name",
    "operation_has_external_effect",
    "operation_view",
    "payload_excerpt",
]
