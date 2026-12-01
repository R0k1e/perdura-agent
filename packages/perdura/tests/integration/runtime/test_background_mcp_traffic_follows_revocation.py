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
    run_steps,
)
from helpers.host_context_observation import PARK_PROGRAM, wait_for_parked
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
from perdura.kernel.communication.models import InteractionRequestContent
from starlette.responses import StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.mcp")]

_SERVER_NAME = "background-tools"

_CONNECT_AND_CALL = execute_python_turn(
    "Connect to the server and call it.",
    f"""
server = await mcp.connect({_SERVER_NAME!r})
handle = await server.call("add_one", value=41)
blocks = await handle.get()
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
        for message in snapshot.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and message.content.request.blocks
    ]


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
                run_id = str(parked.runs[-1].invocation.run_id)
                first = await run_steps(host, workspace, run_id)
                assert first[0]["error"] is None, first[0]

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
                steps = await run_steps(
                    host, workspace, str(parked.runs[-1].invocation.run_id)
                )
                assert steps[0]["error"] is None, steps[0]

                await _wait_for_streams(streams, 3)
                reached = len(streams)
                await _wait_for_streams(streams, reached + 2)

                snapshot = await state.services.runtime.snapshot(workspace)
                assert not [
                    message
                    for message in snapshot.communication.messages
                    if isinstance(message.content, InteractionRequestContent)
                    and isinstance(message.content.request, ApprovalRequest)
                ]


_CALL_AGAIN = execute_python_turn(
    "Call the server whose grant was revoked.",
    """
handle = await server.call("add_one", value=1)
await handle.get()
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
                first = await run_steps(
                    host, workspace, str(parked.runs[-1].invocation.run_id)
                )
                assert first[0]["error"] is None, first[0]
                assert calls == [41]

                # Keep the GET open so a reconnect cannot close the handle
                # before the explicit call checks the withdrawn grant.
                try:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await stream_started.wait()
                    await _set_server_level(host, workspace, url, "none")
                    denied_run = await converse(host, workspace, "Call again.")
                    blocks = await _blocking_approvals(state, workspace)
                    assert blocks, await run_steps(host, workspace, denied_run)
                finally:
                    release_stream.set()
                assert {block.object.kind for block in blocks[0]} == {"mcp_server"}
                assert calls == [41]
