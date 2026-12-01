"""Workspace secrets.list() raises when its reply cannot be read.

An unreadable reply must not look like an empty set of secret bindings.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.plugins.builtin.context.workspace_management import WorkspaceSecretsTool


@pytest.mark.asyncio
async def test_context_secret_list_raises_on_a_reply_it_cannot_read() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value=None)
    tool = WorkspaceSecretsTool()
    tool.setup(ctx)

    with pytest.raises(ValueError):
        await tool()


@pytest.mark.asyncio
async def test_context_secret_list_returns_opaque_bindings_when_readable() -> None:
    ctx = MagicMock()
    expected = [
        {
            "name": "alpha",
            "reference": {"name": "alpha"},
            "origin": {"context_id": "research", "revision": 3},
        },
        {
            "name": "beta",
            "reference": None,
            "origin": {"context_id": "parent", "revision": 2},
        },
    ]
    ctx.sys_call = AsyncMock(return_value=expected)
    tool = WorkspaceSecretsTool()
    tool.setup(ctx)

    assert await tool() == expected


@pytest.mark.asyncio
async def test_context_secret_list_refuses_non_object_rows() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value=["alpha"])
    tool = WorkspaceSecretsTool()
    tool.setup(ctx)

    with pytest.raises(ValueError):
        await tool()


@pytest.mark.asyncio
async def test_context_secret_list_returns_empty_only_for_an_empty_reply() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value=[])
    tool = WorkspaceSecretsTool()
    tool.setup(ctx)

    assert await tool() == []
