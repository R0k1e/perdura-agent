from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.json_narrowing import as_dict
from perdura.abi.execution.context import ExecutionContextSettingsPatch
from perdura.abi.tool.specification import (
    ToolResultEmission,
)
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceConfigureTool,
    WorkspaceSettingsSchemaTool,
    WorkspaceSettingsTool,
)
from perdura.plugins.builtin.primitives.primitives import InfoTool
from perdura.primitive.identities import ContextId


def _tool(tool_type, ctx):
    tool = tool_type()
    tool.setup(ctx)
    return tool


def _make_ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value={})
    ctx.context_id = ContextId("research")
    return ctx


@pytest.mark.asyncio
async def test_context_settings_schema_uses_the_authorized_context_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    ctx.sys_call.return_value = {"fields": ["user_timezone", "default_model_id"]}

    result = as_dict(
        await _tool(WorkspaceSettingsSchemaTool, ctx)(),
        description="workspace.settings.schema",
    )

    assert result == {"fields": ["user_timezone", "default_model_id"]}


@pytest.mark.asyncio
async def test_context_settings_read_uses_the_authorized_context_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    ctx.sys_call.return_value = {
        "user_timezone": {"value": "UTC"},
        "revision": {"value": 4},
    }

    result = as_dict(
        await _tool(WorkspaceSettingsTool, ctx)(),
        description="workspace.settings.read",
    )

    assert result == {"user_timezone": "UTC", "revision": 4}


@pytest.mark.asyncio
async def test_context_settings_update_returns_the_context_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    ctx.sys_call.return_value = {"status": "committed", "revision": 5}
    patch = ExecutionContextSettingsPatch(user_timezone="UTC")

    result = as_dict(
        await _tool(WorkspaceConfigureTool, ctx)(patch, reason="use UTC"),
        description="workspace.settings.configure",
    )

    assert result == {"status": "committed", "revision": 5}


@pytest.mark.asyncio
async def test_context_settings_handle_rejects_a_non_object_kernel_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx()
    ctx.sys_call.return_value = []

    with pytest.raises(ValueError):
        await _tool(WorkspaceSettingsTool, ctx)()


def test_info_shows_its_page_as_step_output_not_as_a_mailbox_row() -> None:
    """INFO-PAGE-IS-THE-STEPS-OUTPUT: info mints no tool-result row."""

    assert InfoTool.contract.result_emission is ToolResultEmission.SUPPRESS
