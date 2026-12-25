"""Public-boundary fill of an OpaqueSecretRef at channel send and locator.fill."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.prepared_communication import prepared_native_channel
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.json import project_boundary_model
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.communication_message import send_to_channel
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
)
from perdura.plugins.builtin.browser.locator_chain import (
    dump_wire_arguments,
)
from perdura.plugins.builtin.browser.locator_replay import call_member
from perdura.plugins.builtin.browser.locator_surface import LOCATOR_MEMBERS

STORED = "provider-sees-this"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _direct_tool_invoker():
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


@pytest.mark.anyio
async def test_channel_send_stores_the_placeholder_and_returns_the_message_id(
    tmp_path,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    context = boundary.family
    channel_id = operator_channel_id(context.context_id)

    async def syscall(operation: str, payload):
        return await prepared_native_channel(
            boundary, ChannelOperation(operation), payload
        )

    ctx = MagicMock()
    ctx.sys_call = AsyncMock(side_effect=syscall)
    set_sandbox_ctx(ctx)
    ref = OpaqueSecretRef(name="api_token")

    handle = await send_to_channel(str(channel_id), ref)

    (operation, payload), _ = ctx.sys_call.call_args
    assert operation == ChannelOperation.SEND.value
    assert payload["text"] == project_boundary_model(ref)
    posted = context.state.communication.posted_message(handle.message_id)
    assert posted.content == TextMessageContent(
        kind=MessageContentKind.TEXT, text=str(ref)
    )
    assert posted.origin is not None
    assert posted.origin.context_id == boundary.template.context_id
    assert posted.origin.run_id == boundary.template.run_id
    assert posted.origin.step_id == boundary.template.step_id
    assert handle.message_id == str(posted.message_id)


@pytest.mark.anyio
async def test_locator_fill_types_the_value_the_boundary_filled() -> None:
    fill = next(member for member in LOCATOR_MEMBERS if member.name == "fill")
    seen: list[object] = []

    class _Locator:
        async def fill(self, **kwargs: object) -> None:
            seen.append(kwargs["value"])

    answer = await call_member(
        _Locator(),
        fill,
        chain=None,
        arguments=dump_wire_arguments({"value": STORED}),
        deadline=actor_test_deadline(),
    )

    assert seen == [STORED]
    assert answer == {"value": None}
