"""Behavior tests for SuspendTool (SPT-01 ~ SPT-04).

suspend() requests a step-boundary park through the ``task_suspend`` kernel op
before raising SuspendSignal to unwind the step. The execution loop commits
the step before persisting the lifecycle transition.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from perdura.abi.execution.sandbox import SuspendSignal
from perdura.abi.tool.specification import CallableExecutionKind, ToolResultEmission
from perdura.plugins.builtin.primitives.primitives import SuspendTool


def _make_ctx() -> tuple[MagicMock, list[tuple[str, object]]]:
    calls: list[tuple[str, object]] = []

    async def _sys_call(op: str, args: object = None) -> dict[str, str]:
        calls.append((op, args))
        return {"status": "suspend_requested", "task_id": "task-1"}

    ctx = MagicMock()
    ctx.sys_call = _sys_call
    return ctx, calls


class TestSuspendToolContract:
    def test_spt01_declares_kernel_call_over_run_suspend(self) -> None:
        """SPT-01: suspend declares KERNEL_CALL routing through task_suspend."""
        execution = SuspendTool().spec.execution
        assert execution is not None
        assert execution.kind is CallableExecutionKind.KERNEL_CALL
        assert execution.kernel_ops == frozenset({"run.suspend"})

    def test_spt02_signature_is_async(self) -> None:
        """SPT-02: the crossing makes suspend async in its public contract."""
        assert SuspendTool().spec.signature.startswith("await suspend(")

    def test_spt05_declares_no_visible_tool_result(self) -> None:
        """SPT-05: suspend emits no visible tool_result (task.waiting is the sole
        parked authority), so a parked task never self-wakes on its own ack."""
        assert SuspendTool().spec.result_emission is ToolResultEmission.SUPPRESS


class TestSuspendToolBehavior:
    @pytest.mark.asyncio
    async def test_spt03_crosses_kernel_then_raises_suspend_signal(self) -> None:
        """SPT-03: suspend requests the park, then unwinds the step."""
        ctx, calls = _make_ctx()
        tool = SuspendTool()
        tool.setup(ctx)
        with pytest.raises(SuspendSignal):
            await tool()

    @pytest.mark.asyncio
    async def test_spt04_boundary_request_recorded_before_unwind(self) -> None:
        """SPT-04: the kernel request happens before SuspendSignal is raised."""
        observed: list[str] = []

        async def _sys_call(op: str, args: object = None) -> dict[str, str]:
            del args
            observed.append(op)
            return {"status": "suspended", "task_id": "task-1"}

        ctx = MagicMock()
        ctx.sys_call = _sys_call
        tool = SuspendTool()
        tool.setup(ctx)
        with pytest.raises(SuspendSignal):
            await tool()
        # The op was invoked (recorded) before the exception unwound the call.
        assert observed == ["run.suspend"]

    @pytest.mark.asyncio
    async def test_a_timeout_crosses_the_kernel_with_the_park(self) -> None:
        ctx, calls = _make_ctx()
        tool = SuspendTool()
        tool.setup(ctx)
        with pytest.raises(SuspendSignal):
            await tool(timeout=1)
        assert calls == [("run.suspend", {"timeout_seconds": 1.0})]
        ctx.record_suspend_request.assert_called_once_with(timeout_seconds=1.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("timeout", [0, -1, float("inf"), True, "1"])
    async def test_a_timeout_that_is_not_a_positive_number_is_refused(
        self, timeout: object
    ) -> None:
        ctx, calls = _make_ctx()
        tool = SuspendTool()
        tool.setup(ctx)
        with pytest.raises(ValueError):
            await tool(timeout=timeout)
        assert calls == []
