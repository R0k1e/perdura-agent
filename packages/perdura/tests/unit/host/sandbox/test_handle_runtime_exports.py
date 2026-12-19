"""Behavioral conformance for the ABI-owned handle author surface."""

import pytest
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import HandleProtocolKind
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.primitive.identities import ContextId


def test_kernel_and_plugins_share_one_abi_handle_base() -> None:
    context_id = ContextId("context-1")
    handles = (
        ChannelHandle(channel_id="c-1", owner_context_id=context_id),
        AgentHandle(context_id=context_id),
    )
    assert all(isinstance(handle, BaseHandle) for handle in handles)


def test_channel_and_context_handles_declare_their_separate_protocols() -> None:
    assert {protocol.kind for protocol in ChannelHandle.contract.protocols} == {
        HandleProtocolKind.MESSAGE_ENDPOINT,
        HandleProtocolKind.INTERACTION_ENDPOINT,
    }
    assert {protocol.kind for protocol in AgentHandle.contract.protocols} == {
        HandleProtocolKind.ASYNC_RESULT
    }


@pytest.mark.anyio
async def test_channel_state_is_a_local_json_projection() -> None:
    handle = ChannelHandle(
        channel_id="channel-1",
        owner_context_id=ContextId("context-1"),
        reply_to_message_id="message-1",
    )

    assert await handle.state() == {"reference": "present"}


@pytest.mark.anyio
async def test_declared_profile_projection_remains_behavioral() -> None:
    handle = IMConfiguredProfileHandle(
        platform="telegram",
        name="main",
        owner_context_id=ContextId("context-1"),
        inbound_supported=True,
        outbound_supported=True,
        attachment_supported=True,
    )

    result = await handle.state()

    assert result["reference"] == "present"
    assert result == {
        "reference": "present",
        "platform": "telegram",
        "name": "main",
        "runtime_status": "configured",
        "caps": "in,out,files",
    }
