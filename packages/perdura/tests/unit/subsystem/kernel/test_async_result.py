"""Behavior tests for the shared agent-facing AsyncResult surface."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call

import perdura.abi.tool.async_result as async_result_module
import pytest
from perdura.abi.execution.syscall import (
    OperationFailed,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.async_result import (
    AsyncResultMixin,
    HandleNotReady,
    PendingHandleReference,
    read_async_result,
)
from perdura.abi.tool.handle import (
    BaseHandle,
    HandleTool,
    ResultCapability,
    handle_states,
)
from perdura.abi.tool.handle_status import ResultState
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.results import KernelError
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleSpec,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from pydantic import Field


class _ResultHandle(AsyncResultMixin, ResultCapability, BaseHandle):
    contract = HandleSpec(
        handle_type="_ResultHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Await one test result.",
        visible_prefix="test.result",
        resource_type="test.result",
        identity_fields=("ref_id", "operation_id"),
        custom_methods=(),
        protocols=(
            AsyncResultProtocol(
                gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
            ),
        ),
    )

    ref_id: str = Field(default="", frozen=True)
    operation_id: str = Field(default="operation-1", frozen=True)


def _ctx(*, result: object, execution_mode: str = "agent_step") -> MagicMock:
    context = MagicMock()
    context.execution_mode = execution_mode
    context.sys_call = AsyncMock(return_value=result)
    return context


def _handle() -> _ResultHandle:
    return _ResultHandle(ref_id="ref-1")


async def test_a_declared_result_method_shares_readiness_without_a_state_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @builtin_handle
    class GoalHandle(ResultCapability, BaseHandle):
        operation_id: str = Field(frozen=True)

        contract = HandleSpec(
            handle_type="GoalHandle",
            tier=HandleDisclosureTier.CHAIN,
            description="Read one Context goal result.",
            visible_prefix="agents.create",
            resource_type="context",
            identity_fields=("operation_id",),
            protocols=(
                AsyncResultProtocol(
                    method=handle_method_contract(
                        "result",
                        description="Read the committed goal result.",
                        signature="async def result() -> object",
                        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                        return_kind=ToolReturnKind.VALUE,
                        gist=ToolGist.VALUE,
                        kernel_ops=frozenset({"operation.result.read"}),
                        result_authority=MessageAuthority.RUNTIME,
                    ),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        )

        class result(HandleTool):
            async def __call__(self) -> object:
                return await read_async_result(goal, operation_id="goal-1")

    context = _ctx(result=None)
    monkeypatch.setattr(async_result_module, "get_sandbox_ctx", lambda: context)
    goal = GoalHandle(operation_id="goal-1")
    assert {method.name for method in goal.contract.methods} == {"result", "state"}
    with pytest.raises(HandleNotReady):
        await goal.result()
    assert handle_states(goal).result is ResultState.PENDING
    context.sys_call.return_value = {
        "kind": "succeeded",
        "result": {"value": ["a.md", "b.md"]},
    }
    assert await goal.result() == ["a.md", "b.md"]
    assert handle_states(goal).result is ResultState.COMPLETED
    assert await goal.result() == ["a.md", "b.md"]


async def _get(handle: _ResultHandle) -> object:
    return await read_async_result(handle, operation_id="operation-1")


async def test_missing_operation_id_raises_handle_not_ready() -> None:
    handle = _ResultHandle(ref_id="ref-1", operation_id="")

    with pytest.raises(HandleNotReady, match="no operation_id") as raised:
        await handle.get()

    # A structurally unreadable Handle names no pending Handle, so an uncaught
    # one is an ordinary Step failure rather than a park.
    assert raised.value.handle is None
    assert handle.result_state is ResultState.PENDING


async def test_result_still_running_after_the_settle_window_preserves_the_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        async_result_module,
        "get_sandbox_ctx",
        lambda: _ctx(result=None),
    )
    handle = _handle()

    with pytest.raises(HandleNotReady):
        await _get(handle)

    assert handle.result_state is ResultState.PENDING
    assert handle.consumed is False


async def test_failed_result_leaves_a_complete_reference_carrying_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        async_result_module,
        "get_sandbox_ctx",
        lambda: _ctx(
            result={
                "kind": "failed",
                "error": {
                    "category": "external",
                    "code": "test_failure",
                    "developer": {"summary": "boom"},
                    "agent_sentence": "boom",
                    "details": {},
                },
            },
        ),
    )
    handle = _handle()

    with pytest.raises(OperationFailed, match="boom"):
        await _get(handle)

    assert handle.result_state is ResultState.COMPLETED
    assert handle.consumed is False


@pytest.mark.parametrize("outcome", ["cancelled", "timed_out"])
async def test_an_operation_stopped_on_purpose_owes_its_reader_nothing(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    monkeypatch.setattr(
        async_result_module,
        "get_sandbox_ctx",
        lambda: _ctx(
            result={
                "kind": outcome,
                "error": {
                    "category": "external",
                    "code": "test_stop",
                    "developer": {"summary": "stopped"},
                    "agent_sentence": "stopped",
                    "details": {},
                },
            },
        ),
    )
    handle = _handle()

    with pytest.raises(KernelError):
        await _get(handle)

    assert handle.result_state is ResultState.CANCELLED
    assert handle.consumed is False


async def test_successful_result_marks_done_and_projects_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        async_result_module,
        "get_sandbox_ctx",
        lambda: _ctx(
            result={
                "kind": "succeeded",
                "result": {"value": {"score": 10}},
            },
        ),
    )
    handle = _handle()

    result = await _get(handle)

    assert result == {"score": 10}
    assert handle.result_state is ResultState.COMPLETED
    assert handle.consumed is False


@pytest.mark.parametrize(
    ("execution_mode", "settle_seconds"), [("code", 0), ("agent_step", 5.0)]
)
async def test_get_reads_with_the_execution_mode_settle_window(
    monkeypatch: pytest.MonkeyPatch, execution_mode: str, settle_seconds: float
) -> None:
    context = _ctx(
        execution_mode=execution_mode,
        result={"kind": "succeeded", "result": {"value": "done"}},
    )
    monkeypatch.setattr(async_result_module, "get_sandbox_ctx", lambda: context)
    assert await _handle().get() == "done"
    context.sys_call.assert_awaited_once_with(
        "operation.result.read",
        {"operation_id": "operation-1", "settle_seconds": settle_seconds},
    )


async def test_managed_code_can_await_an_operation_result_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _ctx(
        execution_mode="code",
        result={"kind": "succeeded", "result": {"value": "done"}},
    )
    monkeypatch.setattr(async_result_module, "get_sandbox_ctx", lambda: context)

    assert await _handle() == "done"
    context.sys_call.assert_awaited_once_with(
        "operation.result.read",
        {"operation_id": "operation-1", "settle_seconds": None},
    )


async def test_cancelling_one_handle_wait_leaves_the_other_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _ctx(execution_mode="code", result=None)
    readers_started = asyncio.Event()
    release_result = asyncio.Event()

    async def read_result(
        _operation: str, args: dict[str, object]
    ) -> dict[str, object] | None:
        if args["settle_seconds"] == 0:
            return None
        if context.sys_call.await_count == 2:
            readers_started.set()
        await release_result.wait()
        return {"kind": "succeeded", "result": {"value": "done"}}

    context.sys_call.side_effect = read_result
    monkeypatch.setattr(async_result_module, "get_sandbox_ctx", lambda: context)
    handle = _handle()
    first = asyncio.ensure_future(handle)
    second = asyncio.ensure_future(handle)

    await asyncio.wait_for(readers_started.wait(), timeout=5)
    with pytest.raises(HandleNotReady, match="Await the Handle"):
        await handle.get()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release_result.set()
    assert await second == "done"
    assert context.sys_call.await_args_list == [
        call(
            "operation.result.read",
            {"operation_id": "operation-1", "settle_seconds": None},
        ),
        call(
            "operation.result.read",
            {"operation_id": "operation-1", "settle_seconds": None},
        ),
        call(
            "operation.result.read",
            {"operation_id": "operation-1", "settle_seconds": 0},
        ),
    ]


async def test_legacy_step_does_not_implicitly_read_an_awaited_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _ctx(execution_mode="agent_step", result=None)
    monkeypatch.setattr(async_result_module, "get_sandbox_ctx", lambda: context)

    with pytest.raises(TypeError, match="requires a managed Code runtime"):
        await _handle()

    context.sys_call.assert_not_awaited()


async def test_agent_step_pending_get_raises_handle_not_ready_naming_its_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _ctx(execution_mode="agent_step", result=None)
    monkeypatch.setattr(async_result_module, "get_sandbox_ctx", lambda: context)
    handle = _handle()

    with pytest.raises(HandleNotReady) as raised:
        await _get(handle)

    assert raised.value.handle == PendingHandleReference(
        handle_type="_ResultHandle", operation_id="operation-1"
    )
    assert handle.result_state is ResultState.PENDING
    assert handle.consumed is False
