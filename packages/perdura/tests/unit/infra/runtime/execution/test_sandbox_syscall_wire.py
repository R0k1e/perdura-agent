from __future__ import annotations

import pytest
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.syscall import (
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallResult,
)
from perdura.infra.runtime.sandbox import process_ipc
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import build_syscall_request
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)


class _Process:
    """In-memory peer supplied to the public IPC message handler."""

    def __init__(self, *, handler=None, runtime_identity="runtime-1", deadline=None):
        self._runtime_identity = runtime_identity
        self._context_id = ContextId("context-1")
        self._run_id = RunId("run-1")
        self._pending_operation_ids = set()
        self._abandoned_waits = {}
        self._code_run_ends = {}
        self._code_run_submissions = {}
        self._on_syscall = handler
        self._exec_deadline_at = deadline

    async def project_syscall_reply(self, request, reply):
        return reply


@pytest.mark.anyio
async def test_process_ipc_uses_the_canonical_sandbox_syscall_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[SandboxSyscallRequest] = []
    sent: list[dict[str, object]] = []

    class Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            received.append(request)
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(
                    result=SyscallResult(value={"answer": 42})
                ),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del step_id, deadline_at, writes

    async def capture(
        _process: object,
        message: dict[str, object],
        *,
        deadline: LocalDeadline,
    ) -> None:
        del deadline
        sent.append(message)

    process = _Process(runtime_identity="runtime-1", handler=Handler())
    monkeypatch.setattr(process_ipc, "send", capture)

    await process_ipc.handle_syscall(
        process,
        {
            "type": "syscall_request",
            "operation_id": "operation-2",
            "step_id": "step-1",
            "deadline_at": 30.0,
            "name": "tool.answer",
            "arguments": {"question": "life"},
            "trace_context": None,
        },
    )

    assert received == [
        SandboxSyscallRequest(
            operation_id=OperationId("operation-2"),
            step_id=StepId("step-1"),
            deadline_at=OccurredAt(30.0),
            name="tool.answer",
            arguments={"question": "life"},
        )
    ]
    assert sent == [
        {
            "type": "syscall_result",
            "operation_id": "operation-2",
            "outcome": {
                "kind": "succeeded",
                "result": {
                    "value": {"answer": 42},
                    "committed_message_ids": [],
                },
            },
        }
    ]
    assert process._pending_operation_ids == set()


def _step_ctx() -> SandboxProcessContext:
    ctx = SandboxProcessContext(
        patch={},
        workdir="/tmp",
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        runtime_identity="runtime-1",
    )
    ctx.current_step_id = StepId("step-1")
    ctx.current_deadline_at = 30.0
    ctx.trace_context = "trace-parent-abc"
    return ctx


def test_build_syscall_request_carries_deadline_and_trace_context() -> None:
    ctx = _step_ctx()

    message = build_syscall_request(
        ctx,
        operation_id="operation-9",
        name="tool.answer",
        args={"question": "life"},
    )

    assert message == {
        "type": "syscall_request",
        "operation_id": "operation-9",
        "step_id": StepId("step-1"),
        "deadline_at": 30.0,
        "name": "tool.answer",
        "tool_name": None,
        "invocation_key": None,
        "tool_effect": None,
        "arguments": {"question": "life"},
        "trace_context": "trace-parent-abc",
        "resolved_file_writes": [],
    }


@pytest.mark.anyio
async def test_handle_syscall_accepts_message_with_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[SandboxSyscallRequest] = []

    class Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            received.append(request)
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del step_id, deadline_at, writes

    async def capture(
        _process: object, message: dict[str, object], *, deadline: LocalDeadline
    ) -> None:
        del message, deadline

    process = _Process(runtime_identity="runtime-1", handler=Handler())
    monkeypatch.setattr(process_ipc, "send", capture)

    message = build_syscall_request(
        _step_ctx(),
        operation_id="operation-2",
        name="tool.answer",
        args={"question": "life"},
    )

    await process_ipc.handle_syscall(process, message)

    assert len(received) == 1
    assert received[0].deadline_at == OccurredAt(30.0)
    assert received[0].name == "tool.answer"


def _resolved_write_wire(operation_id: str) -> dict[str, object]:
    return {
        "operation_id": operation_id,
        "op_name": "file.unlink",
        "path": "/workdir/gone.txt",
        "before_status": "captured",
        "before_text": "gone soon",
        "after_status": "absent",
        "after_text": None,
    }


@pytest.mark.anyio
async def test_handle_syscall_carries_resolved_writes_to_the_third_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolved write riding this message reaches the Host's
    third `OnSyscallCallback` capability before the syscall itself is even
    dispatched -- surviving whatever happens to the sandbox process next
    (including a kill) is exactly this call already having returned.
    """
    carried: list[tuple[StepId, OccurredAt, tuple[CapturedFileWrite, ...]]] = []

    class Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            carried.append((step_id, deadline_at, writes))

    async def capture(
        _process: object, message: dict[str, object], *, deadline: LocalDeadline
    ) -> None:
        del message, deadline

    process = _Process(runtime_identity="runtime-1", handler=Handler())
    monkeypatch.setattr(process_ipc, "send", capture)

    await process_ipc.handle_syscall(
        process,
        {
            "type": "syscall_request",
            "operation_id": "operation-2",
            "step_id": "step-1",
            "deadline_at": 30.0,
            "name": "tool.answer",
            "arguments": {},
            "trace_context": None,
            "resolved_file_writes": [_resolved_write_wire("write-1")],
        },
    )

    assert len(carried) == 1
    step_id, deadline_at, writes = carried[0]
    assert step_id == StepId("step-1")
    assert deadline_at == OccurredAt(30.0)
    assert len(writes) == 1
    assert writes[0].operation_id == OperationId("write-1")
    assert writes[0].after_status is not None


@pytest.mark.anyio
async def test_handle_syscall_refuses_an_unresolved_carried_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A still-pending entry must never be carried early; a peer
    that tries is a defect in the sandbox-side eligibility check, surfaced
    here rather than silently accepted.
    """
    del monkeypatch
    process = _Process(runtime_identity="runtime-1", handler=None)

    unresolved = _resolved_write_wire("write-1")
    unresolved["after_status"] = None

    with pytest.raises(ValueError) as excinfo:
        await process_ipc.handle_syscall(
            process,
            {
                "type": "syscall_request",
                "operation_id": "operation-2",
                "step_id": "step-1",
                "deadline_at": 30.0,
                "name": "tool.answer",
                "arguments": {},
                "trace_context": None,
                "resolved_file_writes": [unresolved],
            },
        )

    assert "unresolved" in str(excinfo.value)


@pytest.mark.anyio
async def test_handle_syscall_missing_deadline_raises_precise_error() -> None:
    # A3: a syscall_request lacking deadline_at fails with a precise ValueError
    # (naming the function, field, operation_id, runtime identity) — never a bare
    # KeyError that surfaces only as "error='deadline_at'" in a warning.
    process = _Process(runtime_identity="runtime-77", handler=None)

    with pytest.raises(ValueError) as excinfo:
        await process_ipc.handle_syscall(
            process,
            {
                "type": "syscall_request",
                "operation_id": "operation-5",
                "step_id": "step-1",
                "name": "tool.answer",
                "arguments": {},
                "trace_context": None,
            },
        )

    message = str(excinfo.value)
    assert "handle_syscall" in message
    assert "deadline_at" in message
    assert "operation-5" in message
    assert "runtime-77" in message


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("block_deadline", "expected"), [(35.0, 35.0), (20.0, 30.0), (None, 30.0)]
)
async def test_a_reply_is_delivered_for_as_long_as_its_block_is_awaited(
    monkeypatch: pytest.MonkeyPatch, block_deadline: float | None, expected: float
) -> None:
    sent: list[object] = []

    class Handler:
        async def __call__(self, request):
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=42)),
            )

    async def capture(process, message, *, deadline):
        sent.append(message)
        assert deadline.monotonic_at == expected

    monkeypatch.setattr(process_ipc.time, "time", lambda: 0.0)
    monkeypatch.setattr(process_ipc.anyio, "current_time", lambda: 0.0)
    monkeypatch.setattr(process_ipc, "send", capture)
    process = _Process(handler=Handler(), deadline=block_deadline)
    await process_ipc.handle_syscall(
        process,
        {
            "operation_id": "operation-1",
            "step_id": "step-1",
            "deadline_at": 30.0,
            "name": "tool.answer",
            "arguments": {},
        },
    )
    assert len(sent) == 1
