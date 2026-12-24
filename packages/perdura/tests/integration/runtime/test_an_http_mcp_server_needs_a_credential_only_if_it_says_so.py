"""An operator-configured HTTP MCP server is judged by what it answers.

The servers here are real local HTTP servers, and each scenario is a real Agent
run whose code catches what ``mcp.connect`` raised and returns it, so what is
asserted is what the Agent's code was given and what the server received.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import create_test_http_app, http_app_token
from helpers.mcp_fixture import running_mcp_fixture, running_unauthorized_http_server
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    json_object,
    patch_context_permission_rules,
)
from mcp.server.fastmcp import FastMCP
from perdura.abi.json import JsonObject
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    OwnerScopeKind,
    PermissionLevel,
)
from perdura.sdk import ContextId as SDKContextIdentity
from perdura.sdk._generated.models import MCPServerConfig, McpTransport
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.mcp")

_SERVER_NAME = "local-tools"

_CONNECT_AND_CALL = f"""
listed = await mcp.list()
report = {{"status": [entry["status"] for entry in listed if entry["connect_id"] == {_SERVER_NAME!r}]}}
try:
    server = await mcp.connect({_SERVER_NAME!r})
except OperationFailed as error:
    report["refused"] = {{
        "code": error.error.code,
        "category": error.error.category.value,
        "details": error.error.details,
    }}
else:
    handle = server.call("add_one", value=41)
    report["blocks"] = await handle
"""

_RETURN_REPORT = execute_python_turn(
    "Returning what happened.", return_expression("report")
)


def _no_auth_server() -> FastMCP:
    server = FastMCP("credential-free", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        return value + 1

    return server


async def _observe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    level: PermissionLevel | None = PermissionLevel.READ_WRITE,
) -> JsonObject:
    store_root = tmp_path / "instance"
    responses: Sequence = (
        execute_python_turn("Connecting to the server.", _CONNECT_AND_CALL),
        _RETURN_REPORT,
    )
    endpoint = prepare_mcp_http_endpoint(
        url,
        query_credentials=None,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=None,
    )
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            token = http_app_token(app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=token
            ) as client:
                inference.hold_first_response()
                try:
                    created = (
                        await client.contexts.create(
                            ContextCreateRequest(
                                instructions="use a local HTTP MCP server",
                                spec=ContextCreateSpec(
                                    model_id=SCRIPTED_MODEL_ID,
                                    mcp_servers=[
                                        MCPServerConfig(
                                            name=_SERVER_NAME,
                                            transport=McpTransport.STREAMABLE_HTTP,
                                            url=url,
                                        )
                                    ],
                                ),
                            ),
                            idempotency_key=IdempotencyKey("local-http-mcp"),
                        )
                    ).unwrap()
                    async with httpx.AsyncClient(
                        base_url="http://perdura.test",
                        transport=transport,
                        headers={"Authorization": f"Bearer {token}"},
                    ) as operator:
                        if level is not None:
                            await patch_context_permission_rules(
                                operator,
                                str(created.context_id),
                                PermissionRulesDraft(
                                    rules=[
                                        ObjectPermissionRuleDraft(
                                            object=McpServerPermissionObject(
                                                instance_id=str(LOCAL_INSTANCE_ID),
                                                owner=IMProfileOwner(
                                                    scope=OwnerScopeKind.CONTEXT,
                                                    owner_id=str(created.context_id),
                                                ),
                                                name=_SERVER_NAME,
                                                endpoint_identity=endpoint.identity,
                                            ),
                                            level=level,
                                            lifetime=PermissionRuleLifetime.TASK,
                                        )
                                    ]
                                ),
                                idempotency_key=f"http-mcp-authority:{created.context_id}",
                            )
                finally:
                    inference.release_first_response()
                completion = await wait_for_store_completion(
                    store_root, SDKContextIdentity(created.context_id)
                )
                assert isinstance(completion, Success), completion
                run = completion.unwrap()
                assert run.status is RunOutcomeStatus.RETURNED, run
                return json_object(run.output, context="HTTP MCP run output")


@pytest.mark.anyio
async def test_a_credential_free_loopback_server_connects_and_answers_a_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[str | None] = []
    async with running_mcp_fixture(_no_auth_server(), received) as url:
        report = await _observe(tmp_path, monkeypatch, url)

    assert report["status"] == ["available"]
    assert "refused" not in report
    blocks = json_object(report["blocks"], context="MCP call result")
    content = blocks["content"]
    assert isinstance(content, list)
    assert {"type": "text", "text": "42"} in content
    assert received
    assert set(received) == {None}


@pytest.mark.anyio
async def test_a_server_answering_401_reports_that_it_needs_authorization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[str | None] = []
    async with running_unauthorized_http_server(received) as url:
        report = await _observe(tmp_path, monkeypatch, url)

    # This fixture actually answers every received HTTP request with 401.
    assert received
    assert set(received) == {None}
    assert "blocks" not in report
    refusal = json_object(report["refused"], context="HTTP MCP refusal")
    assert refusal["code"] == "mcp_authorization_required"
    assert refusal["category"] == "external"
    details = json_object(refusal["details"], context="HTTP MCP authorization status")
    assert details["connect_id"] == _SERVER_NAME
    assert details["status"] == "needs_authorization"


@pytest.mark.anyio
async def test_configured_server_connects_without_a_legacy_tool_object_grant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[str | None] = []
    async with running_mcp_fixture(_no_auth_server(), received) as url:
        report = await _observe(tmp_path, monkeypatch, url, None)

    assert "refused" not in report
    blocks = json_object(report["blocks"], context="configured MCP call")
    assert {"type": "text", "text": "42"} in blocks["content"]
    assert received and set(received) == {None}
