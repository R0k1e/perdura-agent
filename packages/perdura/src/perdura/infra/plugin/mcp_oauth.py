"""Package-owned MCP OAuth mapping through the existing Plugin authorities."""

from __future__ import annotations

from typing import Final, Protocol

from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.runtime_settings import (
    McpCredentialBinding,
    MCPSettingsView,
    McpTransport,
    qualified_mcp_connect_id,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.mcp_oauth_use_cases import (
    McpOAuthServerDescriptor,
    McpOAuthServerOrigin,
    PackageMcpOAuthServerPort,
)
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.package import PluginPackageArchive
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PluginName
from pydantic import TypeAdapter
from returns.result import Failure

_MCP_PLUGIN_NAME: Final[str] = "tool-mcp"
_MCP_SETTINGS_ADAPTER = TypeAdapter(MCPSettingsView)


class PackageMcpOAuthConfigPort(Protocol):
    def read_instance_config(
        self,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
    ) -> dict[str, object]: ...

    async def write_instance_config(
        self,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
    ) -> object: ...


class InstalledPackageMcpOAuthAdapter(PackageMcpOAuthServerPort):
    """Resolve package MCP declarations and persist only opaque credentials."""

    def __init__(
        self,
        *,
        plugins: PackageMcpOAuthConfigPort,
        package_archive: PluginPackageArchive,
        registry: PluginRegistry,
    ) -> None:
        self._plugins = plugins
        self._package_archive = package_archive
        self._registry = registry

    def resolve_package_server(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthServerDescriptor:
        plugin_name, server_key = _split_connect_id(connect_id)
        binding = runtime.state.plugins.binding(PluginName(plugin_name))
        if binding is None:
            raise LookupError(
                "Package MCP OAuth requires an exact instance binding; "
                f"connect_id={connect_id!r} plugin_name={plugin_name!r}"
            )
        if str(binding.name) != plugin_name:
            raise ValueError(
                "Package MCP OAuth binding name differs from the qualified identity; "
                f"connect_id={connect_id!r} binding_name={str(binding.name)!r}"
            )

        content, package_version = self._package_content(runtime, binding)
        parsed = self._package_archive.read_content(content)
        if isinstance(parsed, Failure):
            raise ValueError(
                "Package MCP OAuth package content is not a canonical package; "
                f"connect_id={connect_id!r} failure={parsed.failure()!r}"
            )
        package = parsed.unwrap()
        if package.content_digest != binding.content_digest:
            raise ValueError(
                "Package MCP OAuth package digest differs from the exact binding; "
                f"connect_id={connect_id!r} expected={str(binding.content_digest)!r} "
                f"actual={str(package.content_digest)!r}"
            )
        declarations = tuple(
            declaration
            for declaration in self._package_archive.discover_mcp_servers(package)
            if declaration.key == server_key
        )
        if len(declarations) != 1:
            raise LookupError(
                "Package MCP OAuth declaration identity is not unique; "
                f"connect_id={connect_id!r} matches={len(declarations)}"
            )
        declaration = declarations[0]
        if (
            declaration.transport
            not in {
                McpTransport.STREAMABLE_HTTP,
                McpTransport.SSE,
            }
            or declaration.url is None
        ):
            raise ValueError(
                "Package MCP OAuth requires a remote HTTP declaration; "
                f"connect_id={connect_id!r} transport={declaration.transport.value!r}"
            )
        return McpOAuthServerDescriptor(
            connect_id=qualified_mcp_connect_id(plugin_name, server_key),
            plugin_name=plugin_name,
            plugin_version=package_version,
            origin=McpOAuthServerOrigin.PACKAGE,
            transport=declaration.transport,
            url=declaration.url,
        )

    async def bind_builtin_mcp_credential(
        self,
        runtime: PluginCatalogRuntime,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
    ) -> None:
        if descriptor.origin is not McpOAuthServerOrigin.PACKAGE:
            raise TypeError(
                "InstalledPackageMcpOAuthAdapter only accepts package descriptors; "
                f"connect_id={descriptor.connect_id!r} origin={descriptor.origin.value!r}"
            )
        self.resolve_package_server(runtime, descriptor.connect_id)
        binding = runtime.state.plugins.binding(PluginName(_MCP_PLUGIN_NAME))
        if binding is None:
            raise LookupError(
                "Package MCP OAuth credential binding requires tool-mcp to be bound; "
                f"connect_id={descriptor.connect_id!r}"
            )
        current_values = self._plugins.read_instance_config(runtime, _MCP_PLUGIN_NAME)
        settings = _MCP_SETTINGS_ADAPTER.validate_python(current_values)
        credentials: list[McpCredentialBinding] = []
        for credential in settings.credentials:
            if credential.connect_id == descriptor.connect_id:
                continue
            if any(
                existing.connect_id == credential.connect_id for existing in credentials
            ):
                raise ValueError(
                    "Package MCP OAuth cannot preserve duplicate credential bindings; "
                    f"connect_id={credential.connect_id!r}"
                )
            credentials.append(credential)
        credentials.append(
            McpCredentialBinding(
                connect_id=descriptor.connect_id,
                headers={"Authorization": reference},
            )
        )
        values: dict[str, object] = {
            "servers": [server.model_dump(mode="json") for server in settings.servers],
            "credentials": [
                credential.model_dump(mode="json") for credential in credentials
            ],
        }
        await self._plugins.write_instance_config(
            runtime,
            _MCP_PLUGIN_NAME,
            str(binding.version),
            values,
            _binding_idempotency_key(descriptor.connect_id, reference),
        )

    def _package_content(
        self,
        runtime: PluginCatalogRuntime,
        binding: PluginBinding,
    ) -> tuple[bytes, str]:
        package = runtime.state.plugins.package(
            binding.name,
            binding.version,
        )
        if package is not None:
            return (
                runtime.instance_resource_service().content(
                    runtime.state.resources.require(package.package_id)
                ),
                str(package.version),
            )
        registered = self._registry.plugin_package(
            str(binding.name),
            str(binding.version),
        )
        if registered is None:
            raise LookupError(
                "Package MCP OAuth package is absent from the Catalog and registry; "
                f"name={str(binding.name)!r} version={str(binding.version)!r}"
            )
        return registered.content, str(registered.manifest.version)


def _split_connect_id(connect_id: str) -> tuple[str, str]:
    parts = connect_id.split("/")
    if len(parts) != 2:
        raise LookupError(
            "Package MCP OAuth identity must be <plugin>/<server-key>; "
            f"connect_id={connect_id!r}"
        )
    qualified_mcp_connect_id(parts[0], parts[1])
    return parts[0], parts[1]


def _binding_idempotency_key(
    connect_id: str,
    reference: OpaqueSecretRef,
) -> IdempotencyKey:
    return IdempotencyKey(f"mcp-oauth-bind-{connect_id}-{reference.name}")


__all__ = ["InstalledPackageMcpOAuthAdapter", "PackageMcpOAuthConfigPort"]
