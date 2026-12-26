"""A Context's own secret reaches its MCP server as an owned default.

The server is a real local HTTP MCP server that records the Authorization header
it received. Each scenario is a real Agent conversation in a workspace that
binds its own secret and declares the server naming it; the Agent's code holds
what it was given, and the Host side checks what the server received and that
the Context posted no approval card. A stored rule against the secret refuses it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    post_directed_message,
    run_steps,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.recorded_step import RecordedStep
from mcp.server.fastmcp import FastMCP
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.permission import PermissionLevel
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId, LogPosition

pytestmark = pytest.mark.anyio

_SERVER_NAME = "owned-tools"
_BINDING_NAME = "OWNED_TOOLS_BINDING"
_BOUND_HEADER = "Bearer context-owned-mcp-value"

_CONNECT_AND_CALL = execute_python_turn(
    "Connect to the server and call it.",
    f"""
server = await mcp.connect({_SERVER_NAME!r})
handle = server.call("add_one", value=41)
blocks = await handle
assert {{"type": "text", "text": "42"}} in blocks["content"], blocks
""",
)

_FINISH = "Called."


def _server() -> FastMCP:
    server = FastMCP("owned-secret", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        return value + 1

    return server


async def _bind_secret(host: LaneHost, context_id: str) -> str:
    """Bind the workspace's own secret and return its binding identity."""

    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    bound = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{_BINDING_NAME}",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": _BOUND_HEADER,
        },
        headers=headers("bind-owned-secret", "bind-owned-secret"),
    )
    assert bound.status_code == 200, bound.text
    state = await view_context(host_server_state(host.app).services.runtime, context_id)
    (binding,) = (
        item
        for item in state.record.declarations.secret_bindings
        if item.name == _BINDING_NAME
    )
    return str(binding.binding_identity)


async def _declare_server(host: LaneHost, context_id: str, url: str) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    declared = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "values": {
                "servers": [
                    {
                        "name": _SERVER_NAME,
                        "transport": "streamable-http",
                        "url": url,
                        "headers": {
                            "Authorization": {
                                "kind": "opaque_secret_ref",
                                "name": _BINDING_NAME,
                            }
                        },
                    }
                ]
            },
            "removals": [],
        },
        headers=headers("declare-owned-server", "declare-owned-server"),
    )
    assert declared.status_code == 200, declared.text


async def _grant(
    host: LaneHost, context_id: str, url: str, secret_rule: dict[str, object] | None
) -> None:
    """Allow the server object alone, plus an optional rule on the secret."""

    owner = {"scope": "context", "owner_id": context_id}
    endpoint = prepare_mcp_http_endpoint(
        url,
        query_credentials=None,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=None,
    )
    rules: list[dict[str, object]] = [
        {
            "object": {
                "kind": "mcp_server",
                "instance_id": str(LOCAL_INSTANCE_ID),
                "owner": owner,
                "name": _SERVER_NAME,
                "endpoint_identity": endpoint.identity,
            },
            "level": "read_write",
            "lifetime": "continuing",
        }
    ]
    if secret_rule is not None:
        rules.append(secret_rule)
    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    granted = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "permissions": {"rules": rules},
        },
        headers=headers("grant-owned-server", "grant-owned-server"),
    )
    assert granted.status_code == 200, granted.text


def _approval_requests(state: ContextView) -> list[ApprovalRequest]:
    return [
        message.content.request
        for message in state.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


async def _workspace_with_server(
    host: LaneHost, url: str, *, refuse_secret: bool
) -> str:
    workspace = await permitted_workspace_context(host)
    binding = await _bind_secret(host, workspace)
    await _declare_server(host, workspace, url)
    await _grant(
        host,
        workspace,
        url,
        {
            "object": {
                "kind": "secret_binding",
                "instance_id": str(LOCAL_INSTANCE_ID),
                "owner": {"scope": "context", "owner_id": workspace},
                "name": _BINDING_NAME,
                "binding_identity": binding,
            },
            "level": "none",
            "lifetime": "continuing",
        }
        if refuse_secret
        else None,
    )
    return workspace


async def _converse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turn: object,
    received: list[str | None],
) -> tuple[list[RecordedStep], int, str]:
    store_root = tmp_path / "instance"
    async with running_mcp_fixture(_server(), received) as url:
        async with scripted_inference(store_root, monkeypatch, (turn, _FINISH)):
            async with open_lane_host(store_root) as host:
                workspace = await _workspace_with_server(host, url, refuse_secret=False)
                run_id = await converse(host, workspace, "Use the owned server.")
                steps = await run_steps(host, workspace, run_id)
                runtime = host_server_state(host.app).services.runtime
                page = await runtime.read_after(
                    ContextId(workspace), LogPosition(0), limit=500
                )
                serialized = json.dumps(
                    [message.model_dump(mode="json") for _, _, message in page],
                    sort_keys=True,
                )
                state = await view_context(runtime, workspace)
                return steps, len(_approval_requests(state)), serialized


async def test_the_contexts_own_secret_connects_and_calls_without_an_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[str | None] = []
    steps, cards, committed_log = await _converse(
        tmp_path, monkeypatch, _CONNECT_AND_CALL, received
    )

    # The Agent's own code held the call's assertions.
    assert steps[0].error is None, steps[0]
    assert received
    assert set(received) == {_BOUND_HEADER}
    assert cards == 0
    # The committed Context log records the opaque session without the secret.
    assert "mcp.connect" in committed_log
    assert "session_id" in committed_log
    assert _BOUND_HEADER not in committed_log


async def test_a_stored_none_on_the_contexts_own_secret_refuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal names the rule, and nothing reaches the server."""

    received: list[str | None] = []
    store_root = tmp_path / "instance"
    async with (
        running_mcp_fixture(_server(), received) as url,
        scripted_inference(store_root, monkeypatch, (_CONNECT_AND_CALL, _FINISH)),
        open_lane_host(store_root) as host,
    ):
        workspace = await _workspace_with_server(host, url, refuse_secret=True)
        await post_directed_message(host, workspace, "Use the owned server.")
        state = await wait_for_context_state(
            host_server_state(host.app),
            context_id=workspace,
            predicate=lambda current: bool(_approval_requests(current)),
            what="the refusal of the forbidden secret",
        )
        (request,) = _approval_requests(state)
        rule = next(
            item
            for item in state.record.declarations.permissions.rules
            if item.level is PermissionLevel.NONE
        )
        assert [block.rule_id for block in request.blocks] == [rule.id]
    assert received == []
