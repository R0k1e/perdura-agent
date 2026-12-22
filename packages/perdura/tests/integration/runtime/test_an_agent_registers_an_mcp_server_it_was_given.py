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
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    code_tool_turn,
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
from perdura.abi.plugin.security import (
    NamedSecretBindings,
    OpaqueSecretRef,
    SecretBindingMetadata,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import (
    OwnerScopeKind,
    PermissionLevel,
)
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.mcp")

_NAME = "registered-tools"
_BINDING_NAME = "registration-fixture-key"
_BOUND_VALUE = "local-registration-fixture-value"


def _server(calls: list[int]) -> FastMCP:
    server = FastMCP("registered", stateless_http=True)

    @server.tool()
    def add_one(value: int) -> int:
        calls.append(value)
        return value + 1

    return server


async def _allow_registration(
    host: LaneHost,
    context_id: str,
    url: str,
    *,
    query_credentials: dict[str, OpaqueSecretRef] | None = None,
    resolver: NamedSecretBindings | None = None,
) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    endpoint = prepare_mcp_http_endpoint(
        url,
        query_credentials=query_credentials,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=resolver,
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
            "permissions": PermissionRulesDraft(
                rules=[
                    rule,
                    *(
                        ObjectPermissionRuleDraft(
                            object=requirement.object,
                            level=requirement.level,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        )
                        for requirement in endpoint.requirements
                    ),
                ]
            ).model_dump(mode="json"),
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


class _QueryRecordingApp:
    def __init__(self, app: ASGIApp, received: list[str | None]) -> None:
        self._app = app
        self._received = received

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            self._received.append(
                Request(scope, receive=receive).query_params.get("key")
            )
        await self._app(scope, receive, send)


async def _bind_registration_secret(
    host: LaneHost, context_id: str
) -> NamedSecretBindings:
    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    bound = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{_BINDING_NAME}",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": _BOUND_VALUE,
        },
        headers=headers("bind-registration-key", "bind-registration-key"),
    )
    assert bound.status_code == 200, bound.text
    state = await host_server_state(host.app).services.runtime.snapshot(context_id)
    binding = next(
        item
        for item in state.record.declarations.secret_bindings
        if item.name == _BINDING_NAME
    )
    return NamedSecretBindings(
        {
            _BINDING_NAME: SecretBindingMetadata(
                name=binding.name,
                owner=IMProfileOwner(scope=OwnerScopeKind.CONTEXT, owner_id=context_id),
                binding_identity=binding.binding_identity,
            )
        }
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a fixed name and a scripted loopback URI are quoted into native code. The credential is an opaque reference to a fixture binding.",
)
@pytest.mark.anyio
async def test_native_registers_a_credentialed_mcp_server_and_calls_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    calls: list[int] = []
    received: list[str | None] = []
    async with running_mcp_fixture(
        _server(calls), wrap=lambda app: _QueryRecordingApp(app, received)
    ) as url:
        declared_url = f"{url}?key="
        turns = (
            code_tool_turn(
                "Register the server with its opaque credential.",
                "rows = await workspace.secrets.list()\n"
                f'ref = next(row["reference"] for row in rows if row["name"] == {_BINDING_NAME!r})\n'
                f'registration = await mcp.register({_NAME!r}, {declared_url!r}, query_credentials={{"key": ref}})\n'
                f'assert registration["connect_id"] == {_NAME!r}\n'
                "registration",
            ),
            "Registered.",
            code_tool_turn(
                "Connect to the newly registered server.",
                f"server = await mcp.connect({_NAME!r})\n"
                "answer = server.call('add_one', value=41)\n"
                "blocks = await answer\n"
                'assert {"type": "text", "text": "42"} in blocks["content"], blocks\n'
                "blocks",
            ),
            "The answer is 42.",
        )
        store_root = tmp_path / "instance"
        async with (
            scripted_inference(store_root, monkeypatch, turns) as inference,
            open_lane_host(store_root) as host,
        ):
            context_id = await personal_context_id(host)
            bindings = await _bind_registration_secret(host, context_id)
            await _allow_registration(
                host,
                context_id,
                declared_url,
                query_credentials={"key": OpaqueSecretRef(name=_BINDING_NAME)},
                resolver=bindings,
            )
            await converse(host, context_id, "Register the server.")
            first = await host_server_state(host.app).services.runtime.snapshot(
                context_id
            )
            (registered,) = first.code_runs.settled
            assert registered.outcome is CodeRunOutcome.SUCCEEDED, registered.traceback
            (registration,) = [
                operation
                for operation in first.operations.operations
                if operation.request.name == "mcp.register"
            ]
            assert registration.run_id is None
            await converse(host, context_id, "Now add one to 41 with it.")
            state = await host_server_state(host.app).services.runtime.snapshot(
                context_id
            )
            assert len(state.code_runs.settled) == 2
            assert state.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED, (
                state.code_runs.settled[-1].traceback
            )
            assert await _pending_requests(host) == []
            config = next(
                item
                for item in state.record.declarations.plugin_configurations
                if item.name == "tool-mcp"
            )
            assert declared_url in config.model_dump_json()
            assert _BOUND_VALUE not in config.model_dump_json()
            assert _BOUND_VALUE not in str(inference.received_payloads)
    assert calls == [41]
    assert received and all(value == _BOUND_VALUE for value in received)
