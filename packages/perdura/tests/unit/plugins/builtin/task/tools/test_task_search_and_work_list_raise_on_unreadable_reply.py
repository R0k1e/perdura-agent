"""Context search distinguishes an empty result from an unreadable payload."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.primitive.identities import ContextId
from pydantic import ValidationError


def _search_tool(
    reply: object, monkeypatch: pytest.MonkeyPatch
) -> tuple[object, AsyncMock]:
    runtime = MagicMock()
    runtime.sys_call = AsyncMock(return_value=reply)
    set_sandbox_ctx(None)
    monkeypatch.setattr(
        "perdura.abi.tool.agent_handle.get_sandbox_ctx", lambda: runtime
    )
    return AgentHandle(context_id=ContextId("search-owner")).search, runtime.sys_call


@pytest.mark.asyncio
async def test_search_raises_when_items_is_not_a_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool, _sys_call = _search_tool({"items": "not-a-list"}, monkeypatch)

    with pytest.raises(ValidationError):
        await tool(query="q")


@pytest.mark.asyncio
async def test_search_raises_on_an_unreadable_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool, _sys_call = _search_tool({"items": ["not-an-object"]}, monkeypatch)

    with pytest.raises(ValidationError):
        await tool(query="q")


@pytest.mark.asyncio
async def test_search_returns_empty_only_when_items_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool, _sys_call = _search_tool({"items": []}, monkeypatch)

    assert await tool(query="q") == []


@pytest.mark.asyncio
async def test_search_preserves_every_valid_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {"step": 3, "code": "await mcp.call('logs')"},
        {"step": 5, "code": "await mcp.call('invoice')"},
    ]
    tool, _sys_call = _search_tool({"items": rows}, monkeypatch)

    assert await tool(query="logs") == rows


@pytest.mark.asyncio
async def test_search_rejects_a_blank_query_before_calling_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool, sys_call = _search_tool({"items": []}, monkeypatch)

    with pytest.raises(ValueError):
        await tool(query=" \n ")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plane", "row"),
    [
        (
            "code",
            {
                "context_id": "context-1",
                "step_id": "step-1",
                "step": 3,
                "intent": "fetch logs",
                "code": "await mcp.call('logs')",
                "mailbox": [],
            },
        ),
        (
            "mailbox",
            {
                "context_id": "context-1",
                "step_id": "step-1",
                "step": 3,
                "intent": "fetch logs",
                "code": "await mcp.call('logs')",
                "mailbox": [
                    {
                        "meta": {
                            "name": "communication.message_posted",
                            "at": "2026-11-10T00:00:00Z",
                        },
                        "data": {"text": "logs ready"},
                    }
                ],
            },
        ),
        (
            "observation",
            {
                "context_id": "context-1",
                "step_id": "step-1",
                "step": 3,
                "intent": "fetch logs",
                "code": "await mcp.call('logs')",
                "mailbox": [],
                "observation": [{"at": 40, "text": "logs rotated"}],
            },
        ),
    ],
)
async def test_search_preserves_each_plane_row(
    plane: str, row: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    tool, sys_call = _search_tool({"items": [row]}, monkeypatch)

    result = await tool(query="logs", plane=plane, limit=1)
    assert len(result) == 1
    assert result[0]["step"] == row["step"]
    assert result[0]["intent"] == row["intent"]
    assert result[0]["code"] == row["code"]
    if plane == "mailbox":
        assert result[0]["mailbox"] == [
            {
                "name": "communication.message_posted",
                "at": "2026-11-10T00:00:00Z",
                "gist": {"text": "logs ready"},
            }
        ]
    else:
        assert result[0]["mailbox"] == []
    if plane == "observation":
        assert result[0]["observation"] == row["observation"]
