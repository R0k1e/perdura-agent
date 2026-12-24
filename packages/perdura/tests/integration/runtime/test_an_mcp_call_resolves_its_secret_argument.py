"""An MCP call's arguments are a declared secret input, filled at the boundary.

The server is a real local HTTP MCP server that records the arguments it was
called with. The Agent stores a secret and passes the reference it gets back as
a tool argument; the server must receive the value, and the Agent's own record
of the call must hold the reference.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_workspace_context, run_steps
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from mcp.server.fastmcp import FastMCP
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.mcp")]

_SERVER_NAME = "echo-tools"
_TOKEN = "mcp-boundary-token-value"  # pragma: allowlist secret

_CONNECT_AND_CALL = execute_python_turn(
    "Store a secret and pass it to the server.",
    f"""
ref = await workspace.secrets.store("collected_token", {_TOKEN!r})
server = await mcp.connect({_SERVER_NAME!r})
handle = server.call("echo", text=ref)
blocks = await handle
""",
)

_FINISH = execute_python_turn("Finish.", return_expression())


def _server(received: list[str]) -> FastMCP:
    server = FastMCP("echo", stateless_http=True)

    @server.tool()
    def echo(text: str) -> str:
        received.append(text)
        return "ok"

    return server


async def _declare_and_grant(host: LaneHost, context_id: str, url: str) -> None:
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
                    }
                ]
            },
            "removals": [],
        },
        headers=headers("declare-echo-server", "declare-echo-server"),
    )
    assert declared.status_code == 200, declared.text
    endpoint = prepare_mcp_http_endpoint(
        url,
        query_credentials=None,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=None,
    )
    permissions = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await host.http.get(permissions)
    assert current.status_code == 200, current.text
    granted = await host.http.patch(
        permissions,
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
                        "level": "read_write",
                        "lifetime": "continuing",
                    }
                ]
            },
        },
        headers=headers("grant-echo-server", "grant-echo-server"),
    )
    assert granted.status_code == 200, granted.text


async def test_a_secret_reference_in_a_call_argument_reaches_the_server_as_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[str] = []
    async with running_mcp_fixture(_server(received)) as url:
        async with scripted_inference(
            tmp_path / "instance", monkeypatch, (_CONNECT_AND_CALL, _FINISH)
        ):
            async with open_lane_host(tmp_path / "instance") as host:
                workspace = await permitted_workspace_context(host)
                await _declare_and_grant(host, workspace, url)
                run_id = await converse(host, workspace, "Call the echo server.")
                steps = await run_steps(host, workspace, run_id)

    assert steps[0].error is None, steps[0]
    assert received == [_TOKEN]
