"""What a sandbox keeps of an answer nobody reads, and of a message too long."""

from __future__ import annotations

import asyncio
import builtins
from collections.abc import Sequence
from pathlib import Path

import pytest
from helpers.sandbox_channel import SandboxMessage, sent_message
from perdura.infra.runtime.sandbox import syscall_bus
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.bootstrap_commands import dispatch_command
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.sandbox_channel import SandboxMessageTooLarge
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus, write_msg
from perdura.primitive.identities import ContextId, RunId, StepId

pytestmark = pytest.mark.contract_family("runtime.sandbox")


class _Sent:
    def __init__(self) -> None:
        self.messages: list[SandboxMessage] = []

    def put(self, parts: Sequence[bytes | memoryview]) -> None:
        self.messages.append(sent_message(parts))

    def flush(self) -> None:
        return None


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[SandboxProcessContext, _Sent]:
    sent = _Sent()
    context = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="messages",
        channel_writer=sent,
    )
    context.current_step_id = StepId("step")
    return context, sent


@pytest.mark.asyncio
async def test_a_value_that_arrives_as_its_read_is_cancelled_is_dropped(
    sandbox: tuple[SandboxProcessContext, _Sent],
) -> None:
    context, sent = sandbox
    namespace = TaskExecutionNamespace(context, kernel_ns={"__builtins__": builtins})
    read = asyncio.create_task(
        SandboxCtxBus(context).sys_call("operation.result.read", {"operation_id": "o"})
    )
    while not sent.messages:
        await asyncio.sleep(0)

    dispatch_command(
        {
            "type": "syscall_result",
            "operation_id": sent.messages[0]["operation_id"],
            "attachments": [b"value"],
        },
        context,
        namespace,
        asyncio.get_running_loop(),
    )
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read

    assert context.arrived_values == {}
    assert context.pending_syscalls == {}


def test_writes_with_too_much_text_stay_recorded_without_it(
    sandbox: tuple[SandboxProcessContext, _Sent], monkeypatch: pytest.MonkeyPatch
) -> None:
    context, sent = sandbox
    monkeypatch.setattr(syscall_bus, "MESSAGE_TEXT_LIMIT_BYTES", 1000)
    write = {
        "path": "/new",
        "before_status": "absent",
        "before_text": None,
        "after_status": "captured",
        "after_text": "x" * 2000,
        "after_sha256": "digest",
    }

    write_msg(context, {"type": "result", "file_writes": [write]})

    assert sent.messages == [
        {
            "type": "result",
            "file_writes": [
                {**write, "after_status": "over_threshold", "after_text": None}
            ],
        }
    ]
    with pytest.raises(SandboxMessageTooLarge):
        write_msg(context, {"type": "result", "text": "x" * 2000})


@pytest.mark.asyncio
async def test_a_call_too_long_to_send_fails_and_waits_for_nothing(
    sandbox: tuple[SandboxProcessContext, _Sent], monkeypatch: pytest.MonkeyPatch
) -> None:
    context, sent = sandbox
    monkeypatch.setattr(syscall_bus, "MESSAGE_TEXT_LIMIT_BYTES", 1000)

    with pytest.raises(SandboxMessageTooLarge):
        await SandboxCtxBus(context).sys_call("tool.call", {"text": "x" * 2000})

    assert sent.messages == []
    assert context.pending_syscalls == {}
