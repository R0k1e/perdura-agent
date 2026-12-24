"""A held MCP connection's own background traffic follows its Context's grant.

The server is a real local stateful HTTP MCP server whose server-to-client
stream ends every moment, so the SDK transport keeps reconnecting by itself.
The Agent connects once and then stays parked: nothing it does causes that
traffic. Revoking the Context's permission for the server object must stop the
next reconnect from reaching the server, and a later Agent connect is refused.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import (
    PARK_PROGRAM,
    wait_for_context_state,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from mcp.server.fastmcp import FastMCP
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.permission import AuthorizationBlock
from perdura.api.http.deps import HostServerState
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from starlette.responses import StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.mcp")]

_SERVER_NAME = "background-tools"

_CONNECT_AND_CALL = execute_python_turn(
    "Connect to the server and call it.",
    f"""
server = await mcp.connect({_SERVER_NAME!r})
handle = server.call("add_one", value=41)
blocks = await handle
assert {{"type": "text", "text": "42"}} in blocks["content"], blocks
""",
)
_PARK = execute_python_turn("Park.", PARK_PROGRAM)
_CONNECT_AGAIN = execute_python_turn(
    "Connect again.", f"server = await mcp.connect({_SERVER_NAME!r})"
)


class _EndingStreamApp:
    """Answer each server-to-client stream request with a stream that ends."""

    def __init__(self, app: ASGIApp, streams: list[float]) -> None:
        self._app = app
        self._streams = streams

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "GET":
            await self._app(scope, receive, send)
            return
        self._streams.append(time.monotonic())
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": b": end\n\n"})


def _server() -> FastMCP:
    server = FastMCP("background", stateless_http=False)

    @server.tool()
    def add_one(value: int) -> int:
        return value + 1

    return server


async def _declare_server(
    host: LaneHost, context_id: str, url: str, *, connect_timeout_ms: int | None = None
) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    server: dict[str, str | int] = {
        "name": _SERVER_NAME,
        "transport": "streamable-http",
        "url": url,
    }
    if connect_timeout_ms is not None:
        server["connect_timeout_ms"] = connect_timeout_ms
    declared = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "values": {"servers": [server]},
            "removals": [],
        },
        headers=headers("declare-background-server", "declare-background-server"),
    )
    assert declared.status_code == 200, declared.text


async def _set_server_level(
    host: LaneHost, context_id: str, url: str, level: str
) -> None:
    endpoint = prepare_mcp_http_endpoint(
        url,
        query_credentials=None,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=None,
    )
    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    changed = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "permissions": {
                "rules": [
                    {
                        "object": {
                            "kind": "mcp_server",
                            "instance_id": str(LOCAL_INSTANCE_ID),
                            "owner": {"scope": "context", "owner_id": context_id},
                            "name": _SERVER_NAME,
                            "endpoint_identity": endpoint.identity,
                        },
                        "level": level,
                        "lifetime": "continuing",
                    }
                ]
            },
        },
        headers=headers(f"server-{level}", f"server-{level}"),
    )
    assert changed.status_code == 200, changed.text


async def _blocking_approvals(
    state: HostServerState, context_id: str
) -> list[tuple[AuthorizationBlock, ...]]:
    snapshot = await state.services.runtime.snapshot(context_id)
    return [
        message.content.request.blocks
        for message in snapshot.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and message.content.request.blocks
    ]


def _assert_first_code_run_succeeded(parked: ContextState) -> None:
    first = parked.code_runs.settled[0]
    assert first.outcome is CodeRunOutcome.SUCCEEDED, first


async def _wait_for_streams(streams: list[float], count: int) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while len(streams) < count:
            await anyio.sleep(0.1)


async def test_revoking_the_server_grant_stops_its_background_reconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    streams: list[float] = []
    async with running_mcp_fixture(
        _server(), wrap=lambda app: _EndingStreamApp(app, streams)
    ) as url:
        turns = (_CONNECT_AND_CALL, _PARK, _CONNECT_AGAIN, _PARK)
        async with scripted_inference(tmp_path / "instance", monkeypatch, turns):
            async with open_lane_host(tmp_path / "instance") as host:
                workspace = await permitted_workspace_context(host)
                await _declare_server(host, workspace, url)

                state = host_server_state(host.app)
                await post_directed_message(host, workspace, "Use the server.")
                parked = await wait_for_parked(state, context_id=workspace)
                _assert_first_code_run_succeeded(parked)

                # The Agent is parked; the connection reconnects on its own.
                await _wait_for_streams(streams, 3)

                await _set_server_level(host, workspace, url, "none")
                await anyio.sleep(2.5)
                settled = len(streams)
                await anyio.sleep(3.5)
                assert len(streams) == settled

                await post_directed_message(host, workspace, "Connect again.")
                # The Agent's own next connect is refused with the revocation
                # that blocks it, and never reaches the server.
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not (blocks := await _blocking_approvals(state, workspace)):
                        await anyio.sleep(0.2)
                assert {block.object.kind for block in blocks[0]} == {"mcp_server"}
                assert len(streams) == settled


async def test_without_a_stored_rule_the_connection_keeps_its_traffic_unprompted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    streams: list[float] = []
    async with running_mcp_fixture(
        _server(), wrap=lambda app: _EndingStreamApp(app, streams)
    ) as url:
        turns = (_CONNECT_AND_CALL, _PARK)
        async with scripted_inference(tmp_path / "instance", monkeypatch, turns):
            async with open_lane_host(tmp_path / "instance") as host:
                workspace = await permitted_workspace_context(host)
                await _declare_server(host, workspace, url)

                state = host_server_state(host.app)
                await post_directed_message(host, workspace, "Use the server.")
                parked = await wait_for_parked(state, context_id=workspace)
                _assert_first_code_run_succeeded(parked)

                await _wait_for_streams(streams, 3)
                reached = len(streams)
                await _wait_for_streams(streams, reached + 2)

                snapshot = await state.services.runtime.snapshot(workspace)
                assert not [
                    message
                    for message in snapshot.communication.all_messages()
                    if isinstance(message.content, InteractionRequestContent)
                    and isinstance(message.content.request, ApprovalRequest)
                ]


_CALL_AGAIN = execute_python_turn(
    "Call the server whose grant was revoked.",
    """
handle = server.call("add_one", value=1)
await handle
""",
)


async def test_a_call_on_a_held_server_does_not_reach_it_after_its_grant_is_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    server = FastMCP("counted", stateless_http=False)

    @server.tool()
    def add_one(value: int) -> int:
        calls.append(value)
        return value + 1

    stream_started = anyio.Event()
    release_stream = anyio.Event()

    def hold_background_stream(app: ASGIApp) -> ASGIApp:
        async def serve(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http" or scope["method"] != "GET":
                await app(scope, receive, send)
                return

            async def events() -> AsyncIterator[bytes]:
                yield b": held\n\n"
                stream_started.set()
                await release_stream.wait()

            await StreamingResponse(events(), media_type="text/event-stream")(
                scope, receive, send
            )

        return serve

    async with running_mcp_fixture(server, wrap=hold_background_stream) as url:
        turns = (_CONNECT_AND_CALL, _PARK, _CALL_AGAIN, _PARK)
        async with scripted_inference(tmp_path / "instance", monkeypatch, turns):
            async with open_lane_host(tmp_path / "instance") as host:
                workspace = await permitted_workspace_context(host)
                await _declare_server(
                    host,
                    workspace,
                    url,
                    connect_timeout_ms=int(
                        2 * RUNTIME_OBSERVATION_BUDGET_SECONDS * 1000
                    ),
                )

                state = host_server_state(host.app)
                await post_directed_message(host, workspace, "Use the server.")
                parked = await wait_for_parked(state, context_id=workspace)
                _assert_first_code_run_succeeded(parked)
                assert calls == [41]

                # Keep the GET open so a reconnect cannot close the handle
                # before the explicit call checks the withdrawn grant.
                try:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await stream_started.wait()
                    await _set_server_level(host, workspace, url, "none")
                    await converse(host, workspace, "Call again.")
                    blocks = await _blocking_approvals(state, workspace)
                    assert blocks, (
                        await state.services.runtime.snapshot(workspace)
                    ).code_runs.settled
                finally:
                    release_stream.set()
                assert {block.object.kind for block in blocks[0]} == {"mcp_server"}
                assert calls == [41]


_CALL_AROUND_THE_BLOCK = f"""import asyncio

go_on = []
server = await mcp.connect({_SERVER_NAME!r})
await server.call("add_one", value=41)
await me.dashboard.send("Called.")
while not go_on:
    await asyncio.sleep(0.05)
try:
    await server.call("add_one", value=1)
    ended = "called"
except (OperationFailed, PermissionError):
    ended = "refused"
await me.dashboard.send(f"Then: {{ended}}")
"""
_CALL_AFTER_RESTART = f"""try:
    server = await mcp.connect({_SERVER_NAME!r})
    await server.call("add_one", value=2)
    ended = "called"
except (OperationFailed, PermissionError):
    ended = "refused"
await me.dashboard.send(f"Later: {{ended}}")
"""


def _said(state: ContextState, start: str) -> str | None:
    return next(
        (
            text
            for message in state.communication.all_messages()
            if (text := getattr(message.content, "text", "")).startswith(start)
        ),
        None,
    )


def _open_cards(state: ContextState) -> list[PostedCommunicationMessage]:
    return [
        message
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and message.content.request.waits_for_decision
        and state.communication.interaction_response_for(message.message_id) is None
    ]


async def _refused_for_the_server(host: LaneHost, context_id: str, start: str) -> None:
    """The call is refused; a card that names the blocked server may come first."""

    state = host_server_state(host.app)
    while True:
        seen = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda current: (
                bool(_open_cards(current)) or _said(current, start) is not None
            ),
            what="the call to meet the blocked server",
        )
        if (said := _said(seen, start)) is not None:
            assert said == f"{start} refused"
            return
        card = _open_cards(seen)[0]
        assert isinstance(card.content, InteractionRequestContent)
        assert isinstance(card.content.request, ApprovalRequest)
        kinds = {block.object.kind for block in card.content.request.blocks}
        assert kinds == {"mcp_server"}
        answered = await host.http.post(
            f"/api/v1/contexts/{context_id}/channels/messages/respond",
            json={
                "channel_id": str(card.channel_id),
                "reply_to_message_id": str(card.message_id),
                "response": {"intent": "approval", "decision": "deny"},
            },
            headers=headers(f"deny-{card.message_id}", f"deny-{card.message_id}"),
        )
        assert answered.status_code == 200, answered.text


async def test_a_blocked_server_refuses_running_code_and_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    server = FastMCP("counted", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        calls.append(value)
        return value + 1

    store = tmp_path / "instance"
    async with (
        running_mcp_fixture(server) as url,
        scripted_inference(store, monkeypatch, ["Noted."] * 8) as inference,
    ):
        for marker, code in (
            ("call-around", _CALL_AROUND_THE_BLOCK),
            ("go-on", "go_on.append(True)"),
            ("call-later", _CALL_AFTER_RESTART),
        ):
            inference.answer_when(marker, execute_python_turn("Run it.", code))
        async with open_lane_host(store) as host:
            workspace = await permitted_workspace_context(host)
            await _declare_server(host, workspace, url)
            await post_directed_message(host, workspace, "call-around")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace,
                predicate=lambda state: _said(state, "Called.") is not None,
                what="the first call",
            )
            await _set_server_level(host, workspace, url, "none")
            await post_directed_message(host, workspace, "go-on")
            await _refused_for_the_server(host, workspace, "Then:")
        async with open_lane_host(store) as host:
            await post_directed_message(host, workspace, "call-later")
            await _refused_for_the_server(host, workspace, "Later:")
        assert calls == [41]
