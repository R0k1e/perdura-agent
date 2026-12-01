"""IM mutations answer with the state they left.

Scenarios: IM-001-DISCONNECT-RETURNS-STATUS,
IM-002-SESSION-ATTACH-AND-DETACH-RETURN-THE-ATTACHMENT,
IM-003-THE-DECLARATION-MATCHES-THE-VALUE.

No other test drives ``IMSessionHandle.attach/detach`` or
``IMConfiguredProfileHandle.disconnect`` through the handle; only the kernel
operation edge is substituted here.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from helpers.direct_tool_invoker import direct_tool_invoker
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.tool.specification import ToolReturnKind
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.primitive.identities import ContextId


class _Ctx:
    context_id = ContextId("context-1")

    def __init__(self, results: list[object]) -> None:
        self._results = results
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def sys_call(self, op: str, args: dict[str, object] | None = None) -> object:
        self.calls.append((op, dict(args or {})))
        return self._results.pop(0)


@pytest.fixture(autouse=True)
def _invoker() -> Iterator[None]:
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


@pytest.mark.anyio
async def test_session_attach_and_detach_return_the_attachment_without_identifiers() -> (
    None
):
    set_sandbox_ctx(
        _Ctx(
            [
                {
                    "channel_id": "channel-1",
                    "owner_context_id": "context-1",
                    "status": "ready",
                },
                {"channel_id": None, "owner_context_id": None, "status": "discovered"},
            ]
        )
    )
    session = IMSessionHandle(
        owner_context_id=ContextId("context-1"),
        platform="telegram",
        name="main",
        session_id="chat-1",
    )

    attached = await session.attach()
    detached = await session.detach()

    assert attached == {"attached": True, "status": "ready"}
    assert detached == {"attached": False, "status": "discovered"}
    assert session.status == "discovered"


@pytest.mark.anyio
async def test_profile_disconnect_returns_the_status() -> None:
    ctx = _Ctx([{"platform": "telegram", "name": "main", "status": "disconnected"}])
    set_sandbox_ctx(ctx)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    returned = await profile.disconnect()

    assert returned == {"status": "disconnected"}
    assert [op for op, _args in ctx.calls] == ["im.disconnect"]


def test_the_session_declarations_agree_with_what_they_return() -> None:
    methods = {
        method.name: method
        for method in IMSessionHandle.contract.methods
        if method.name in {"attach", "detach"}
    }

    assert set(methods) == {"attach", "detach"}
    for method in methods.values():
        assert method.return_kind is ToolReturnKind.VALUE
        assert method.signature.endswith("-> IMSessionAttachmentDict")
