"""Public configured-profile activation and discovery boundary contracts."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.gateway import (
    IMDiscoveredSession,
    IMProfileStatus,
)
from perdura.abi.plugin.im_activation_handle import IMActivationHandle
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.primitive.identities import ChannelId, ContextId, RunId


@pytest.fixture(autouse=True)
def _wire_handle_dispatch() -> Iterator[None]:
    # The direct invoker, not the bookkeeping one: these tests drive the handle
    # against a MagicMock context, which has none of the runtime-owned state
    # invoke_visible_tool_async requires, so it refuses before the call happens.
    set_sandbox_ctx(None)
    set_tool_invoker(direct_tool_invoker())
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


def _profile() -> IMConfiguredProfileHandle:
    return IMConfiguredProfileHandle(
        platform="telegram",
        name="ops-bot",
        owner_context_id=ContextId("context-activation"),
        runtime_status=IMProfileStatus.READY,
    )


def _context(result: object) -> MagicMock:
    context = MagicMock()
    context.context_id = ContextId("context-activation")
    context.run_id = RunId("run-activation")
    context.sys_call = AsyncMock(return_value=result)
    return context


@pytest.mark.anyio
async def test_activation_is_one_kernel_operation_returning_its_handle() -> None:
    address = {
        "operation_id": "handle:im-activation:context-activation:a1",
        "activation_id": "a1",
        "platform": "telegram",
        "name": "ops-bot",
        "waiting_for_first_message": True,
    }
    context = _context(address)
    set_sandbox_ctx(context)
    try:
        activation = (
            await _profile()
            .activate_for_context(chat_id="chat-7", greeting="Ready to chat.")
            .handle()
        )
    finally:
        set_sandbox_ctx(None)

    assert isinstance(activation, IMActivationHandle)
    assert (
        activation.operation_id,
        activation.activation_id,
        activation.platform,
        activation.name,
    ) == (address["operation_id"], "a1", "telegram", "ops-bot")
    context.sys_call.assert_awaited_once()


@pytest.mark.anyio
async def test_discovery_builds_handle_from_canonical_name() -> None:
    context = _context(
        [
            {
                "platform": "telegram",
                "name": "ops-bot",
                "session_id": "chat-7",
                "channel_id": None,
                "owner_context_id": None,
                "status": "discovered",
                "title": "Oncall",
                "display_name": "Ops",
            }
        ]
    )
    set_sandbox_ctx(context)
    try:
        sessions = await _profile().sessions()
    finally:
        set_sandbox_ctx(None)

    assert len(sessions) == 1
    assert sessions[0].session_id == "chat-7"
    assert sessions[0].name == "ops-bot"
    assert sessions[0].owner_context_id == ContextId("context-activation")


def _session_row(*, status: str, channel_id: ChannelId | None) -> dict[str, object]:
    return IMDiscoveredSession(
        platform="telegram",
        name="ops-bot",
        session_id="chat-7",
        channel_id=channel_id,
        owner_context_id=ContextId("context-activation")
        if channel_id is not None
        else None,
        status=status,
    ).model_dump(mode="json")


@pytest.mark.anyio
async def test_a_session_listed_as_attached_sends_without_a_second_attach() -> None:
    """IM-SES-001: an attached session's handle is usable as listed."""

    context = _context(
        [_session_row(status="attached", channel_id=ChannelId("channel-7"))]
    )
    set_sandbox_ctx(context)
    try:
        sessions = await _profile().sessions()
        assert isinstance(sessions, list)
        assert len(sessions) == 1
        session = sessions[0]
        assert isinstance(session, IMSessionHandle)
        context.sys_call = AsyncMock(
            return_value={"channel_id": "channel-7", "message_id": "message-9"}
        )
        sent = await session.send("hello")
    finally:
        set_sandbox_ctx(None)

    assert sent.message_id == "message-9"
    operation, arguments = context.sys_call.await_args.args
    assert operation == ChannelOperation.SEND.value
    assert arguments["channel_id"] == "channel-7"


@pytest.mark.anyio
async def test_a_session_listed_as_discovered_refuses_to_send() -> None:
    """IM-SES-001: a session not bound to this Context still needs attach()."""

    context = _context([_session_row(status="discovered", channel_id=None)])
    set_sandbox_ctx(context)
    try:
        sessions = await _profile().sessions()
        assert isinstance(sessions, list)
        assert len(sessions) == 1
        session = sessions[0]
        assert isinstance(session, IMSessionHandle)
        with pytest.raises(RuntimeError):
            await session.send("hello")
    finally:
        set_sandbox_ctx(None)


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [None, {"sessions": []}, ["not-a-row"]])
async def test_discovery_refuses_a_reply_it_cannot_read(reply: object) -> None:
    """IM-SES-002: an unreadable reply is an error, not an empty listing."""

    context = _context(reply)
    profile = _profile()
    set_sandbox_ctx(context)
    try:
        with pytest.raises(ValueError):
            await profile.sessions()
    finally:
        set_sandbox_ctx(None)


@pytest.mark.anyio
async def test_discovery_rejects_old_connection_name_alias() -> None:
    context = _context(
        [
            {
                "platform": "telegram",
                "connection_name": "ops-bot",
                "session_id": "chat-7",
            }
        ]
    )
    profile = _profile()
    set_sandbox_ctx(context)
    try:
        with pytest.raises(ValueError):
            await profile.sessions()
    finally:
        set_sandbox_ctx(None)
