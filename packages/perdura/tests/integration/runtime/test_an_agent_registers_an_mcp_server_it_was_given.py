"""An Agent adds an HTTP MCP server it was given and uses it without asking again.

Each case drives a temporary Instance over the public HTTP boundary with scripted
inference and a real local HTTP MCP server. The Personal Agent holds one continuing rule for the exact owner, server name
and prepared HTTP endpoint. Registration and the later connection use that
same canonical object without adding another approval.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from mcp.server.fastmcp import FastMCP
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.sdk import (
    OwnerScopeKind,
    PermissionLevel,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.mcp")

_NAME = "registered-tools"


def _server(calls: list[int]) -> FastMCP:
    server = FastMCP("registered", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        calls.append(value)
        return value + 1

    return server


async def _allow_registration(host: LaneHost, context_id: str, url: str) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    endpoint = prepare_mcp_http_endpoint(
        url,
        query_credentials=None,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=None,
    )
    rule = ObjectPermissionRuleDraft(
        object=McpServerPermissionObject(
            instance_id=str(LOCAL_INSTANCE_ID),
            owner=IMProfileOwner(scope=OwnerScopeKind.CONTEXT, owner_id=context_id),
            name=_NAME,
            endpoint_identity=endpoint.identity,
        ),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
    )
    changed = await host.http.patch(
        path,
        json={
            "expected_revision": current.json()["revision"],
            "permissions": PermissionRulesDraft(rules=[rule]).model_dump(mode="json"),
        },
        headers=headers("allow-registration", "allow-registration"),
    )
    assert changed.status_code == 200, changed.text


async def _run_phase(host: LaneHost, context_id: str, run_id: str) -> str:
    runs = await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
    assert runs.status_code == 200, runs.text
    (run,) = [item for item in runs.json()["items"] if item["inference_id"] == run_id]
    return str(run["phase"])


async def _pending_requests(host: LaneHost) -> list[object]:
    attention = await host.http.get("/ui-api/v1/attention")
    assert attention.status_code == 200, attention.text
    pending = attention.json()["pending_requests"]
    assert isinstance(pending, list)
    return pending


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The generated registration interpolates a fixed server name and scripted loopback URL; the server is already provided by the fixture, not installed.",
)
@pytest.mark.anyio
async def test_a_registered_server_is_connected_and_called_from_the_next_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    async with running_mcp_fixture(_server(calls)) as url:
        turns = (
            execute_python_turn(
                "Registering the server.",
                f"await mcp.register({_NAME!r}, {url!r})\n" + return_expression(),
            ),
            execute_python_turn(
                "Calling the registered server.",
                f"server = await mcp.connect({_NAME!r})\n"
                "answer = server.call('add_one', value=41)\n"
                "await answer\n" + return_expression(),
            ),
        )
        store_root = tmp_path / "instance"
        async with (
            scripted_inference(store_root, monkeypatch, turns),
            open_lane_host(store_root) as host,
        ):
            context_id = await personal_context_id(host)
            await _allow_registration(host, context_id, url)
            registered = await converse(host, context_id, f"Use my server at {url}")
            used = await converse(host, context_id, "Now add one to 41 with it")

            phases = [
                await _run_phase(host, context_id, run_id)
                for run_id in (registered, used)
            ]
            pending = await _pending_requests(host)

    assert phases == [RunPhase.SUCCEEDED.value, RunPhase.SUCCEEDED.value]
    assert calls == [41]
    assert pending == []
