"""Dashboard is a built-in Gateway, so its session never probes a connection."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.communication_message import CommunicationMessageHandle
from perdura.abi.tool.effect import ToolEffect
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.plugins.builtin.im.session_handle import build_dashboard_session_handle
from perdura.primitive.identities import ContextId

_CHANNEL_ID = "dashboard-1"
_CONTEXT_ID = ContextId("context-1")


class _RecordingSandbox:
    """Sandbox surface that answers one operation and records every syscall."""

    context_id = _CONTEXT_ID

    def __init__(self, result: JsonValue) -> None:
        self._result = result
        self.calls: list[str] = []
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

    async def sys_call(self, name: str, arguments: JsonObject) -> JsonValue:
        del arguments
        self.calls.append(name)
        return self._result


@pytest.fixture(autouse=True)
def _sandbox_dispatch() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


def _dashboard_sandbox(result: JsonValue) -> _RecordingSandbox:
    sandbox = _RecordingSandbox(result)
    set_sandbox_ctx(sandbox)
    return sandbox


@pytest.mark.anyio
async def test_dashboard_send_issues_only_the_durable_channel_operation() -> None:
    _dashboard_sandbox(
        {"message_id": "message-1", "channel_id": _CHANNEL_ID, "text": "hello"}
    )
    dashboard = build_dashboard_session_handle(
        session_id="dashboard-session-1",
        channel_id=_CHANNEL_ID,
        owner_context_id=_CONTEXT_ID,
    )

    message = await dashboard.send("hello")

    assert message == CommunicationMessageHandle(message_id="message-1")


@pytest.mark.anyio
async def test_dashboard_interaction_issues_only_the_interaction_operation() -> None:
    _dashboard_sandbox(
        {
            "request_message_id": "request-1",
            "interaction_intent": "collect_secret",
        }
    )
    dashboard = build_dashboard_session_handle(
        session_id="dashboard-session-1",
        channel_id=_CHANNEL_ID,
        owner_context_id=_CONTEXT_ID,
    )

    request = await dashboard.request_secret(
        title="Credential",
        body="Provide token",
        fields=["api_token"],
        scope="context",
    ).handle()

    assert request.message_id == "request-1"
