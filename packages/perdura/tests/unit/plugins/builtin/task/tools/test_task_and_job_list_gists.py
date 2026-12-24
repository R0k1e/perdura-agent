"""Workspace lists return the authorized Agent Handles."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.plugins.builtin.context.tools import WorkspaceListTool


@pytest.mark.asyncio
@pytest.mark.parametrize("include_archived", (False, True))
async def test_workspace_list_returns_authorized_handles(
    include_archived: bool,
) -> None:
    runtime = MagicMock()
    runtime.sys_call = AsyncMock(
        return_value={
            "items": [{"context_id": "workspace-1", "instructions": "Review"}]
        }
    )
    tool = WorkspaceListTool()
    tool.setup(runtime)
    handles = await tool(include_archived=include_archived)
    assert [handle.context_id for handle in handles] == ["workspace-1"]
    runtime.sys_call.assert_awaited_once_with(
        "workspace.list", {"include_archived": include_archived}
    )
