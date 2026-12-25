"""Package-owned OAuth materialization through a real local MCP HTTP server."""

from __future__ import annotations

import asyncio
import json
import signal
from functools import partial
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.builtin_plugins import load_builtin_plugin
from helpers.json_narrowing import as_dict, as_list
from helpers.mcp_component_authority import bind_component_authority
from helpers.mcp_fixture import running_mcp_fixture
from helpers.mcp_sessions import invoke_prepared_mcp
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.shell_runtime import default_shell_runtime_services
from mcp.server.fastmcp import FastMCP
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.ownership import (
    INSTANCE_CONTRIBUTION_OWNER,
    IMProfileOwner,
    PluginBinding,
)
from perdura.abi.plugin.permission import McpServerPermissionObject
from perdura.abi.plugin.runtime_settings import (
    McpPackageServer,
    McpServerDeclaration,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.abi.tool.handle_ready import HandleCompletion, HandleCompletionWithResult
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.secret_resolver import secret_resolver_from_mapping
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.plugin.mcp_oauth import InstalledPackageMcpOAuthAdapter
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    build_canonical_plugin_package,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
    RunId,
    SecretBindingId,
    SecretName,
)
from sse_starlette.sse import AppStatus


class _PackageState:
    def __init__(self, binding: PluginBinding, package: object) -> None:
        self._binding = binding
        self._package = package
        self._tool_binding = PluginBinding(
            name=PluginName("tool-mcp"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("0" * 64),
            binding_message_id=MessageId("tool-mcp-binding"),
        )

    def binding(self, name: PluginName) -> PluginBinding | None:
        if name == self._tool_binding.name:
            return self._tool_binding
        return self._binding if name == self._binding.name else None

    def package(self, name: PluginName, version: PluginVersion) -> object | None:
        if name != self._binding.name or version != self._binding.version:
            return None
        return self._package


class _ResourceService:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def read(self, resource_id: ResourceId) -> bytes:
        del resource_id
        return self._content


class _Runtime:
    def __init__(
        self,
        binding: PluginBinding,
        package: object,
        content: bytes,
    ) -> None:
        self.state = SimpleNamespace(plugins=_PackageState(binding, package))
        self._resources = _ResourceService(content)

    def instance_resource_service(self) -> _ResourceService:
        return self._resources


class _Config:
    def __init__(self) -> None:
        self.values: dict[str, object] = {"servers": [], "credentials": []}

    def read_instance_config(
        self,
        runtime: object,
        plugin_name: str,
    ) -> dict[str, object]:
        del runtime
        if plugin_name != "tool-mcp":
            raise LookupError(plugin_name)
        return dict(self.values)

    async def write_instance_config(
        self,
        runtime: object,
        plugin_name: str,
        plugin_version: str,
        values: dict[str, object],
        idempotency_key: object,
    ) -> object:
        del runtime, plugin_version, idempotency_key
        if plugin_name != "tool-mcp":
            raise LookupError(plugin_name)
        self.values = values
        return object()

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        if name != "tool-mcp":
            raise LookupError(name)
        return dict(self.values)

    def read_plugin_config_value_sources(self) -> tuple:
        return ()

    def read_secret_values(self) -> dict[str, str]:
        return {"mcp.oauth.linear.access": "fixture-linear-token"}

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return {
            "mcp.oauth.linear.access": SecretBindingMetadata(
                name=SecretName("mcp.oauth.linear.access"),
                owner=IMProfileOwner.instance(),
                binding_identity=SecretBindingId("linear-oauth-fixture-lifetime"),
            )
        }


class _RecordedHandleOperations:
    def __init__(self, config: _Config) -> None:
        self.config = config
        self.submissions: list[object] = []
        self.completions: list[HandleCompletion] = []
        self.completed = asyncio.Event()

    async def materialize_secrets(self, request):
        bindings = self.config.read_secret_bindings()
        assert request.bindings == tuple(bindings.values())
        return secret_resolver_from_mapping(
            self.config.read_secret_values(), bindings=bindings
        )

    async def submit_handle_operation(self, submission: object) -> None:
        self.submissions.append(submission)

    async def record_handle_operation_started(self, operation_id: object) -> None:
        del operation_id

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)
        self.completed.set()


def _mcp_fixture() -> FastMCP:
    mcp = FastMCP("linear-fixture", stateless_http=True)

    @mcp.tool()
    def linear_read_only(project: str) -> str:
        return f"read-only project={project}"

    return mcp


def _package_runtime(tmp_path: Path, url: str) -> tuple[_Runtime, _Config, Path]:
    root = tmp_path / "linear"
    root.mkdir()
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "linear",
                "version": "1.0.0",
                "description": "Linear MCP connector",
            }
        ),
        encoding="utf-8",
    )
    (root / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "cloud": {
                        "type": "streamable-http",
                        "url": url,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    content = build_canonical_plugin_package(root).content
    binding = PluginBinding(
        name=PluginName("linear"),
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest(sha256(content).hexdigest()),
        binding_message_id=MessageId("linear-binding"),
    )
    package = SimpleNamespace(
        package_id=ResourceId("linear-package"),
        version=PluginVersion("1.0.0"),
    )
    return _Runtime(binding, package, content), _Config(), root


@pytest.mark.asyncio
async def test_package_oauth_materializes_bearer_and_reaches_real_mcp_call(
    tmp_path: Path,
) -> None:
    authorization_headers: list[str | None] = []
    async with running_mcp_fixture(_mcp_fixture(), authorization_headers) as url:
        runtime, config, package_root = _package_runtime(tmp_path, url)
        archive = CanonicalPluginArchiveAdapter(process_scratch_for_tests())
        adapter = InstalledPackageMcpOAuthAdapter(
            plugins=config,
            package_archive=archive,
            registry=PluginRegistry(),
        )
        descriptor = adapter.resolve_package_server(runtime, "linear/cloud")
        await adapter.bind_builtin_mcp_credential(
            runtime,
            descriptor,
            OpaqueSecretRef(name="mcp.oauth.linear.access"),
            IdempotencyKey("bind-linear"),
        )

        declaration = McpServerDeclaration(
            key="cloud",
            type=descriptor.transport,
            url=descriptor.url,
        )
        package_server = McpPackageServer(
            plugin_name="linear",
            declaration=declaration,
            package_root=package_root.resolve(),
            data_root=(tmp_path / "linear-data").resolve(),
            owner=IMProfileOwner.instance(),
        )
        assert config.values["credentials"] == [
            {
                "connect_id": "linear/cloud",
                "env": {},
                "headers": {
                    "Authorization": {
                        "kind": "opaque_secret_ref",
                        "name": "mcp.oauth.linear.access",
                    }
                },
                "query_credentials": None,
                "userinfo": None,
            }
        ]
        config_service = _Config()
        config_service.values = config.values

        async def resolve_runtime_config(_name: str) -> _Config:
            return config_service

        async def resolve_package_mcp_servers() -> tuple[McpPackageServer, ...]:
            return (package_server,)

        context = SimpleNamespace(
            context_id=ContextId("context-linear"),
            run_id=RunId("run-linear"),
            resolve_runtime_config=resolve_runtime_config,
            resolve_package_mcp_servers=resolve_package_mcp_servers,
            run_owned_operations=_RecordedHandleOperations(config_service),
            private_root=tmp_path,
            instance_id="instance-linear",
        )

        endpoint = prepare_mcp_http_endpoint(
            url,
            query_credentials=None,
            userinfo=None,
            instance_id=InstanceId(context.instance_id),
            resolver=None,
        )
        binding = config_service.read_secret_bindings()["mcp.oauth.linear.access"]
        bind_component_authority(
            context,
            targets=(
                McpServerPermissionObject(
                    instance_id=InstanceId(context.instance_id),
                    owner=package_server.owner,
                    name=package_server.connect_id,
                    endpoint_identity=endpoint.identity,
                ),
                secret_binding_object(InstanceId(context.instance_id), binding),
            ),
        )

        def secret_resolver_factory(*, context_id: ContextId, run_id: RunId | None):
            del context_id, run_id
            return secret_resolver_from_mapping(
                config_service.read_secret_values(),
                bindings={
                    "mcp.oauth.linear.access": SecretBindingMetadata(
                        name=SecretName("mcp.oauth.linear.access"),
                        owner=IMProfileOwner.instance(),
                        binding_identity=SecretBindingId(
                            "linear-oauth-fixture-lifetime"
                        ),
                    )
                },
            )

        drivers = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)
        status = load_builtin_plugin(
            PluginContext(
                plugin_name="tool-mcp",
                registry=PluginRegistry(),
                driver_registry=drivers,
                egress=host_configured_egress,
                shell_runtime=default_shell_runtime_services(),
                context_secret_resolver_factory=secret_resolver_factory,
            ),
            "tool-mcp",
        )
        assert status.status is PluginLoadStatus.LOADED, status.error
        registrar = drivers.require_execution_registrar(
            "mcp.connect", scope=INSTANCE_CONTRIBUTION_OWNER
        )
        mcp_operations = {
            item.name: partial(invoke_prepared_mcp, item) for item in registrar.ops()
        }
        connected = as_dict(
            await mcp_operations["mcp.connect"](
                {"connect_id": "linear/cloud"}, context
            ),
            description="connected MCP session",
        )
        session_id = str(connected["session_id"])
        tools = await mcp_operations["mcp.list"](
            {"server_name": "linear/cloud", "session_id": session_id},
            context,
        )
        assert any(
            as_dict(item, description="MCP tool")["name"] == "linear_read_only"
            for item in as_list(tools, description="tools")
        )

        call = await mcp_operations["mcp.call"](
            {
                "server_name": "linear/cloud",
                "session_id": session_id,
                "tool": "linear_read_only",
                "arguments": {"project": "PERDURA"},
            },
            context,
        )
        operations = context.run_owned_operations
        await asyncio.wait_for(
            operations.completed.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert as_dict(call, description="MCP call")["operation_id"]
        assert len(operations.completions) == 1
        completion = operations.completions[0]
        assert isinstance(completion, HandleCompletionWithResult)
        assert completion.result.value == {
            "content": [
                {
                    "type": "structured",
                    "structured": {"result": "read-only project=PERDURA"},
                },
                {"type": "text", "text": "read-only project=PERDURA"},
            ]
        }
        assert authorization_headers
        assert all(
            value == "Bearer fixture-linear-token" for value in authorization_headers
        )
        await mcp_operations["mcp.close"](
            {"server_name": "linear/cloud", "session_id": session_id}, context
        )


pytestmark = pytest.mark.contract_family("runtime.mcp")


@pytest.mark.asyncio
async def test_mcp_fixture_lifetimes_preserve_process_signal_and_sse_state() -> None:
    signals = (signal.SIGINT, signal.SIGTERM)
    handlers = tuple(signal.getsignal(number) for number in signals)
    should_exit = AppStatus.should_exit
    for _ in range(2):
        async with running_mcp_fixture(_mcp_fixture()):
            assert tuple(signal.getsignal(number) for number in signals) == handlers
        assert AppStatus.should_exit is should_exit
        assert tuple(signal.getsignal(number) for number in signals) == handlers
