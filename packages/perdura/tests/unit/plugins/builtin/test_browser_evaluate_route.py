"""Public PageHandle route behavior across the sandbox Tool boundary."""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from contextlib import contextmanager
from types import FunctionType

import pytest
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.effect import ToolEffect
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.plugins.builtin.browser.browser import PageHandle


class _BrowserSandbox(ISandboxCtx):
    task_id = "browser-evaluate-task"
    namespace_ref = None
    tool_docs_snapshot = None
    workdir = "."
    private = ".perdura"
    timezone_name = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, JsonObject]] = []
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: object,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, args, result, duration_ms, error

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)

    async def sys_call(self, op: str, args: JsonObject | None = None) -> JsonValue:
        self.calls.append((op, args or {}))
        return {"value": {"ready": True}}

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        del path, sha256


@pytest.fixture(autouse=True)
def _tool_invoker() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


async def test_browser_evaluate_uses_declared_python_handler_route() -> None:
    sandbox = _BrowserSandbox()
    set_sandbox_ctx(sandbox)
    handle = PageHandle(
        browser_id="browser-route",
        page_id="page-route",
    )

    evaluate = handle.evaluate
    assert isinstance(evaluate, FunctionType)
    pending = evaluate("({ready: true})")
    assert inspect.isawaitable(pending)
    result = await pending

    assert result == {"ready": True}
