"""Retention follows the typed references of CodeRuns and code Handles."""

from helpers.native_work import (
    CODE_CLAIM,
    CONTEXT_ID,
    SOURCE,
    happens,
    opened_context,
    with_code,
    with_inference,
)
from helpers.python_values import python_value_ref
from perdura.abi.execution.long_text import LongTextMarker, LongTextMarkerBody
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import project_boundary_model
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.resource import ResourceDigest
from perdura.abi.tool.handle_ready import CodeHandleIdentity
from perdura.kernel.context.code_run_definitions import SETTLE_CODE_RUN, SettleCodeRun
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.python_value_retention import (
    discardable_value_digests,
    retained_python_value_refs,
    text_value_refs,
)
from perdura.kernel.context.value_index import (
    ResultBodyValue,
    StoredValue,
    ValueIndex,
    ValueKind,
    message_values,
)
from perdura.kernel.operation.records import NativeOperationRecord as OperationRecord
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId


def _operation(tool_name: str, arguments: object, result: object) -> OperationRecord:
    """One settled call of the Context's code."""

    return OperationRecord.model_validate(
        {
            "host_handle_source_operation_id": None,
            "operation_id": OperationId(f"call-{tool_name}"),
            "context_id": CONTEXT_ID,
            "run_id": None,
            "origin": CodeRunOperationOrigin(claim_message_id=CODE_CLAIM),
            "request": SyscallRequest(
                name=SyscallName(tool_name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            "request_message_id": MessageId(f"{tool_name}:request"),
            "requested_at": OccurredAt(3),
            "deadline_at": OccurredAt(30),
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId(f"{tool_name}:done"),
            "terminal_at": OccurredAt(4),
            "result": SyscallResult(value=result),
        }
    )


def test_retained_python_values_are_what_code_and_code_handles_returned() -> None:
    code_result = python_value_ref("code", "result")
    handle_result = python_value_ref("handle", "result")
    working = with_code(with_inference(opened_context()))
    (claim,) = working.code_runs.running
    ended = happens(
        working,
        SETTLE_CODE_RUN,
        SettleCodeRun(
            settlement=CodeRunSettlement(
                claim=claim, outcome=CodeRunOutcome.SUCCEEDED, result=code_result
            ),
            message_id=MessageId("code-run:settled"),
            occurred_at=OccurredAt(5),
            source=SOURCE,
        ),
    )
    handle = _operation(
        "code",
        {
            "identity": CodeHandleIdentity(code_id="code-1", name="watcher").model_dump(
                mode="json"
            )
        },
        handle_result.model_dump(mode="json"),
    )

    assert retained_python_value_refs(
        ended.model_copy(update={"operations": OperationState(operations=(handle,))})
    ) == frozenset({code_result, handle_result})


def test_retained_python_values_do_not_infer_references_from_arbitrary_json() -> None:
    fake = python_value_ref("untrusted-json").model_dump(mode="json")
    state = with_code(with_inference(opened_context()))

    assert (
        retained_python_value_refs(
            state.model_copy(
                update={
                    "operations": OperationState(
                        operations=(_operation("plugin.call", fake, fake),)
                    )
                }
            )
        )
        == frozenset()
    )


def _stored(kind: ValueKind, character: str, digest: str | None = None) -> StoredValue:
    return StoredValue(
        kind=kind,
        python_value_id=PythonValueId(character * 64),
        digest=ResourceDigest((digest or character) * 64),
    )


def test_cleanup_deletes_only_python_values_nothing_retained_names() -> None:
    retained = _stored(ValueKind.PYTHON_VALUE, "a")
    unreferenced = _stored(ValueKind.PYTHON_VALUE, "b")
    shares_text_bytes = _stored(ValueKind.PYTHON_VALUE, "c", digest="d")
    long_text = _stored(ValueKind.LONG_TEXT, "d")
    result_body = ResultBodyValue(digest=ResourceDigest("e" * 64), size=4096)
    state = opened_context().model_copy(
        update={
            "value_index": ValueIndex(
                entries=(
                    retained,
                    unreferenced,
                    shares_text_bytes,
                    long_text,
                    result_body,
                )
            )
        }
    )

    assert discardable_value_digests(state, frozenset({retained.ref})) == frozenset(
        {unreferenced.digest}
    )
    assert text_value_refs(state) == (long_text.ref,)


def test_a_fact_indexes_the_values_it_names_with_their_kind() -> None:
    text = PythonValueRef(python_value_id=PythonValueId("c" * 64), digest="d" * 64)
    value = PythonValueRef(python_value_id=PythonValueId("e" * 64), digest="f" * 64)
    recorded_before = PythonValueRef(python_value_id=PythonValueId("1" * 64))
    marker = project_boundary_model(
        LongTextMarker(
            long_text=LongTextMarkerBody(
                ref=text, total_characters=32_001, display="head"
            )
        )
    )

    found = message_values(
        {
            "stdout": marker,
            "result": value.model_dump(mode="json"),
            "old": recorded_before.model_dump(mode="json"),
        }
    )

    assert found == (
        StoredValue(
            kind=ValueKind.LONG_TEXT,
            python_value_id=text.python_value_id,
            digest=ResourceDigest("d" * 64),
        ),
        StoredValue(
            kind=ValueKind.PYTHON_VALUE,
            python_value_id=value.python_value_id,
            digest=ResourceDigest("f" * 64),
        ),
    )
    index = ValueIndex().with_entries(found)
    assert index.with_entries(found) is index
