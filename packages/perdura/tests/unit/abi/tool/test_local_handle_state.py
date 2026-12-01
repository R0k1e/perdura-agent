from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.json_narrowing import as_dict
from perdura.abi.context import ContextGoalStatus
from perdura.abi.plugin.events import MsgActionSpec, TimerEverySource
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.communication_message import CommunicationMessageHandle
from perdura.plugins.builtin.events.events import EventSubscriptionHandle
from perdura.plugins.builtin.shell.driver import ShellInvocationHandle
from perdura.primitive.identities import ContextId, OperationId


@pytest.mark.anyio
async def test_a_clipped_list_state_field_stays_a_list() -> None:
    handle = ShellInvocationHandle(
        operation_id=OperationId("handle:shell:job-1:inv-1"),
        invocation_id="inv-1",
        command=("bash", "-c", "printf out"),
        session_id="session-1",
    )

    details = await handle.state()

    assert details["command"] == ["bash", "-c", "printf out"]


@pytest.mark.anyio
async def test_an_agent_state_distinguishes_paused_scheduling_from_pending_goal() -> (
    None
):
    child = AgentHandle(
        context_id=ContextId("child"),
        goal="Write a report",
        paused=True,
        goal_status=ContextGoalStatus.PENDING,
    )
    state = await child.state()
    assert state["goal"] == "Write a report"
    assert state["status"] == "pending"
    assert state["paused"] is True
    child.paused = False
    resumed = await child.state()
    assert resumed["status"] == "pending"
    assert resumed["paused"] is False


@pytest.mark.anyio
async def test_printing_an_agent_preserves_its_distinguishing_goal() -> None:
    first = AgentHandle(context_id=ContextId("first"), goal="First report")
    second = AgentHandle(context_id=ContextId("second"), goal="Second report")
    assert str(first) == repr(first)
    assert str(first) != str(second)


@pytest.mark.anyio
async def test_agent_history_retains_the_code_and_step_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "context_id": "child",
            "n": 1,
            "items": [
                {
                    "step_id": "opaque",
                    "step": 1,
                    "code": "return 7",
                    "status": "completed",
                }
            ],
        }
    )
    monkeypatch.setattr("perdura.abi.tool.agent_handle.get_sandbox_ctx", lambda: ctx)
    child = AgentHandle(context_id=ContextId("child"))
    result = await child.history()
    assert result == {
        "n": 1,
        "items": [{"step": 1, "code": "return 7", "status": "completed"}],
    }


@pytest.mark.anyio
async def test_agent_search_keeps_message_content_with_its_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "items": [
                {
                    "context_id": "child",
                    "step_id": "opaque",
                    "step": 1,
                    "code": "return 7",
                    "mailbox": [
                        {
                            "meta": {
                                "name": "communication.message_posted",
                                "at": "2026-11-10T00:00:00Z",
                                "source": {"endpoint_id": "opaque"},
                            },
                            "data": {"text": "The report is ready."},
                        }
                    ],
                }
            ]
        }
    )
    monkeypatch.setattr("perdura.abi.tool.agent_handle.get_sandbox_ctx", lambda: ctx)
    child = AgentHandle(context_id=ContextId("child"))
    result = await child.search("report")
    assert result == [
        {
            "step": 1,
            "code": "return 7",
            "mailbox": [
                {
                    "name": "communication.message_posted",
                    "at": "2026-11-10T00:00:00Z",
                    "gist": {"text": "The report is ready."},
                }
            ],
        }
    ]


@pytest.mark.anyio
async def test_message_state_exposes_content_reply_count_and_delivery() -> None:
    message = CommunicationMessageHandle(
        message_id="sent", text="Report ready", replies=2, delivery="delivered"
    )
    state = await message.state()
    assert state["text"] == "Report ready"
    assert state["replies"] == 2
    assert state["delivery"] == "delivered"


@pytest.mark.anyio
async def test_subscription_state_distinguishes_an_exhausted_source() -> None:
    subscription = EventSubscriptionHandle(
        subscription_id="timer",
        source=TimerEverySource(seconds=10, max_fires=2),
        action=MsgActionSpec(text="Check"),
        status="exhausted",
        fire_count=2,
    )
    state = await subscription.state()
    assert state["status"] == "exhausted"
    assert state["fire_count"] == 2
    assert as_dict(state["source"], description="subscription source")["max_fires"] == 2
