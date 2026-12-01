"""What each delivered ``handle.ready`` states beside its payload.

A readiness a Task receives
unread is the delivery of its Handle's result, for every asynchronous Handle
kind. The payload carries no result -- the Operation's recorded terminal result
is the one authority -- so the Step input binds it here, when the input is
built, together with the call, Step and line that created the Handle. The
result is what the row of ``get()`` would say: the Handle type's own
``ResultCapability.result_value`` projection of the recorded value, then the
one gist that Handle type's ``get`` declares (``result_gist``), and only for a
succeeded Operation whose ``get()`` declares a value return.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    StepOperationOrigin,
)
from perdura.abi.json import validate_json_value
from perdura.abi.notice.message_transform import (
    DeliveredHandleResult,
    HandleResultBinding,
)
from perdura.abi.tool.documentation_snapshot import (
    ToolDocsSnapshot,
    resolve_recorded_call_name,
)
from perdura.abi.tool.handle import ResultCapability
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.abi.tool.specification import ToolReturnKind
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.handle_registry import (
    HandleClassRegistry,
    handle_spec_for_class,
)
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_DECODABLE_VERSIONS,
    decode_handle_ready,
    handle_type_for_identity_kind,
    restates_a_settlement,
)
from perdura.kernel.run.projections import StepProjection
from pydantic import ValidationError


def handle_result_bindings(
    state: ContextState,
    step: StepProjection,
    snapshot: ToolDocsSnapshot | None,
    handle_classes: HandleClassRegistry,
) -> tuple[HandleResultBinding, ...]:
    """One binding per ``handle.ready`` in this Step's input, in input order."""

    frames = tuple(
        state.inbox.frame(message_id)
        for message_id in step.inbox_message_ids
        if state.inbox.has_frame(message_id)
    )
    readiness = tuple(
        (frame, decode_handle_ready(frame.payload, schema_version=frame.schema_version))
        for frame in frames
        if frame.meta.name == HANDLE_READY
        and frame.schema_version in HANDLE_READY_DECODABLE_VERSIONS
    )
    return tuple(
        _binding(
            state,
            ready,
            snapshot,
            handle_classes,
            restated=restates_a_settlement(
                ready, frame.meta.caused_by, state.operations
            ),
        ).model_copy(
            update={
                "message_id": frame.meta.id,
                "outcome": ready.status,
                "context_id": ready.identity.context_id
                if isinstance(ready.identity, ContextGoalIdentity)
                else None,
            }
        )
        for frame, ready in readiness
    )


def _binding(
    state: ContextState,
    ready: HandleReady,
    snapshot: ToolDocsSnapshot | None,
    handle_classes: HandleClassRegistry,
    *,
    restated: bool,
) -> HandleResultBinding:
    """The binding of one readiness; a restated one delivers no value.

    The Operation records the outcome it settled on, so a readiness restating a
    newer outcome has none recorded to deliver: the Handle's result read states
    it.
    """

    operation = state.operations.get(ready.operation_id)
    handle_type = handle_type_for_identity_kind(ready.identity.kind.value)
    if operation is None:
        return HandleResultBinding(
            operation_id=str(ready.operation_id), handle_type=handle_type
        )
    step_number, line = _origin(state, operation)
    return HandleResultBinding(
        operation_id=str(ready.operation_id),
        handle_type=handle_type,
        delivered=None
        if restated
        else _delivered(operation, handle_type, handle_classes),
        call=_call(operation, snapshot),
        step=step_number,
        line=line,
    )


def _delivered(
    operation: OperationRecord,
    handle_type: str | None,
    handle_classes: HandleClassRegistry,
) -> DeliveredHandleResult | None:
    """The gist of the value ``get()`` returns, or ``None`` when none is delivered.

    A Context result can be a transferable Python reference, which only
    AgentHandle.result() resolves into a usable value; that reader remains
    the result path instead of displaying the reference as a value.

    A Handle whose ``get()`` returns another Handle has a call left to make, so
    it delivers nothing. A recorded value its Handle type no longer accepts
    (a shape an older build committed, invalidated rather than migrated) is not
    delivered either: ``get()`` refuses it the same way. What is delivered is
    the gist the Handle type's ``get`` declares, from the function ``get()``
    itself calls, so a readiness and a read state one result one way.
    """

    if (
        handle_type is None
        or handle_type == "AgentHandle"
        or operation.outcome is not OperationOutcome.SUCCEEDED
        or operation.result is None
    ):
        return None
    handle_class = handle_classes.resolve(handle_type)
    reader = handle_spec_for_class(handle_class).result_reader()
    if reader is None or reader.return_kind is not ToolReturnKind.VALUE:
        return None
    committed = operation.result.value
    if not issubclass(handle_class, ResultCapability):
        return DeliveredHandleResult(value=committed)
    try:
        gist = handle_class.result_gist(handle_class.result_value(committed))
    except ValidationError:
        return None
    return DeliveredHandleResult(
        value=validate_json_value(
            gist,
            location=f"handle_result_bindings.delivered handle_type={handle_type!r}",
        )
    )


def _call(operation: OperationRecord, snapshot: ToolDocsSnapshot | None) -> str | None:
    tool_name = operation.request.tool_name
    if tool_name is None or snapshot is None:
        return None
    return resolve_recorded_call_name(snapshot, tool_name)


def _origin(
    state: ContextState, operation: OperationRecord
) -> tuple[int | None, int | None]:
    """The Step that started the Operation and the line of the call, if recorded."""

    origin = operation.origin
    if not isinstance(origin, StepOperationOrigin):
        return None, None
    step = state.step(origin.step_id)
    invocation_key = operation.request.invocation_key
    execution = step.execution
    if invocation_key is None or execution is None:
        return int(step.seq), None
    line = next(
        (
            call.source_line
            for call in execution.tool_calls
            if call.invocation_key == invocation_key
        ),
        None,
    )
    return int(step.seq), line


__all__ = ["handle_result_bindings"]
