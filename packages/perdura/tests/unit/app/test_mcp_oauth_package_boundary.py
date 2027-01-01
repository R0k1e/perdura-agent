from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from helpers.process_scratch import process_scratch_for_tests
from httpx import AsyncBaseTransport, AsyncClient, MockTransport, Request, Response
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.runtime_settings import McpTransport
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.mcp_oauth_protocol import ClientRegistration
from perdura.app.mcp_oauth_use_cases import (
    CompositeMcpOAuthServerResolver,
    McpOAuthApplicationService,
    McpOAuthServerDescriptor,
    McpOAuthServerOrigin,
    McpOAuthStatus,
    PackageMcpOAuthServerResolver,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.security.mcp_oauth_state import (
    JsonFileMcpOAuthStateStore,
)
from perdura.infra.plugin.mcp_oauth import InstalledPackageMcpOAuthAdapter
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    build_canonical_plugin_package,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)

_HOST = "http://127.0.0.1:8420"


class _Runtime:
    pass


class _PackagePort:
    def __init__(self) -> None:
        self.bound: list[tuple[str, OpaqueSecretRef]] = []

    def resolve_package_server(
        self, runtime: object, connect_id: str
    ) -> McpOAuthServerDescriptor:
        del runtime
        if connect_id != "linear/cloud":
            raise LookupError(f"unknown package MCP server {connect_id!r}")
        return McpOAuthServerDescriptor(
            connect_id="linear/cloud",
            plugin_name="linear",
            plugin_version="1.2.3",
            origin=McpOAuthServerOrigin.PACKAGE,
            transport=McpTransport.STREAMABLE_HTTP,
            url="https://mcp.linear.example/mcp",
        )

    async def bind_builtin_mcp_credential(
        self,
        runtime: object,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: object,
    ) -> None:
        del runtime, idempotency_key
        self.bound.append((descriptor.connect_id, reference))


class _OwnerlessPort:
    def resolve(self, runtime: object, connect_id: str) -> McpOAuthServerDescriptor:
        del runtime
        return McpOAuthServerDescriptor(
            connect_id=connect_id,
            plugin_name="tool-mcp",
            plugin_version="1.0.0",
            origin=McpOAuthServerOrigin.OWNERLESS,
            transport=McpTransport.STREAMABLE_HTTP,
            url="https://ownerless.example/mcp",
        )

    async def bind_access_token(
        self,
        runtime: object,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: object,
    ) -> None:
        del runtime, descriptor, reference, idempotency_key


class _Secrets:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str]] = []
        self.values: dict[str, str] = {}
        self.commands: list[object] = []

    async def store(self, name: str, value: str, command_id: object) -> None:
        self.commands.append(command_id)
        self.writes.append((name, value))
        self.values[name] = value

    async def holds(self, name: str) -> bool:
        return name in self.values

    async def write_instance_secret(
        self,
        runtime: object,
        name: str,
        plaintext: str,
        idempotency_key: object,
    ) -> object:
        del runtime, idempotency_key
        self.writes.append((name, plaintext))
        self.values[name] = plaintext
        return object()

    def resolve_instance_secret(self, runtime: object, name: str | None) -> str | None:
        del runtime
        return None if name is None else self.values.get(name)


class _PackageState:
    def __init__(
        self,
        binding: PluginBinding,
        package: object,
        tool_binding: PluginBinding,
    ) -> None:
        self._binding = binding
        self._package = package
        self._tool_binding = tool_binding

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

    def content(self, record: object) -> bytes:
        del record
        return self._content


class _PackageRuntime:
    def __init__(self, binding: PluginBinding, package: object, content: bytes) -> None:
        tool_binding = PluginBinding(
            name=PluginName("tool-mcp"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("0" * 64),
            binding_message_id=MessageId("tool-binding-message"),
        )
        self.state = SimpleNamespace(
            plugins=_PackageState(binding, package, tool_binding),
            resources=SimpleNamespace(require=lambda resource_id: resource_id),
        )
        self._resources = _ResourceService(content)

    def instance_resource_service(self) -> _ResourceService:
        return self._resources


class _ConfigPlugin:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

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


def _package_runtime(tmp_path: Path) -> _PackageRuntime:
    root = tmp_path / "linear"
    root.mkdir()
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "linear",
                "version": "1.0.0",
                "description": "Linear MCP connector",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "dev.perdura").mkdir()
    (root / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    del ctx\n",
        encoding="utf-8",
    )
    (root / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "cloud": {
                        "type": "streamable-http",
                        "url": "https://mcp.linear.example/mcp",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    content = build_canonical_plugin_package(root).content
    digest = PluginContentDigest(sha256(content).hexdigest())
    binding = PluginBinding(
        name=PluginName("linear"),
        version=PluginVersion("1.0.0"),
        content_digest=digest,
        binding_message_id=MessageId("binding-message"),
    )
    package = SimpleNamespace(
        package_id=ResourceId("linear-package"),
        version=PluginVersion("1.0.0"),
    )
    return _PackageRuntime(binding, package, content)


def _transport(handler: Callable[[Request], Response]) -> AsyncBaseTransport:
    return MockTransport(handler)


def _metadata(request: Request) -> Response:
    if request.url == "https://mcp.linear.example/mcp":
        return Response(
            401,
            headers={
                "WWW-Authenticate": (
                    'Bearer resource="https://mcp.linear.example/mcp", '
                    'resource_metadata="https://mcp.linear.example/.well-known/protected"'
                )
            },
            request=request,
        )
    if request.url == "https://mcp.linear.example/.well-known/protected":
        return Response(
            200,
            json={
                "resource": "https://mcp.linear.example/mcp",
                "authorization_servers": ["https://issuer.example.test"],
            },
            request=request,
        )
    if request.url == (
        "https://issuer.example.test/.well-known/oauth-authorization-server"
    ):
        return Response(
            200,
            json={
                "issuer": "https://issuer.example.test",
                "authorization_endpoint": "https://issuer.example.test/authorize",
                "token_endpoint": "https://issuer.example.test/token",
            },
            request=request,
        )
    if request.url == "https://issuer.example.test/token":
        return Response(
            200,
            json={
                "access_token": "linear-access",  # pragma: allowlist secret
                "refresh_token": "linear-refresh",  # pragma: allowlist secret
                "token_type": "Bearer",
            },
            request=request,
        )
    raise AssertionError(f"unexpected OAuth fixture request: {request.url!s}")


def _state(url: str) -> str:
    return parse_qs(urlsplit(url).query)["state"][0]


def _service(
    tmp_path: Path,
    port: _PackagePort,
    secrets: _Secrets,
) -> McpOAuthApplicationService:
    package = PackageMcpOAuthServerResolver(port)
    resolver = CompositeMcpOAuthServerResolver(
        ownerless=_OwnerlessPort(),
        package=package,
    )
    state = JsonFileMcpOAuthStateStore(tmp_path / "oauth.json", clock=lambda: 100.0)
    return McpOAuthApplicationService(
        state_store=state,
        resolver=resolver,
        secrets=secrets,
        access_tokens=secrets,
        client_factory=lambda: AsyncClient(transport=_transport(_metadata)),
        clock=lambda: 100.0,
    )


@pytest.mark.asyncio
async def test_qualified_id_uses_package_port_and_binds_only_opaque_credential(
    tmp_path: Path,
) -> None:
    port = _PackagePort()
    secrets = _Secrets()
    service = _service(tmp_path, port, secrets)

    start = await service.begin(
        _Runtime(),
        "linear/cloud",
        scopes=("issues:read",),
        client=ClientRegistration(client_id="linear-client"),
        host_url=_HOST,
    )
    result = await service.callback(
        _Runtime(),
        state=_state(start.authorization_url),
        code="authorization-code",
        issuer="https://issuer.example.test",
        host_url=_HOST,
    )

    assert result.status == "authorized"
    descriptor = port.resolve_package_server(_Runtime(), "linear/cloud")
    assert descriptor.transport is McpTransport.STREAMABLE_HTTP
    assert port.bound == [("linear/cloud", OpaqueSecretRef(name=secrets.writes[0][0]))]
    assert port.bound[0][1].name != "linear-access"


@pytest.mark.asyncio
async def test_ownerless_config_cannot_satisfy_qualified_package_identity(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path, _PackagePort(), _Secrets())

    with pytest.raises(LookupError, match="unknown package MCP server"):
        await service.begin(
            _Runtime(),
            "tool-mcp/cloud",
            scopes=(),
            client=ClientRegistration(client_id="client"),
            host_url=_HOST,
        )


@pytest.mark.asyncio
async def test_restart_reuses_the_stored_grant(
    tmp_path: Path,
) -> None:
    port = _PackagePort()
    secrets = _Secrets()
    service = _service(tmp_path, port, secrets)
    start = await service.begin(
        _Runtime(),
        "linear/cloud",
        scopes=(),
        client=ClientRegistration(client_id="linear-client"),
        host_url=_HOST,
    )
    await service.callback(
        _Runtime(),
        state=_state(start.authorization_url),
        code="authorization-code",
        issuer="https://issuer.example.test",
        host_url=_HOST,
    )

    reopened_state = JsonFileMcpOAuthStateStore(
        tmp_path / "oauth.json", clock=lambda: 100.0
    )
    restarted = McpOAuthApplicationService(
        state_store=reopened_state,
        resolver=CompositeMcpOAuthServerResolver(
            ownerless=_OwnerlessPort(),
            package=PackageMcpOAuthServerResolver(port),
        ),
        secrets=secrets,
        access_tokens=secrets,
        client_factory=lambda: AsyncClient(transport=_transport(_metadata)),
        clock=lambda: 100.0,
    )

    restored = await restarted.status(_Runtime(), "linear/cloud")
    assert restored.status is McpOAuthStatus.AUTHORIZED
    assert restored.access_token_present

    secrets.values.clear()
    revoked = await restarted.status(_Runtime(), "linear/cloud")
    assert revoked.status is McpOAuthStatus.NEEDS_AUTHORIZATION


def test_package_resolver_rejects_ownerless_descriptor() -> None:
    class WrongOriginPort(_PackagePort):
        def resolve_package_server(
            self, runtime: object, connect_id: str
        ) -> McpOAuthServerDescriptor:
            del runtime
            return McpOAuthServerDescriptor(
                connect_id=connect_id,
                plugin_name="tool-mcp",
                plugin_version="1.0.0",
                origin=McpOAuthServerOrigin.OWNERLESS,
                transport=McpTransport.STREAMABLE_HTTP,
                url="https://ownerless.example/mcp",
            )

    resolver = PackageMcpOAuthServerResolver(WrongOriginPort())
    with pytest.raises(TypeError, match="non-package descriptor"):
        resolver.resolve(_Runtime(), "linear/cloud")


@pytest.mark.asyncio
async def test_installed_package_adapter_reads_declaration_and_preserves_credential_units(
    tmp_path: Path,
) -> None:
    runtime = _package_runtime(tmp_path)
    config = _ConfigPlugin({"servers": [], "credentials": []})
    adapter = InstalledPackageMcpOAuthAdapter(
        plugins=config,
        package_archive=CanonicalPluginArchiveAdapter(process_scratch_for_tests()),
        registry=PluginRegistry(),
    )

    descriptor = adapter.resolve_package_server(runtime, "linear/cloud")
    await adapter.bind_builtin_mcp_credential(
        runtime,
        descriptor,
        OpaqueSecretRef(name="mcp.oauth.linear.access"),
        IdempotencyKey("bind-linear"),
    )

    assert descriptor.plugin_name == "linear"
    assert descriptor.plugin_version == "1.0.0"
    assert descriptor.transport is McpTransport.STREAMABLE_HTTP
    assert descriptor.url == "https://mcp.linear.example/mcp"
    assert config.values["credentials"] == [
        {
            "connect_id": "linear/cloud",
            "env": {},
            "query_credentials": None,
            "userinfo": None,
            "headers": {
                "Authorization": {
                    "kind": "opaque_secret_ref",
                    "name": "mcp.oauth.linear.access",
                },
            },
        }
    ]


def test_installed_package_adapter_refuses_a_missing_declaration(
    tmp_path: Path,
) -> None:
    runtime = _package_runtime(tmp_path)
    adapter = InstalledPackageMcpOAuthAdapter(
        plugins=_ConfigPlugin({"servers": [], "credentials": []}),
        package_archive=CanonicalPluginArchiveAdapter(process_scratch_for_tests()),
        registry=PluginRegistry(),
    )

    with pytest.raises(LookupError, match="matches=0"):
        adapter.resolve_package_server(runtime, "linear/missing")
