from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import cloudpickle
import pytest
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.granted_objects import granted
from helpers.mcp_sessions import FakeMcpSessionModule, invoke_prepared_mcp
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.secret_resolver import secret_resolver_from_mapping
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationOutcomeUnknown,
)
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.json import JsonValue
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.abi.plugin.mcp_runtime import MCPRuntimeServerConfig
from perdura.abi.plugin.mcp_tool_row import McpToolRow, mcp_call_signature
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.runtime_settings import MCPTextValue, McpTransport
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import HandleCompletionWithError, McpCallIdentity
from perdura.abi.tool.handle_status import ResultState, SessionState
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.app.plugin_host.runtime_config_binding import (
    ProjectedRuntimeConfigService,
)
from perdura.app.plugin_host.secret_resolver import (
    SecretResolver,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.plugins.builtin.mcp.driver import (
    MCPDriver,
    MCPSessionClosed,
    MCPSessionResource,
    MCPToolReturnedError,
)
from perdura.plugins.builtin.mcp.handles import (
    MCPCallHandle,
    MCPHandle,
    MCPTool,
    MCPToolNotListed,
)
from perdura.plugins.builtin.mcp.identities import MCPSessionId
from perdura.plugins.builtin.mcp.sessions import (
    EXTERNAL_TOOL_SESSIONS,
    ExternalToolCallResult,
)
from perdura.primitive.identities import (
    ContextId,
    SecretBindingId,
    SecretName,
)

_SESSION_MODULE = FakeMcpSessionModule()


async def _invoke_mcp(
    driver: MCPDriver,
    operation: str,
    arguments: dict[str, object],
    context: StepKernelCtx,
) -> JsonValue:
    registration = next(item for item in driver.ops() if item.name == operation)
    return await invoke_prepared_mcp(registration, arguments, context)


@pytest.fixture(autouse=True)
def _direct_tool_invoker() -> Iterator[None]:
    """Supply the invocation seam these provider callables now require.

    Visible tool invocation goes through a runtime-owned invoker so concurrent
    calls keep their own attribution. These tests drive the provider callables
    directly, with no runtime to install one, so they supply the direct invoker
    instead of the bookkeeping one.
    """
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)


def _queue_config() -> IngressQueueConfig:
    return IngressQueueConfig(
        maxsize=256,
        backpressure_policy=QueueBackpressurePolicy.BLOCK,
    )


def _driver() -> MCPDriver:
    return MCPDriver(
        implementations=_SESSION_MODULE.implementations(),
        queue_config=_queue_config(),
    )


@pytest.mark.asyncio
async def test_mcp_inventory_returns_exact_ownerless_connect_ids() -> None:
    driver = _driver()
    runtime_config = ProjectedRuntimeConfigService(
        payload={
            "servers": [
                {
                    "name": "toolmaze",
                    "command": "python",
                    "description": "ToolMaze MCP server",
                    "args": ["-m", "toolmaze"],
                    "env": {},
                }
            ]
        },
        secret_value_reader=lambda: {},
        value_sources=(
            PluginConfigValueSource(
                field_name="servers",
                entry_key="toolmaze",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("job-mcp-1"), revision=0
                ),
            ),
        ),
    )
    ctx = MagicMock(
        run_id="task-mcp-1",
        context_id="job-mcp-1",
        instance_id="instance-mcp",
        require_permissions=AsyncMock(),
    )
    ctx.resolve_runtime_config = AsyncMock(return_value=runtime_config)
    ctx.resolve_package_mcp_servers = AsyncMock(return_value=())

    result = await _invoke_mcp(driver, "mcp.list_configured", {}, ctx)

    assert result == [
        {
            "connect_id": "toolmaze",
            "description": "ToolMaze MCP server",
            "origin": "ownerless",
            "plugin_name": None,
            "scope": "context",
            "status": "available",
        }
    ]


async def _fake_resource(name="server-1", *, session_id=None):
    session = MagicMock()
    session.initialize = AsyncMock()
    session.list_tools = AsyncMock(return_value=[])
    session.call_tool = AsyncMock(
        return_value=ExternalToolCallResult(content=(), is_error=False)
    )
    sessions = SimpleNamespace(
        open_external_tool_session=lambda *args, **kwargs: _FakeAsyncContextManager(
            session
        )
    )
    return await MCPSessionResource.open(
        session_id or MCPSessionId("session-1"),
        MCPRuntimeServerConfig(
            name=name,
            transport=McpTransport.STDIO,
            command="python",
            connect_timeout_ms=1000,
        ),
        queue_config=_queue_config(),
        sessions=sessions,
    )


def _ctx(run_id: str, *, context_id: str = "job-mcp-1") -> SimpleNamespace:
    return SimpleNamespace(
        run_id=run_id,
        context_id=context_id,
        instance_id="instance-mcp",
        require_permissions=AsyncMock(),
    )


class _FakeAsyncContextManager:
    def __init__(self, value: object) -> None:
        self._value = value

    async def __aenter__(self) -> object:
        return self._value

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


@pytest.mark.asyncio
async def test_mcp_driver_close_releases_owned_session() -> None:
    driver = MCPDriver(
        implementations=_SESSION_MODULE.implementations(),
        queue_config=_queue_config(),
    )
    ctx = _scoped_context()
    resource = await _held_session(driver, ctx)

    result = await _invoke_mcp(
        driver,
        "mcp.close",
        {"server_name": "release", "session_id": str(resource.session_id)},
        ctx,
    )

    assert result == {
        "ok": True,
        "closed": True,
        "session_id": str(resource.session_id),
    }
    assert not driver.holds(
        {"session_id": str(resource.session_id)}, context_id=ctx.context_id
    )


@pytest.mark.asyncio
async def test_mcp_driver_write_rejects_non_string_tool() -> None:
    driver = _driver()
    resource = await _fake_resource("release")

    with pytest.raises(TypeError, match="tool must be a non-empty str"):
        await driver.write(
            resource,
            {"tool": ["bad"], "arguments": {}},
            MagicMock(),
        )

    await resource.close()


@pytest.mark.asyncio
async def test_mcp_driver_write_starts_call(tmp_path) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    resource.start_tool_call = AsyncMock(return_value="call-1")
    ctx = MagicMock(
        run_id="task-mcp-1",
        context_id="job-mcp-1",
        instance_id="instance-mcp",
        require_permissions=AsyncMock(),
    )
    deadline = LocalDeadline(asyncio.get_running_loop().time() + 300.0)

    start_result = await driver.write(
        resource,
        {
            "tool": "release_status",
            "arguments": {"verbose": True},
            "private_root": tmp_path,
            "deadline": deadline,
        },
        ctx,
    )

    assert start_result == {"call_id": "call-1"}

    await resource.close()


@pytest.mark.asyncio
async def test_mcp_driver_write_rejects_missing_private_root() -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    resource.start_tool_call = AsyncMock(return_value="call-1")

    with pytest.raises(TypeError, match="requires a private_root Path"):
        await driver.write(
            resource,
            {"tool": "release_status", "arguments": {}},
            MagicMock(),
        )

    await resource.close()


@pytest.mark.asyncio
async def test_mcp_tool_connect_uses_host_resolved_server_payload() -> None:
    ctx = MagicMock(
        run_id="task-mcp-1",
        context_id="job-mcp-1",
        instance_id="instance-mcp",
        require_permissions=AsyncMock(),
    )
    ctx.run_id = "task-mcp-1"
    ctx.sys_call = AsyncMock(return_value={"session_id": "session-1"})
    tool = MCPTool()
    tool.setup(ctx)

    handle = await tool.connect("release")

    assert handle.model_dump()["server_name"] == "release"
    assert handle.session_id == "session-1"


@pytest.mark.asyncio
async def test_mcp_tool_connect_rejects_missing_session_identity() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(return_value={})
    tool = MCPTool()
    tool.setup(ctx)

    with pytest.raises(RuntimeError, match="missing session_id"):
        await tool.connect("release")


@pytest.mark.asyncio
async def test_mcp_driver_connect_uses_exact_scoped_runtime_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    open_mock = AsyncMock(return_value=resource)
    monkeypatch.setattr(MCPSessionResource, "open", open_mock)
    monkeypatch.setattr(
        "perdura.plugins.builtin.mcp.driver.uuid.uuid4",
        lambda: SimpleNamespace(hex="session-1"),
    )
    payload = {
        "servers": [
            {
                "name": "release",
                "command": "python",
                "args": ["-m", "server"],
                "env": {},
            }
        ]
    }
    runtime_config = ProjectedRuntimeConfigService(
        payload=payload,
        secret_value_reader=lambda: {},
        value_sources=(
            PluginConfigValueSource(
                field_name="servers",
                entry_key="release",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("job-mcp-1"), revision=0
                ),
            ),
        ),
    )
    ctx = MagicMock(
        run_id="task-mcp-1",
        context_id="job-mcp-1",
        instance_id="instance-mcp",
        require_permissions=AsyncMock(),
    )
    ctx.resolve_runtime_config = AsyncMock(return_value=runtime_config)
    ctx.resolve_package_mcp_servers = AsyncMock(return_value=())

    result = await _invoke_mcp(driver, "mcp.connect", {"connect_id": "release"}, ctx)

    assert result == {"session_id": "session-1"}
    opened_config = open_mock.await_args
    assert opened_config is not None
    assert opened_config.args[0] == "session-1"
    assert opened_config.args[1].name == "release"
    assert opened_config.args[1].command == "python"
    assert opened_config.args[1].args == ("-m", "server")
    assert opened_config.args[1].env == {}
    await resource.close()


@pytest.mark.asyncio
async def test_mcp_secret_plaintext_stays_inside_host_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "plaintext-mcp-secret"  # pragma: allowlist secret
    driver = _driver()
    resource = await _fake_resource("release")
    open_mock = AsyncMock(return_value=resource)
    monkeypatch.setattr(MCPSessionResource, "open", open_mock)
    payload = {
        "servers": [
            {
                "name": "release",
                "command": "python",
                "args": ["-m", "server"],
                "env": {
                    "API_KEY": OpaqueSecretRef(name="release_api_key").model_dump(
                        mode="json"
                    )
                },
            }
        ]
    }
    read_values = MagicMock(
        side_effect=AssertionError("MCP must not read projected values")
    )
    bindings = {
        "release_api_key": SecretBindingMetadata(
            name=SecretName("release_api_key"),
            owner=IMProfileOwner.instance(),
            binding_identity=SecretBindingId("mcp-fixture-lifetime"),
        )
    }
    value_sources = (
        PluginConfigValueSource(
            field_name="servers",
            entry_key="release",
            owner_kind=OwnerScopeKind.CONTEXT,
            context_origin=ContextRevision(
                context_id=ContextId("job-mcp-1"), revision=0
            ),
        ),
    )
    runtime_config = ProjectedRuntimeConfigService(
        payload=payload,
        secret_value_reader=read_values,
        secret_bindings=bindings,
        value_sources=value_sources,
    )
    ctx = MagicMock(
        run_id="task-mcp-1",
        context_id="job-mcp-1",
        instance_id="instance-mcp",
        require_permissions=AsyncMock(),
    )
    ctx.resolve_runtime_config = AsyncMock(return_value=runtime_config)
    ctx.resolve_package_mcp_servers = AsyncMock(return_value=())

    async def materialize(request):
        assert request.bindings == tuple(bindings.values())
        assert request.account is None
        return secret_resolver_from_mapping(
            {"release_api_key": secret}, bindings=bindings
        )

    materializer = AsyncMock(side_effect=materialize)
    ctx.run_owned_operations = SimpleNamespace(materialize_secrets=materializer)

    connect_result = await _invoke_mcp(
        driver, "mcp.connect", {"connect_id": "release"}, ctx
    )

    assert connect_result == {"session_id": "session-1"}
    materializer.assert_awaited_once()
    read_values.assert_not_called()
    assert secret not in json.dumps(connect_result)
    open_call = open_mock.await_args
    assert open_call is not None
    assert open_call.args[1].env == {"API_KEY": secret}

    handle = MCPHandle(server_name="release", session_id="session-1")
    call_handle = MCPCallHandle(
        operation_id="operation-1",
        server_name="release",
        session_id="session-1",
        tool_name="release_status",
        call_id="call-1",
    )
    assert set(handle.model_dump()).isdisjoint({"argv", "env"})
    assert set(call_handle.model_dump()).isdisjoint({"argv", "env"})
    checkpoint = cloudpickle.dumps(
        {"connect_result": connect_result, "handle": handle, "call": call_handle}
    )
    assert secret.encode() not in checkpoint

    await resource.close()


@pytest.mark.asyncio
async def test_an_explicit_mcp_connection_uses_committed_server_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _driver()
    resource = await _fake_resource(
        "release", session_id=MCPSessionId("restored-session")
    )
    open_mock = AsyncMock(return_value=resource)
    monkeypatch.setattr(MCPSessionResource, "open", open_mock)
    monkeypatch.setattr(
        "perdura.plugins.builtin.mcp.driver.uuid.uuid4",
        lambda: SimpleNamespace(hex="restored-session"),
    )
    payload = {
        "servers": [
            {
                "name": "release",
                "command": "python",
                "args": ["-m", "server"],
                "env": {"MODE": MCPTextValue(value="restored").model_dump(mode="json")},
            }
        ]
    }
    value_sources = (
        PluginConfigValueSource(
            field_name="servers",
            entry_key="release",
            owner_kind=OwnerScopeKind.CONTEXT,
            context_origin=ContextRevision(
                context_id=ContextId("job-mcp-1"), revision=0
            ),
        ),
    )
    runtime_config = ProjectedRuntimeConfigService(
        payload=payload,
        secret_value_reader=lambda: {},
        value_sources=value_sources,
    )
    ctx = MagicMock(
        run_id="task-mcp-1",
        context_id="job-mcp-1",
        instance_id="instance-mcp",
        require_permissions=AsyncMock(),
    )
    ctx.resolve_runtime_config = AsyncMock(return_value=runtime_config)
    ctx.resolve_package_mcp_servers = AsyncMock(return_value=())
    connection = await driver.prepare_connect({"connect_id": "release"}, ctx)
    lineage = ContextLineage(
        nodes=(
            ContextRecord(
                context_id=ContextId("job-mcp-1"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Restored MCP owner",
                instructions="Read the committed server",
                declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(
                        rules=tuple(
                            ObjectPermissionRule(
                                id=f"restored-server-{index}",
                                object=requirement.object,
                                level=requirement.level,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                                owner_context_id=ContextId("job-mcp-1"),
                                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                            )
                            for index, requirement in enumerate(connection.requirements)
                        )
                    )
                ),
            ),
        )
    )

    async def resolve(requirements, *, ownership=(), refusal_aliases=()):
        return resolve_context_permissions(
            lineage,
            requirements,
            goal_epoch=0,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
        )

    ctx.live_permissions = SimpleNamespace(resolve=resolve)
    driver.read = AsyncMock(return_value=[])

    connected = await _invoke_mcp(driver, "mcp.connect", {"connect_id": "release"}, ctx)
    assert isinstance(connected, dict)
    assert connected["session_id"] == "restored-session"
    result = await _invoke_mcp(
        driver,
        "mcp.list",
        {"server_name": "release", "session_id": "restored-session"},
        ctx,
    )

    assert result == []
    opened_config = open_mock.await_args
    assert opened_config is not None
    assert opened_config.args[0] == "restored-session"
    assert opened_config.args[1].name == "release"
    assert opened_config.args[1].command == "python"
    assert opened_config.args[1].args == ("-m", "server")
    assert opened_config.args[1].env == {"MODE": "restored"}
    await driver.release_context(ContextId("job-mcp-1"))


@pytest.mark.asyncio
async def test_mcp_handle_call_returns_explicit_call_handle() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "release_status",
        }
    )
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[{"name": "release_status", "inputSchema": {"type": "object"}}],
    )

    set_sandbox_ctx(ctx)
    try:
        call_handle = await server.call("release_status", verbose=True).handle()
    finally:
        set_sandbox_ctx(None)

    assert isinstance(call_handle, MCPCallHandle)
    assert call_handle.server_name == "release"
    assert call_handle.session_id == "session-1"
    assert call_handle.tool_name == "release_status"
    assert call_handle.call_id == "call-1"


@pytest.mark.asyncio
async def test_mcp_handle_call_returns_call_handle() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "release_status",
        }
    )
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[{"name": "release_status", "inputSchema": {"type": "object"}}],
    )

    set_sandbox_ctx(ctx)
    try:
        result = await server.call("release_status", verbose=True).handle()
    finally:
        set_sandbox_ctx(None)

    assert isinstance(result, MCPCallHandle)


@pytest.mark.asyncio
async def test_mcp_handle_call_maps_positional_arguments_from_cached_schema() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "release_start_check",
        }
    )
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[
            {
                "name": "release_start_check",
                "description": "Start a check.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "sha": {"type": "string"},
                    },
                    "required": ["name"],
                },
            }
        ],
    )

    set_sandbox_ctx(ctx)
    try:
        result = await server.call("release_start_check", "unit", sha="abc123").handle()
    finally:
        set_sandbox_ctx(None)

    assert isinstance(result, MCPCallHandle)


@pytest.mark.asyncio
async def test_mcp_handle_call_rejects_ambiguous_positional_arguments() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "noop",
        }
    )
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[
            {
                "name": "release_start_check",
                "inputSchema": {"properties": {"name": {"type": "string"}}},
            }
        ],
    )

    set_sandbox_ctx(ctx)
    try:
        with pytest.raises(TypeError):
            await server.call(
                "release_start_check", "unit", name="integration"
            ).handle()
        with pytest.raises(
            TypeError,
        ):
            await server.call("release_start_check", "unit", "abc123").handle()
    finally:
        set_sandbox_ctx(None)


@pytest.mark.asyncio
async def test_mcp_handle_call_rejects_missing_required_arguments() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "noop",
        }
    )
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[
            {
                "name": "release_resolve_event",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "event_id": {"type": "string"},
                        "sha": {"type": "string"},
                        "summary": {"type": "string"},
                    },
                    "required": ["event_id", "sha", "summary"],
                },
            }
        ],
    )

    set_sandbox_ctx(ctx)
    try:
        with pytest.raises(
            TypeError,
        ):
            await server.call(
                "release_resolve_event",
                event_id="review_release_rollback",
                sha="a17451a24052",
                note="fixed",
            ).handle()
    finally:
        set_sandbox_ctx(None)


_MCP_CALL_HANDLE_TYPE = (
    "{server_name: str, session_id: str, tool_name: str, call_id: str}"
)


@pytest.mark.asyncio
async def test_mcp_handle_list_returns_structured_cached_tools() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value=[
            {
                "name": "release_start_check",
                "description": "Start a check.",
                "signature": f"release_start_check(name: string, sha?: string) -> {_MCP_CALL_HANDLE_TYPE}",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "sha": {"type": "string"},
                    },
                    "required": ["name"],
                },
            }
        ]
    )
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[
            {
                "name": "release_start_check",
                "description": "Start a check.",
                "signature": f"release_start_check(name: string, sha?: string) -> {_MCP_CALL_HANDLE_TYPE}",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "sha": {"type": "string"},
                    },
                    "required": ["name"],
                },
            }
        ],
    )

    ctx.namespace_ref = {"release": server}
    set_sandbox_ctx(ctx)
    try:
        tools = await server.list()
    finally:
        set_sandbox_ctx(None)

    assert tools == [
        {
            "name": "release_start_check",
            "description": "Start a check.",
            "signature": (
                "release.call('release_start_check', name: str, sha?: str) "
                "-> MCPCallHandle"
            ),
            "structured": None,
            "annotations": None,
        }
    ]


@pytest.mark.asyncio
async def test_mcp_handle_list_caches_schema_for_positional_call() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value=[
            {
                "name": "release_start_check",
                "description": "Start a check.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "sha": {"type": "string"},
                    },
                    "required": ["name"],
                },
            }
        ]
    )
    ctx.sys_call.side_effect = [
        [
            {
                "name": "release_start_check",
                "description": "Start a check.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "sha": {"type": "string"},
                    },
                    "required": ["name"],
                },
            }
        ],
        {
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "release_start_check",
        },
    ]
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
    )

    set_sandbox_ctx(ctx)
    try:
        await server.list()
        result = await server.call("release_start_check", "unit", sha="abc123").handle()
    finally:
        set_sandbox_ctx(None)

    assert isinstance(result, MCPCallHandle)


@pytest.mark.asyncio
async def test_mcp_driver_read_returns_structured_tool_list(monkeypatch) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "release_start_check",
                    "description": "Start a check.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    },
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools == [
        {
            "name": "release_start_check",
            "description": "Start a check.",
            "signature": (
                "server.call('release_start_check', name: str) -> MCPCallHandle"
            ),
            "structured": None,
            "annotations": None,
        }
    ]


@pytest.mark.asyncio
async def test_mcp_driver_read_extracts_declared_output_schema(monkeypatch) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "get_stock_price",
                    "description": "Look up a stock price.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"symbol": {"type": "string"}},
                        "required": ["symbol"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "price": {"type": "number"},
                            "currency": {"type": "string"},
                        },
                        "required": ["price"],
                    },
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools[0]["signature"].endswith("-> MCPCallHandle")
    assert tools[0]["structured"] == "dict[price: float, currency?: str]"
    assert list(tools[0]) == [
        "name",
        "description",
        "signature",
        "structured",
        "annotations",
    ]
    assert tools[0] == McpToolRow.model_validate(tools[0]).model_dump()
    assert tools[0] == {
        "name": "get_stock_price",
        "description": "Look up a stock price.",
        "signature": mcp_call_signature("get_stock_price", "symbol: str"),
        "structured": "dict[price: float, currency?: str]",
        "annotations": None,
    }


@pytest.mark.asyncio
async def test_mcp_driver_read_states_absent_output_schema_as_none(
    monkeypatch,
) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "get_local_time",
                    "description": "Return the local time.",
                    "inputSchema": {"type": "object"},
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools[0]["structured"] is None
    assert tools[0]["signature"] == ("server.call('get_local_time') -> MCPCallHandle")


@pytest.mark.asyncio
async def test_mcp_driver_projects_full_tool_annotations(monkeypatch) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "delete_project",
                    "description": "Delete a project.",
                    "annotations": {
                        "title": "Delete Project",
                        "readOnlyHint": False,
                        "destructiveHint": True,
                        "idempotentHint": True,
                        "openWorldHint": False,
                    },
                    "inputSchema": {"type": "object"},
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools[0]["annotations"] == {
        "title": "Delete Project",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    handle = MCPHandle(server_name="release", session_id="session-1", mcp_tools=tools)
    set_sandbox_ctx(
        SimpleNamespace(
            namespace_ref={"server": handle}, sys_call=AsyncMock(return_value=tools)
        )
    )
    try:
        handle_tools = await handle.list()
    finally:
        set_sandbox_ctx(None)
        await resource.close()
    assert handle_tools[0]["annotations"] == {
        "title": "Delete Project",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    }


@pytest.mark.asyncio
async def test_perdura_mcp_discovery_skips_nameless_tools_and_coerces_bad_schema(
    monkeypatch,
) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "",
                    "description": "No public name.",
                    "inputSchema": {"type": "object"},
                },
                {
                    "name": "release_status",
                    "description": "Status.",
                    "inputSchema": {"properties": {"verbose": "bad"}},
                },
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools == [
        {
            "name": "release_status",
            "description": "Status.",
            "signature": (
                "server.call('release_status', verbose?: any) -> MCPCallHandle"
            ),
            "structured": None,
            "annotations": None,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_value_1", "case_value_2"),
    [
        pytest.param("release_status", "done", id="mcp_call_handle_get_returns_result"),
        pytest.param(
            "get_stock_price",
            "42.17 USD",
            id="mcp_call_handle_get_resolves_text_only_call_without_isinstance_branching",
        ),
    ],
)
async def test_mcp_call_handle_get_returns_result(
    case_value_1: str, case_value_2: str
) -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "kind": "succeeded",
            "result": {"value": [{"type": "text", "text": case_value_2}]},
        }
    )
    call_handle = MCPCallHandle(
        operation_id="operation-1",
        server_name="release",
        session_id="session-1",
        tool_name=case_value_1,
        call_id="call-1",
    )
    set_sandbox_ctx(ctx)
    try:
        result = await call_handle
    finally:
        set_sandbox_ctx(None)
    assert result == {"content": [{"type": "text", "text": case_value_2}]}


@pytest.mark.asyncio
async def test_mcp_call_handle_get_preserves_structured_mapping_result() -> None:
    ctx = MagicMock()
    payload = [
        {"type": "structured", "structured": {"status": "ok", "items": [1, 2, 3]}},
        {"type": "text", "text": "done"},
    ]
    ctx.sys_call = AsyncMock(
        return_value={
            "kind": "succeeded",
            "result": {"value": payload},
        }
    )
    call_handle = MCPCallHandle(
        operation_id="operation-1",
        server_name="release",
        session_id="session-1",
        tool_name="release_status",
        call_id="call-1",
    )

    set_sandbox_ctx(ctx)
    try:
        result = await call_handle
    finally:
        set_sandbox_ctx(None)

    assert result == {"content": payload}


@pytest.mark.asyncio
async def test_mcp_call_handle_get_raises_outcome_unknown_after_restart() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "kind": "outcome_unknown",
            "error": {
                "category": "external",
                "code": "restart_outcome_unknown",
                "developer": {"summary": "MCP call lost after runtime restart"},
                "agent_sentence": "The MCP call was lost after a runtime restart.",
                "details": {},
            },
        }
    )
    call_handle = MCPCallHandle(
        operation_id="operation-1",
        server_name="release",
        session_id="session-1",
        tool_name="release_status",
        call_id="call-1",
    )

    set_sandbox_ctx(ctx)
    try:
        with pytest.raises(
            OperationOutcomeUnknown, match="lost after a runtime restart"
        ):
            await call_handle
    finally:
        set_sandbox_ctx(None)

    assert call_handle.result_state is ResultState.COMPLETED
    assert call_handle.consumed is False


@pytest.mark.asyncio
async def test_mcp_session_worker_preserves_structured_content_with_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    fake_result = ExternalToolCallResult(
        content=({"type": "text", "text": "OK"},),
        is_error=False,
        structured_content={"value": "secret-123", "revealed": True},
    )
    fake_session = MagicMock()
    fake_session.initialize = AsyncMock()
    fake_session.call_tool = AsyncMock(return_value=fake_result)
    monkeypatch.setattr(
        _SESSION_MODULE,
        "open_external_tool_session",
        lambda _config: _FakeAsyncContextManager(fake_session),
    )

    resource = await MCPSessionResource.open(
        MCPSessionId("session-1"),
        MCPRuntimeServerConfig(
            name="release",
            transport=McpTransport.STDIO,
            command="python",
            args=("-m", "server"),
            connect_timeout_ms=30_000,
        ),
        queue_config=_queue_config(),
        sessions=_SESSION_MODULE.implementations().resolve(EXTERNAL_TOOL_SESSIONS),
    )

    call_id = await resource.start_tool_call(
        "release_status",
        {"verbose": True},
        MagicMock(),
        private_root=tmp_path,
        deadline=LocalDeadline(asyncio.get_running_loop().time() + 300.0),
    )
    result = await resource.tool_call_future(call_id)

    assert result == {
        "content": [
            {
                "type": "structured",
                "structured": {"value": "secret-123", "revealed": True},
            },
            {"type": "text", "text": "OK"},
        ]
    }
    await resource.close()


@pytest.mark.asyncio
async def test_mcp_session_worker_returns_structured_payload_when_text_empty(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    fake_result = ExternalToolCallResult(
        content=(),
        is_error=False,
        structured_content={"status": "ok", "data": [1, 2, 3]},
    )
    fake_session = MagicMock()
    fake_session.initialize = AsyncMock()
    fake_session.call_tool = AsyncMock(return_value=fake_result)
    monkeypatch.setattr(
        _SESSION_MODULE,
        "open_external_tool_session",
        lambda _config: _FakeAsyncContextManager(fake_session),
    )

    resource = await MCPSessionResource.open(
        MCPSessionId("session-1"),
        MCPRuntimeServerConfig(
            name="release",
            transport=McpTransport.STDIO,
            command="python",
            args=("-m", "server"),
            connect_timeout_ms=30_000,
        ),
        queue_config=_queue_config(),
        sessions=_SESSION_MODULE.implementations().resolve(EXTERNAL_TOOL_SESSIONS),
    )

    call_id = await resource.start_tool_call(
        "release_status",
        {"verbose": True},
        MagicMock(),
        private_root=tmp_path,
        deadline=LocalDeadline(asyncio.get_running_loop().time() + 300.0),
    )
    result = await resource.tool_call_future(call_id)

    assert result == {
        "content": [
            {"type": "structured", "structured": {"status": "ok", "data": [1, 2, 3]}}
        ]
    }
    await resource.close()


async def _normalized_result(
    tmp_path: Path,
    *,
    text: str,
    structured_content: dict[str, object] | None = None,
) -> dict[str, object]:
    content = ({"type": "text", "text": text},) if text else ()
    return await _call_result(
        ExternalToolCallResult(
            content=content,
            is_error=False,
            structured_content=structured_content,
        ),
        private_root=tmp_path,
        server_name="release",
    )


@pytest.mark.asyncio
async def test_invalid_json_text_leaves_structured_none(tmp_path: Path) -> None:
    text = "Notification sent successfully"
    result = await _normalized_result(tmp_path, text=text)

    assert result == {"content": [{"type": "text", "text": text}]}


@pytest.mark.asyncio
async def test_empty_text_leaves_structured_none(tmp_path: Path) -> None:
    result = await _normalized_result(tmp_path, text="")

    assert result == {"content": []}


@pytest.mark.asyncio
async def test_unknown_and_empty_media_blocks_are_counted(tmp_path: Path) -> None:
    result = await _call_result(
        ExternalToolCallResult(
            content=(
                {"type": "text", "text": "kept"},
                {"type": "mystery", "payload": "gone"},
                {"type": "image", "mimeType": "image/png"},
            ),
            is_error=False,
        ),
        private_root=tmp_path,
        server_name="release",
    )

    assert result == {
        "content": [{"type": "text", "text": "kept"}],
        "blocks_not_listed": 2,
    }


@pytest.mark.asyncio
async def test_server_structured_content_wins_over_json_text(tmp_path: Path) -> None:
    text = '{"flight_number": "CA1234"}'
    result = await _normalized_result(
        tmp_path,
        text=text,
        structured_content={"ok": True},
    )

    assert result == {
        "content": [
            {"type": "structured", "structured": {"ok": True}},
            {"type": "text", "text": text},
        ]
    }


@pytest.mark.asyncio
async def test_only_the_first_json_text_becomes_the_structured_block(
    tmp_path: Path,
) -> None:
    result = await _call_result(
        ExternalToolCallResult(
            content=(
                {"type": "text", "text": "Two pages."},
                {"type": "text", "text": '{"page": 1}'},
                {"type": "text", "text": '{"page": 2}'},
                {"type": "text", "text": '{"page": 1}'},
            ),
            is_error=False,
        ),
        private_root=tmp_path,
        server_name="release",
    )

    assert result == {
        "content": [
            {"type": "structured", "structured": {"page": 1}},
            {"type": "text", "text": "Two pages."},
            {"type": "text", "text": '{"page": 2}'},
        ]
    }


_MCP_IDENTITY = McpCallIdentity(
    call_id="call-1",
    session_id="session-1",
    server_name="toolmaze",
    tool_name="get_flight_info",
)


class _CompletionSink:
    def __init__(self) -> None:
        self.completions: list[HandleCompletionWithError] = []
        self.record_handle_operation_started = AsyncMock()

    async def complete_handle_operation(
        self, completion: HandleCompletionWithError
    ) -> None:
        self.completions.append(completion)


async def _complete_failing_call(
    exception: Exception, *, arguments: dict[str, object] | None = None
) -> HandleCompletionWithError:
    sink = _CompletionSink()
    sink.submit_handle_operation = AsyncMock()
    sink.finished = asyncio.Event()
    original_complete = sink.complete_handle_operation

    async def complete(value):
        await original_complete(value)
        sink.finished.set()

    sink.complete_handle_operation = complete
    context = _scoped_context()
    context.live_permissions = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(denied=(), missing=()))
    )
    context.private_root = Path(".")
    context.run_owned_operations = sink
    driver = _driver()
    await driver.open_context(context.context_id)
    resource = await _held_session(driver, context, error=exception)
    try:
        await _invoke_mcp(
            driver,
            "mcp.call",
            {
                "server_name": "release",
                "session_id": str(resource.session_id),
                "tool": "get_flight_info",
                "arguments": arguments or {},
            },
            context,
        )
        await asyncio.wait_for(sink.finished.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await driver.shutdown()
    (completion,) = sink.completions
    return completion


@pytest.mark.asyncio
async def test_an_mcp_tool_error_is_stated_as_the_tool_and_what_it_reported() -> None:
    """EXPFAIL-MCP-001: `<tool> returned an error: <message>`, no dict repr."""
    error = MCPToolReturnedError(
        "MCP tool error: [{'type': 'structured', 'structured': "
        "{'error': 'Cache Unavailable'}}]",
        tool_name="get_flight_info",
        payload=[{"type": "structured", "structured": {"error": "Cache Unavailable"}}],
    )

    completion = await _complete_failing_call(error)

    assert completion.error.expected is True
    assert completion.identity.tool_name == "get_flight_info"
    assert completion.error.details["exception_type"] == "MCPToolReturnedError"
    # The developer text is untouched: the Agent's own code and the log still
    # read the whole payload.
    assert completion.error.code == "mcp_call_failed"


@pytest.mark.asyncio
async def test_a_session_closed_under_a_sent_call_is_the_closed_refusal_with_unknown_outcome() -> (
    None
):
    completion = await _complete_failing_call(
        MCPSessionClosed("session closed"), arguments={"flight": "LH400"}
    )

    assert completion.error.expected is True
    assert completion.status.value == "outcome_unknown"
    # The sentence names the call, so it reads as an unknown outcome of that call.
    sentence = completion.error.agent_sentence
    assert "get_flight_info" in sentence and "LH400" in sentence


_SCHEMA_FIELDS_REMOVED_FROM_THE_LIST_ROW = frozenset(
    {
        "input_schema",
        "parameters",
        "required",
        "output_schema",
        "structured_result_hint",
    }
)


@pytest.mark.asyncio
async def test_list_row_expands_nested_schema_and_omits_separate_schema_fields(
    monkeypatch,
) -> None:
    """The row is a call signature, not a schema dump."""

    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "search",
                    "description": "Search.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "filters": {
                                "type": "object",
                                "properties": {
                                    "status": {
                                        "type": "string",
                                        "enum": ["open", "closed"],
                                    },
                                    "tags": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    },
                                    "limit": {"type": "integer", "default": 10},
                                },
                                "required": ["status"],
                            },
                        },
                        "required": ["query"],
                    },
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools[0]["signature"] == (
        "server.call('search', query: str, "
        'filters?: dict[status: "open"|"closed", tags?: list[str], '
        "limit: int = 10]) -> MCPCallHandle"
    )
    assert _SCHEMA_FIELDS_REMOVED_FROM_THE_LIST_ROW.isdisjoint(tools[0])
    assert tools[0]["structured"] is None
    await resource.close()


@pytest.mark.asyncio
async def test_list_row_stops_a_cyclic_ref_at_its_name(monkeypatch) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "walk",
                    "description": "Walk a tree.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"node": {"$ref": "#/$defs/Node"}},
                        "required": ["node"],
                        "$defs": {
                            "Node": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "child": {"$ref": "#/$defs/Node"},
                                },
                                "required": ["name"],
                            }
                        },
                    },
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools[0]["signature"] == (
        "server.call('walk', node: dict[name: str, child?: Node]) -> MCPCallHandle"
    )
    await resource.close()


@pytest.mark.asyncio
async def test_output_schema_is_the_structured_field_not_the_return_arrow(
    monkeypatch,
) -> None:
    driver = _driver()
    resource = await _fake_resource("release")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "get_stock_price",
                    "description": "Look up a stock price.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"symbol": {"type": "string"}},
                        "required": ["symbol"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {
                            "price": {"type": "number"},
                            "currency": {"type": "string"},
                        },
                        "required": ["price"],
                    },
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools[0]["signature"] == (
        "server.call('get_stock_price', symbol: str) -> MCPCallHandle"
    )
    assert tools[0]["structured"] == "dict[price: float, currency?: str]"
    await resource.close()


@pytest.mark.asyncio
async def test_existing_resource_link_keeps_its_uri_and_a_blob_does_not(
    tmp_path: Path,
) -> None:
    image = base64.b64encode(b"png-bytes").decode()
    blob = base64.b64encode(b"blob-bytes").decode()
    result = await _call_result(
        ExternalToolCallResult(
            content=(
                {
                    "type": "resource_link",
                    "uri": "https://example.com/report",
                    "name": "report",
                },
                {"type": "image", "mimeType": "image/png", "data": image},
                {
                    "type": "resource",
                    "resource": {
                        "uri": "file://blob",
                        "mimeType": "application/octet-stream",
                        "blob": blob,
                    },
                },
                {
                    "type": "resource",
                    "resource": {"uri": "memo://1", "text": "hello"},
                },
            ),
            is_error=False,
        ),
        private_root=tmp_path,
        server_name="release",
    )

    content = result["content"]
    assert isinstance(content, list)
    assert content[0] == {
        "type": "resource_link",
        "uri": "https://example.com/report",
        "name": "report",
    }
    image_link = content[1]
    blob_link = content[2]
    assert isinstance(image_link, dict)
    assert isinstance(blob_link, dict)
    assert image_link["type"] == "resource_link"
    assert blob_link["type"] == "resource_link"
    assert image_link["uri"] != "https://example.com/report"
    image_uri = image_link["uri"]
    blob_uri = blob_link["uri"]
    assert isinstance(image_uri, str)
    assert isinstance(blob_uri, str)
    assert Path(image_uri).read_bytes() == b"png-bytes"
    assert Path(blob_uri).read_bytes() == b"blob-bytes"
    assert content[3] == {
        "type": "resource",
        "resource": {"uri": "memo://1", "text": "hello"},
    }
    rendered = json.dumps(result)
    assert image not in rendered
    assert blob not in rendered
    private_files = list((tmp_path / "mcp" / "release").iterdir())
    assert len(private_files) == 2


@pytest.mark.asyncio
async def test_positional_call_binds_from_the_rendered_signature() -> None:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "search",
        }
    )
    server = MCPHandle(
        server_name="release",
        session_id="session-1",
        mcp_tools=[
            {
                "name": "search",
                "description": "Search.",
                "signature": (
                    "server.call('search', query: str, "
                    'filters?: dict[status: "open"|"closed", limit: int = 10]) '
                    "-> MCPCallHandle"
                ),
            }
        ],
    )

    set_sandbox_ctx(ctx)
    try:
        result = await server.call(
            "search", "perdura", filters={"status": "open"}
        ).handle()
    finally:
        set_sandbox_ctx(None)

    assert isinstance(result, MCPCallHandle)


_ORDER_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "item": {"type": "string"},
        "quantity": {"type": "integer", "default": 1},
        "note": {"type": "string"},
    },
    "required": ["item"],
}


@pytest.mark.asyncio
async def test_a_defaulted_parameter_states_its_optionality_once(monkeypatch) -> None:
    """MCP-SIG-001: a default is the optionality; `?` marks only a bare optional."""

    driver = _driver()
    resource = await _fake_resource("shop")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "order",
                    "description": "Order.",
                    "inputSchema": _ORDER_TOOL_SCHEMA,
                }
            ]
        ),
    )

    tools = await driver.read(resource, {}, MagicMock())

    assert tools[0]["signature"] == (
        "server.call('order', item: str, quantity: int = 1, note?: str) "
        "-> MCPCallHandle"
    )
    await resource.close()


@pytest.mark.asyncio
async def test_call_does_not_require_a_defaulted_parameter(monkeypatch) -> None:
    """MCP-SIG-001: binding reads the rendered row; a default is not required."""

    driver = _driver()
    resource = await _fake_resource("shop")
    monkeypatch.setattr(
        resource,
        "list_tools",
        AsyncMock(
            return_value=[
                {
                    "name": "order",
                    "description": "Order.",
                    "inputSchema": _ORDER_TOOL_SCHEMA,
                }
            ]
        ),
    )
    rows = await driver.read(resource, {}, MagicMock())
    await resource.close()
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(
        return_value={
            "call_id": "call-1",
            "operation_id": "operation-1",
            "tool": "order",
        }
    )
    server = MCPHandle(server_name="shop", session_id="session-1", mcp_tools=rows)

    set_sandbox_ctx(ctx)
    try:
        await server.call("order", "apple").handle()
        with pytest.raises(TypeError, match="item"):
            await server.call("order", quantity=2).handle()
    finally:
        set_sandbox_ctx(None)


_ECHO_ROW = {
    "name": "echo",
    "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}},
}
_REVEAL_ROW = {"name": "reveal", "inputSchema": {"type": "object"}}
_LATE_ROW = {
    "name": "late",
    "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}}},
}


class _RecordingServer:
    """The Handle's sandbox context: lists `rows` and starts every call it gets."""

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.requests: list[str] = []

    async def sys_call(self, op: str, args: dict[str, object] | None = None) -> object:
        self.requests.append(op)
        if op == "mcp.list":
            return list(self.rows)
        assert op == "mcp.call", op
        assert args is not None
        return {
            "call_id": f"call-{len(self.requests)}",
            "operation_id": f"operation-{len(self.requests)}",
            "tool": args["tool"],
        }


async def _call_on(
    server: _RecordingServer, handle: MCPHandle, tool: str, **arguments: object
) -> object:
    ctx = MagicMock()
    ctx.sys_call = AsyncMock(side_effect=server.sys_call)
    set_sandbox_ctx(ctx)
    try:
        return await handle.call(tool, **arguments).handle()
    finally:
        set_sandbox_ctx(None)


@pytest.mark.asyncio
async def test_a_name_the_rows_hold_is_called_without_asking_for_a_listing() -> None:
    server = _RecordingServer([_ECHO_ROW, _REVEAL_ROW])
    handle = MCPHandle(
        server_name="recording",
        session_id="session-1",
        mcp_tools=[_ECHO_ROW, _REVEAL_ROW],
    )

    called = await _call_on(server, handle, "echo", message="hello")

    assert isinstance(called, MCPCallHandle)
    assert server.requests == ["mcp.call"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "nearest"),
    [("ecoh", ("echo",)), ("zzzzzz", ())],
    ids=("misspelled", "unlike-any-tool"),
)
async def test_a_name_no_fresh_listing_holds_is_refused_and_never_sent(
    tool: str, nearest: tuple[str, ...]
) -> None:
    """Rows never fetched or lacking the name are refreshed once, then judged."""

    server = _RecordingServer([_ECHO_ROW, _REVEAL_ROW])
    for held in ([], [_ECHO_ROW, _REVEAL_ROW]):
        server.requests.clear()
        handle = MCPHandle(
            server_name="recording", session_id="session-1", mcp_tools=list(held)
        )

        with pytest.raises(MCPToolNotListed) as refused:
            await _call_on(server, handle, tool, message="hello")

        assert isinstance(refused.value, TypeError)
        assert refused.value.server_name == "recording"
        assert refused.value.tool == tool
        assert refused.value.listed == ("echo", "reveal")
        assert refused.value.nearest == nearest
        assert server.requests == ["mcp.list"], held


@pytest.mark.asyncio
async def test_a_tool_the_server_gained_after_the_rows_were_fetched_is_called() -> None:
    """Rows fetched before the server gained a tool are stale, not a verdict."""

    server = _RecordingServer([_ECHO_ROW, _REVEAL_ROW, _LATE_ROW])
    handle = MCPHandle(
        server_name="recording",
        session_id="session-1",
        mcp_tools=[_ECHO_ROW, _REVEAL_ROW],
    )

    called = await _call_on(server, handle, "late", message="hello")

    assert isinstance(called, MCPCallHandle)
    assert called.tool_name == "late"
    assert server.requests == ["mcp.list", "mcp.call"]


def _scoped_context() -> MagicMock:
    service = ProjectedRuntimeConfigService(
        payload={
            "servers": [
                {
                    "name": "release",
                    "command": "python",
                    "args": ["-m", "server"],
                    "env": {},
                }
            ]
        },
        secret_value_reader=lambda: {},
        value_sources=(
            PluginConfigValueSource(
                field_name="servers",
                entry_key="release",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("job-mcp-1"), revision=0
                ),
            ),
        ),
    )
    context = MagicMock(
        instance_id="instance-mcp",
        context_id="job-mcp-1",
        run_id="task-mcp-1",
        require_permissions=AsyncMock(),
    )
    context.resolve_runtime_config = AsyncMock(return_value=service)
    context.resolve_package_mcp_servers = AsyncMock(return_value=())
    context.live_permissions = SimpleNamespace(
        resolve=AsyncMock(return_value=SimpleNamespace(denied=(), missing=()))
    )
    return context


def _authorize_with_rule(context: MagicMock, rule: ObjectPermissionRule) -> None:
    lineage = ContextLineage(
        nodes=(
            ContextRecord(
                context_id=ContextId("job-mcp-1"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="MCP work",
                instructions="Test the server boundary",
                declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(rules=(rule,))
                ),
            ),
        )
    )

    async def authorize(requirements, *, ownership=()):
        decision = resolve_context_permissions(
            lineage, requirements, goal_epoch=0, ownership=ownership
        )
        if decision.missing or decision.denied:
            raise PermissionError("MCP authority refused")
        return granted(requirements)

    context.require_permissions = authorize


@pytest.mark.asyncio
async def test_a_server_read_grant_cannot_connect_or_restore_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MCPDriver(implementations=MagicMock())
    context = _scoped_context()
    connection = await driver.prepare_connect({"connect_id": "release"}, context)
    _authorize_with_rule(
        context,
        ObjectPermissionRule(
            id="server-read",
            object=connection.requirements[0].object,
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=ContextId("job-mcp-1"),
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        ),
    )
    opened = AsyncMock()
    monkeypatch.setattr(MCPSessionResource, "open", opened)
    connected = await _invoke_mcp(
        driver, "mcp.connect", {"connect_id": "release"}, context
    )
    assert isinstance(connected, dict)
    assert isinstance(connected["session_id"], str)
    opened.assert_awaited()
    with pytest.raises(MCPSessionClosed):
        await _invoke_mcp(
            driver,
            "mcp.list",
            {"server_name": "release", "session_id": "restored"},
            context,
        )


@pytest.mark.asyncio
async def test_explicit_none_refuses_an_owned_session_close() -> None:
    driver = MCPDriver(implementations=MagicMock())
    context = _scoped_context()
    resource = await _fake_resource("release")
    session_id = MCPSessionId("session-1")
    await resource.close()
    resource = await _held_session(driver, context, session_id=session_id)
    prepared = await driver.prepare_close(
        {"server_name": "release", "session_id": session_id}, context
    )
    _authorize_with_rule(
        context,
        ObjectPermissionRule(
            id="held-none",
            object=prepared.requirements[0].object,
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=ContextId("job-mcp-1"),
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        ),
    )
    try:
        closed = await _invoke_mcp(
            driver,
            "mcp.close",
            {"server_name": "release", "session_id": session_id},
            context,
        )
        assert isinstance(closed, dict)
        assert closed["closed"] is True
        assert not resource.is_serving()
    finally:
        if resource.is_serving():
            await resource.close()


def _lifetime_resolver():
    values = {"access": "same-value"}
    bindings = {
        "access": SecretBindingMetadata(
            name=SecretName("access"),
            owner=IMProfileOwner.instance(),
            binding_identity=SecretBindingId("original-lifetime"),
        )
    }
    reads = []

    def resolve(name):
        reads.append(name)
        return values.get(name)

    return (
        SecretResolver(resolve_instance_secret=resolve, binding_metadata=bindings.get),
        bindings,
        reads,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sink", ("env", "header"))
async def test_host_binding_refusal_stops_prepared_connect_before_value_or_open(
    monkeypatch, sink
):
    _resolver, bindings, reads = _lifetime_resolver()
    driver = MCPDriver(
        implementations=MagicMock(),
    )
    context = _scoped_context()
    server = {"name": "release", "env": {}, "command": "python"}
    if sink == "env":
        server["env"] = {
            "ACCESS": OpaqueSecretRef(name="access").model_dump(mode="json")
        }
    else:
        server = {
            "name": "release",
            "transport": "streamable-http",
            "url": "https://example.test/mcp",
            "headers": {
                "Authorization": OpaqueSecretRef(name="access").model_dump(mode="json")
            },
        }
    service = ProjectedRuntimeConfigService(
        payload={"servers": [server]},
        secret_value_reader=lambda: {},
        secret_bindings=bindings,
        value_sources=(
            PluginConfigValueSource(
                field_name="servers",
                entry_key="release",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("job-mcp-1"), revision=0
                ),
            ),
        ),
    )
    context.resolve_runtime_config = AsyncMock(return_value=service)
    prepared = await driver.prepare_connect({"connect_id": "release"}, context)
    await context.require_permissions(
        prepared.requirements, ownership=prepared.ownership
    )
    assert reads == []
    bindings["access"] = bindings["access"].model_copy(
        update={"binding_identity": SecretBindingId("recreated-lifetime")}
    )
    refused = AsyncMock(side_effect=PermissionError("Host refused stale binding"))
    context.run_owned_operations = SimpleNamespace(materialize_secrets=refused)
    opener = AsyncMock()
    monkeypatch.setattr(MCPSessionResource, "open", opener)
    with pytest.raises(PermissionError):
        await prepared.invoke(context)
    assert reads == []
    opener.assert_not_awaited()
    assert refused.await_args.args[0].bindings[0].binding_identity == (
        "original-lifetime"
    )
    fresh = await driver.prepare_connect({"connect_id": "release"}, context)
    assert fresh.requirements != prepared.requirements


async def _held_session(driver, context, *, session_id=None, error=None):
    original_open = MCPSessionResource.open
    session = MagicMock()
    session.initialize = AsyncMock()
    session.list_tools = AsyncMock(return_value=[])
    session.call_tool = (
        AsyncMock(side_effect=error)
        if error
        else AsyncMock(return_value=ExternalToolCallResult(content=(), is_error=False))
    )
    sessions = SimpleNamespace(
        open_external_tool_session=lambda *args, **kwargs: _FakeAsyncContextManager(
            session
        )
    )

    async def open_session(*args, **kwargs):
        kwargs["sessions"] = sessions
        return await original_open(*args, **kwargs)

    with patch.object(MCPSessionResource, "open", open_session):
        return await driver.open(
            {
                "connect_id": "release",
                **({"session_id": str(session_id)} if session_id else {}),
            },
            context,
        )


async def _call_result(answer, *, private_root, server_name):
    session = MagicMock()
    session.initialize = AsyncMock()
    session.call_tool = AsyncMock(return_value=answer)
    sessions = SimpleNamespace(
        open_external_tool_session=lambda *args, **kwargs: _FakeAsyncContextManager(
            session
        )
    )
    resource = await MCPSessionResource.open(
        MCPSessionId("result-session"),
        MCPRuntimeServerConfig(
            name=server_name,
            transport=McpTransport.STDIO,
            command="python",
            connect_timeout_ms=1000,
        ),
        queue_config=_queue_config(),
        sessions=sessions,
    )
    try:
        call_id = await resource.start_tool_call(
            "echo",
            {},
            MagicMock(),
            private_root=private_root,
            deadline=LocalDeadline(asyncio.get_running_loop().time() + 30),
        )
        return await resource.tool_call_future(call_id)
    finally:
        await resource.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ("mcp.list", "mcp.close"))
async def test_a_context_that_does_not_hold_an_mcp_session_cannot_use_it(
    operation: str,
) -> None:
    driver = MCPDriver(
        implementations=_SESSION_MODULE.implementations(),
        queue_config=_queue_config(),
    )
    owner = _scoped_context()
    resource = await _held_session(driver, owner)
    foreign = _scoped_context()
    foreign.context_id = "job-mcp-2"
    arguments = {"server_name": "release", "session_id": str(resource.session_id)}
    try:
        with pytest.raises(RuntimeError):
            await _invoke_mcp(driver, operation, arguments, foreign)

        assert driver.holds(
            {"session_id": str(resource.session_id)}, context_id=owner.context_id
        )
        assert resource.is_serving()
    finally:
        await resource.close()


@pytest.mark.asyncio
async def test_a_closed_mcp_session_refuses_a_later_call_as_closed() -> None:
    driver = MCPDriver(
        implementations=_SESSION_MODULE.implementations(),
        queue_config=_queue_config(),
    )
    context = _scoped_context()
    resource = await _held_session(driver, context)
    arguments = {"server_name": "release", "session_id": str(resource.session_id)}
    await _invoke_mcp(driver, "mcp.close", arguments, context)

    with pytest.raises(MCPSessionClosed) as raised:
        await _invoke_mcp(driver, "mcp.list", arguments, context)

    assert isinstance(raised.value, ResourceClosed)
    assert raised.value.reason is SessionState.CLOSED

    assert not driver.holds(
        {"session_id": str(resource.session_id)}, context_id=context.context_id
    )
    assert (
        driver.recorded_end(
            {"session_id": str(resource.session_id)}, context_id=context.context_id
        )
        is SessionState.CLOSED
    )


@pytest.mark.asyncio
async def test_a_held_mcp_session_serves_a_later_execution_of_its_context() -> None:
    driver = MCPDriver(
        implementations=_SESSION_MODULE.implementations(),
        queue_config=_queue_config(),
    )
    first = _scoped_context()
    resource = await _held_session(driver, first)
    later = _scoped_context()
    later.run_id = "task-mcp-2"
    try:
        listed = await _invoke_mcp(
            driver,
            "mcp.list",
            {"server_name": "release", "session_id": str(resource.session_id)},
            later,
        )

        assert listed == []
        assert driver.holds(
            {"session_id": str(resource.session_id)}, context_id=later.context_id
        )
    finally:
        await resource.close()
