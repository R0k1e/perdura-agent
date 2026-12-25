from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
from helpers.json_narrowing import as_dict, as_list
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.handle_work import handle_token
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    detect_boundary_violation,
    open_persistent_shell_session,
)
from perdura.plugins.builtin.shell.driver import (
    ShellDriver,
    ShellInvocationHandle,
    ShellOutputOrderNotRecorded,
    ShellSessionHandle,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_RECORDED_ORDER = [
    {"stream": "stdout", "lines": 1, "at": 1.25},
    {"stream": "stderr", "lines": 1, "at": 1.5},
    {"stream": "stdout", "lines": 1, "at": 1.75},
]


_CALL = OperationId("call-1")


def _terminal_record(*, output_order: object = _RECORDED_ORDER) -> OperationRecord:
    committed: dict[str, object] = {
        "exit_code": 0,
        "stdout": "first\nsecond",
        "stderr": "warning",
    }
    if output_order is not None:
        committed["output_order"] = output_order
    return OperationRecord(
        operation_id=_CALL,
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName("shell.spawn"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "session_id": "session-1",
                "command": ["bash", "-lc", "printf hello"],
            },
        ),
        request_message_id=MessageId("request-1"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("terminal-1"),
        terminal_at=OccurredAt(2.0),
        result=SyscallResult(value=committed),
    )


class _Operations:
    def __init__(self, record: OperationRecord) -> None:
        self._record = record

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        if operation_id == self._record.operation_id:
            return self._record
        return None

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return (self._record,)


def _driver() -> ShellDriver:
    return ShellDriver(
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=open_persistent_shell_session,
        boundary_violation_detector=detect_boundary_violation,
    )


def _context(record: OperationRecord) -> SimpleNamespace:
    return SimpleNamespace(
        instance_id="instance-1",
        context_id="context-1",
        run_id="run-1",
        run_owned_operations=_Operations(record),
    )


_HISTORY_REQUEST = {
    "operation_id": str(_CALL),
    "session_id": "session-1",
    "invocation_id": handle_token(_CALL),
}


async def _read(prepare, arguments: JsonObject, record: OperationRecord):
    context = _context(record)
    return await (await prepare(arguments, context)).invoke(context)


@pytest.mark.asyncio
async def test_terminal_invocation_history_follows_the_order_its_result_keeps() -> None:
    record = _terminal_record()

    result = await _read(
        _driver().prepare_invocation_history, {**_HISTORY_REQUEST, "limit": 2}, record
    )

    assert result["items"] == [
        {
            "sequence": 1,
            "stream": "stderr",
            "text": "warning",
            "timestamp": 1.5,
        },
        {
            "sequence": 2,
            "stream": "stdout",
            "text": "second",
            "timestamp": 1.75,
        },
    ]
    assert result["records_not_listed"] == 1


@pytest.mark.asyncio
async def test_a_result_that_keeps_no_order_is_refused_rather_than_given_one() -> None:
    record = _terminal_record(output_order=None)

    with pytest.raises(ShellOutputOrderNotRecorded):
        await _read(
            _driver().prepare_invocation_history,
            {**_HISTORY_REQUEST, "limit": 50},
            record,
        )


def test_get_returns_the_outcome_without_the_order_history_reads() -> None:
    record = _terminal_record()
    assert record.result is not None

    assert ShellInvocationHandle.result_value(record.result.value) == {
        "exit_code": 0,
        "stdout": "first\nsecond",
        "stderr": "warning",
    }


@pytest.mark.asyncio
async def test_session_history_is_derived_from_run_owned_operations() -> None:
    record = _terminal_record()

    result = await _read(
        _driver().prepare_session_history,
        {"session_id": "session-1", "limit": 50},
        record,
    )

    assert result["items"] == [
        {
            "invocation_id": handle_token(_CALL),
            "command": ["bash", "-lc", "printf hello"],
            "status": "succeeded",
            "exit_code": 0,
        }
    ]


@pytest.mark.asyncio
async def test_invocation_history_reads_a_prior_execution_of_the_same_context() -> None:
    record = _terminal_record()
    historical = record.model_copy(update={"run_id": RunId("run-2")})
    current_history = await _read(
        _driver().prepare_invocation_history, _HISTORY_REQUEST, record
    )
    historical_history = await _read(
        _driver().prepare_invocation_history, _HISTORY_REQUEST, historical
    )
    assert historical_history == current_history


@pytest.mark.asyncio
async def test_invocation_history_rejects_another_context_operation() -> None:
    record = _terminal_record().model_copy(update={"context_id": ContextId("foreign")})

    with pytest.raises(PermissionError, match="another Context"):
        await _read(
            _driver().prepare_invocation_history,
            {
                "operation_id": str(record.operation_id),
                "session_id": "session-1",
                "invocation_id": handle_token(_CALL),
            },
            record,
        )


def _declared_default_limit(handle: type[object]) -> int:
    """The default `limit` the Agent's own call to `history` applies."""

    history = inspect.getattr_static(handle, "history")
    default = inspect.signature(history.__call__).parameters["limit"].default
    assert isinstance(default, int)
    return default


@pytest.mark.asyncio
async def test_invocation_history_returns_the_most_recent_lines_up_to_its_limit() -> (
    None
):
    """MAN-HISTORY-STATES-ITS-WINDOW: with no limit the operation applies the
    default the Handle declares, and a larger limit returns more."""

    default = _declared_default_limit(ShellInvocationHandle)
    lines = [f"row {index}" for index in range(default + 10)]
    record = _terminal_record(
        output_order=[{"stream": "stdout", "lines": len(lines), "at": 1.25}]
    )
    assert record.result is not None
    record = record.model_copy(
        update={
            "result": SyscallResult(
                value={**record.result.value, "stdout": "\n".join(lines), "stderr": ""}
            )
        }
    )

    windowed = await _read(
        _driver().prepare_invocation_history, dict(_HISTORY_REQUEST), record
    )
    whole = await _read(
        _driver().prepare_invocation_history,
        {**_HISTORY_REQUEST, "limit": len(lines)},
        record,
    )

    assert [
        as_dict(item, description="windowed history item")["text"]
        for item in as_list(windowed["items"], description="windowed history items")
    ] == lines[-default:]
    assert windowed["records_not_listed"] == 10
    assert [
        as_dict(item, description="whole history item")["text"]
        for item in as_list(whole["items"], description="whole history items")
    ] == lines


def test_both_history_methods_declare_one_default_limit() -> None:
    assert _declared_default_limit(ShellInvocationHandle) == _declared_default_limit(
        ShellSessionHandle
    )


@pytest.mark.asyncio
async def test_settled_observation_reads_only_the_result_the_record_retains() -> None:
    observation = await _read(
        _driver().prepare_invocation_observe, _HISTORY_REQUEST, _terminal_record()
    )
    assert observation["status"] == "completed"
    assert observation["stdout_tail"] == "first\nsecond"
    assert observation["stderr_tail"] == "warning"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome, status",
    [
        (OperationOutcome.CANCELLED, "cancelled"),
        (OperationOutcome.TIMED_OUT, "cancelled"),
        (OperationOutcome.FAILED, "completed"),
    ],
)
async def test_a_settled_error_states_its_outcome_without_an_invented_tail(
    outcome, status
) -> None:
    record = _terminal_record().model_copy(
        update={
            "outcome": outcome,
            "result": None,
            "error": SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("shell_error"),
                developer=DeveloperDiagnostic(summary="Invocation ended"),
                agent_sentence="Invocation ended",
                details={},
            ),
        }
    )
    observation = await _read(
        _driver().prepare_invocation_observe, _HISTORY_REQUEST, record
    )
    assert observation["status"] == status
    assert observation["outcome"] == outcome.value
    assert (observation["stdout_tail"], observation["stderr_tail"]) == ("", "")


@pytest.mark.asyncio
async def test_a_timeout_observation_uses_the_streams_its_error_already_retains() -> (
    None
):
    record = _terminal_record().model_copy(
        update={
            "outcome": OperationOutcome.TIMED_OUT,
            "result": None,
            "error": SyscallError(
                category=SyscallErrorCategory.TIMEOUT,
                code=SyscallErrorCode("shell_invocation_timed_out"),
                developer=DeveloperDiagnostic(summary="Invocation timed out"),
                agent_sentence="Invocation timed out",
                details={
                    "stdout": "out before timeout",
                    "stderr": "warning before timeout",
                },
            ),
        }
    )
    observation = await _read(
        _driver().prepare_invocation_observe, _HISTORY_REQUEST, record
    )
    assert (observation["status"], observation["outcome"]) == ("cancelled", "timed_out")
    assert (observation["stdout_tail"], observation["stderr_tail"]) == (
        "out before timeout",
        "warning before timeout",
    )
