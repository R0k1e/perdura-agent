"""Behavior tests for observation and history capabilities.

observe reads a runtime object's WORK CONTENT (reasoning/output) — non-blocking,
non-consuming — distinct from state() (status statistics) and get() (terminal
result). History independently reads bounded past content. These tests pin the
shared capability surfaces and agent_observe behavior, not exact payloads.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.abi.tool import observe as observe_module
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.observe import agent_observe


def _ctx_returning(value: object) -> MagicMock:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value=value)
    return ctx


@pytest.mark.anyio
async def test_agent_observe_returns_content_dict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _ctx_returning({"current_reasoning": "thinking", "step_count": 3})
    monkeypatch.setattr(observe_module, "get_sandbox_ctx", lambda: ctx)
    handle = MagicMock(spec=BaseHandle)

    result = await agent_observe(
        handle, kernel_op="task_history", payload={"task_id": "t1"}
    )

    assert result == {"current_reasoning": "thinking", "step_count": 3}


@pytest.mark.anyio
async def test_agent_observe_applies_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _ctx_returning({"steps": [1, 2, 3]})
    monkeypatch.setattr(observe_module, "get_sandbox_ctx", lambda: ctx)
    handle = MagicMock(spec=BaseHandle)

    result = await agent_observe(
        handle,
        kernel_op="task_history",
        payload={},
        project=lambda content: {"recent_steps": len(content["steps"])},
    )

    assert result == {"recent_steps": 3}


@pytest.mark.anyio
async def test_agent_observe_non_dict_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx_returning("not a dict")
    monkeypatch.setattr(observe_module, "get_sandbox_ctx", lambda: ctx)
    handle = MagicMock(spec=BaseHandle)

    with pytest.raises(RuntimeError, match="non-dict"):
        await agent_observe(handle, kernel_op="task_history", payload={})
