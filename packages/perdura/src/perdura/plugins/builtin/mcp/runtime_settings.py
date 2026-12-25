"""MCP origin merge, credential resolution, and launch materialization."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.mcp_endpoint import (
    PreparedMcpHttpEndpoint,
    materialize_mcp_http_endpoint,
)
from perdura.abi.plugin.mcp_oauth import McpOAuthTransportAuthorization
from perdura.abi.plugin.mcp_runtime import (
    CodexAppRuntimeServerConfig,
    ExternalToolRuntimeConfig,
    MCPRuntimeServerConfig,
)
from perdura.abi.plugin.runtime_settings import (
    MCP_DEFAULT_CONNECT_TIMEOUT_MS,
    CodexAppPackageServer,
    EffectiveMcpServer,
    MCPConfigValue,
    McpCredentialBinding,
    McpPackageServer,
    MCPServerConfig,
    MCPSettingsView,
    MCPTextValue,
    McpTransport,
    PackageMcpServer,
    ToolRuntimeConfigServicePort,
    classify_mcp_http_endpoint,
)
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadataReader,
    SecretNotBoundError,
    SecretResolverPort,
    contains_secret_reference,
    referenced_secret_names,
)
from perdura.plugins.builtin.mcp.config_models import MCPServerStatus
from pydantic import BaseModel, ConfigDict, Field

_PLACEHOLDER_PATTERN = re.compile(r"\$\{(PLUGIN_ROOT|PLUGIN_DATA)\}")


def read_mcp_runtime_settings(
    service: ToolRuntimeConfigServicePort,
) -> MCPSettingsView:
    return MCPSettingsView.model_validate(
        service.read_plugin_config_payload("tool-mcp")
    )


def resolve_mcp_runtime_servers(
    ownerless_servers: tuple[MCPServerConfig, ...],
    package_servers: tuple[PackageMcpServer, ...],
    credentials: tuple[McpCredentialBinding, ...],
    secret_resolver: SecretResolverPort | None,
    *,
    used_credentials: list[str] | None = None,
) -> tuple[ExternalToolRuntimeConfig, ...]:
    """Resolve two origins without allowing configuration to own package launch.

    Ownerless entries retain their complete operator configuration. Package
    entries contribute command, transport, URL, cwd, and non-secret values from
    their declaration; configuration contributes only the opaque credentials
    addressed by the package-qualified connect id.
    """

    _require_unique_names(ownerless_servers)
    _require_unique_package_ids(package_servers)
    credential_by_id = _credential_index(credentials)
    package_ids = {
        server.connect_id
        for server in package_servers
        if isinstance(server, McpPackageServer)
    }
    unknown_credentials = sorted(set(credential_by_id) - package_ids)
    if unknown_credentials:
        raise ValueError(
            "resolve_mcp_runtime_servers: credential binding has no package "
            f"server; connect_ids={unknown_credentials!r}"
        )

    resolved_ownerless = tuple(
        _resolve_ownerless_server(
            server,
            secret_resolver,
            used_credentials=used_credentials,
        )
        for server in ownerless_servers
    )
    resolved_packages: tuple[ExternalToolRuntimeConfig, ...] = tuple(
        _resolve_package_or_unauthorized(
            package_server,
            credential_by_id.get(package_server.connect_id),
            secret_resolver,
            used_credentials=used_credentials,
        )
        for package_server in package_servers
    )
    return resolved_ownerless + resolved_packages


class ResolvedMCPTransport(BaseModel):
    """Transient connection material and the exact URI values used."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    configuration: ExternalToolRuntimeConfig = Field(repr=False)
    credentials: tuple[str, ...] = Field(default=(), repr=False)
    derived_credentials: tuple[str, ...] = Field(default=(), repr=False)


def resolve_prepared_mcp_runtime_server(
    server: MCPServerConfig | PackageMcpServer,
    credentials: tuple[McpCredentialBinding, ...],
    *,
    endpoint: PreparedMcpHttpEndpoint | None,
    secret_resolver: SecretResolverPort | None,
) -> ResolvedMCPTransport:
    """Resolve only frozen declarations and admitted URI component bindings."""
    used_credentials: list[str] = []
    derived_credentials: tuple[str, ...] = ()
    if endpoint is not None:
        materialized = materialize_mcp_http_endpoint(endpoint, resolver=secret_resolver)
        url = materialized.url
        used_credentials.extend(materialized.credentials)
        derived_credentials = materialized.derived_credentials
        if isinstance(server, MCPServerConfig):
            server = server.model_copy(update={"url": url}, deep=True)
        elif isinstance(server, McpPackageServer):
            server = server.model_copy(
                update={
                    "declaration": server.declaration.model_copy(
                        update={"url": url}, deep=True
                    )
                },
                deep=True,
            )
        else:
            raise ValueError("Codex App MCP connections do not use an HTTP URI")
    if isinstance(server, MCPServerConfig):
        resolved = resolve_mcp_runtime_servers(
            (server,), (), (), secret_resolver, used_credentials=used_credentials
        )
    else:
        resolved = resolve_mcp_runtime_servers(
            (),
            (server,),
            credentials,
            secret_resolver,
            used_credentials=used_credentials,
        )
    if len(resolved) != 1:
        raise RuntimeError("Prepared MCP connection did not resolve exactly one server")
    return ResolvedMCPTransport(
        configuration=resolved[0],
        credentials=tuple(dict.fromkeys(used_credentials)),
        derived_credentials=derived_credentials,
    )


def read_resolved_mcp_runtime_settings(
    service: ToolRuntimeConfigServicePort,
    *,
    package_servers: tuple[PackageMcpServer, ...] = (),
    secret_resolver: SecretResolverPort | None = None,
) -> tuple[ExternalToolRuntimeConfig, ...]:
    settings = read_mcp_runtime_settings(service)
    return resolve_mcp_runtime_servers(
        settings.servers,
        package_servers,
        settings.credentials,
        secret_resolver,
    )


def mcp_server_status(server: ExternalToolRuntimeConfig) -> MCPServerStatus:
    """Whether one resolved server can be called now, as `mcp.list()` reports it.

    A managed Codex App connector authorizes through Codex itself, so only a
    launch-configured server is judged on its resolved credential. This reads
    configuration and sends nothing, so a server that owes no credential is
    available until it answers otherwise at connect.
    """

    if isinstance(server, MCPRuntimeServerConfig) and (
        server.credential_unbound
        or not McpOAuthTransportAuthorization.is_authorized(
            connect_id=server.name,
            transport=server.transport,
            headers=server.headers,
            credential_required=server.credential_required,
        )
    ):
        return MCPServerStatus.NEEDS_AUTHORIZATION
    return MCPServerStatus.AVAILABLE


def mcp_declared_server_status(
    server: MCPServerConfig | PackageMcpServer,
    credentials: McpCredentialBinding | None,
    *,
    resolver: SecretBindingMetadataReader | None,
) -> MCPServerStatus:
    """Inspect declaration and binding availability without resolving values."""
    if isinstance(server, CodexAppPackageServer):
        return MCPServerStatus.AVAILABLE
    declaration = server if isinstance(server, MCPServerConfig) else server.declaration
    if isinstance(server, MCPServerConfig):
        sources = {
            "env": {
                key: value.model_dump(mode="json") for key, value in server.env.items()
            },
            "headers": {
                key: value.model_dump(mode="json")
                for key, value in server.headers.items()
            },
        }
        query_credentials = server.query_credentials
        userinfo = server.userinfo
    else:
        sources = (
            {}
            if credentials is None
            else {"env": credentials.env, "headers": credentials.headers}
        )
        query_credentials = (
            None if credentials is None else credentials.query_credentials
        )
        userinfo = None if credentials is None else credentials.userinfo
    names = referenced_secret_names(sources)
    if declaration.transport is not McpTransport.STDIO:
        if declaration.url is None:
            return MCPServerStatus.NEEDS_AUTHORIZATION
        try:
            endpoint = classify_mcp_http_endpoint(
                declaration.url, query_credentials=query_credentials, userinfo=userinfo
            )
        except ValueError:
            return MCPServerStatus.NEEDS_AUTHORIZATION
        names = tuple(dict.fromkeys((*names, *endpoint.credential_names)))
    try:
        for name in names:
            if resolver is None:
                return MCPServerStatus.NEEDS_AUTHORIZATION
            resolver.binding_metadata(name)
    except SecretNotBoundError:
        return MCPServerStatus.NEEDS_AUTHORIZATION
    if declaration.transport is McpTransport.STDIO:
        return MCPServerStatus.AVAILABLE
    # A bound opaque header is available; its value and transport validity are
    # checked only when an authorized connection actually uses it.
    headers: Mapping[str, str]
    if isinstance(server, MCPServerConfig):
        authorization = next(
            (
                value
                for key, value in server.headers.items()
                if key.casefold() == "authorization"
            ),
            None,
        )
        if authorization is not None and contains_secret_reference(
            authorization.model_dump(mode="json")
        ):
            return MCPServerStatus.AVAILABLE
        headers = (
            {}
            if authorization is None
            else {"Authorization": authorization.value}
            if isinstance(authorization, MCPTextValue)
            else {}
        )
    else:
        if credentials is not None and any(
            key.casefold() == "authorization" for key in credentials.headers
        ):
            return MCPServerStatus.AVAILABLE
        headers = server.declaration.headers
    return (
        MCPServerStatus.AVAILABLE
        if McpOAuthTransportAuthorization.is_authorized(
            connect_id=server.name
            if isinstance(server, MCPServerConfig)
            else server.connect_id,
            transport=declaration.transport,
            headers=headers,
            credential_required=not isinstance(server, MCPServerConfig),
        )
        else MCPServerStatus.NEEDS_AUTHORIZATION
    )


def read_effective_mcp_servers(
    service: ToolRuntimeConfigServicePort,
    package_servers: tuple[PackageMcpServer, ...],
    *,
    secret_bindings: SecretBindingMetadataReader,
) -> tuple[EffectiveMcpServer, ...]:
    """Every effective server with the callable state `mcp.list()` reports."""

    settings = read_mcp_runtime_settings(service)
    credentials = _credential_index(settings.credentials)
    _require_unique_names(settings.servers)
    _require_unique_package_ids(package_servers)
    return tuple(
        EffectiveMcpServer(
            connect_id=server.name
            if isinstance(server, MCPServerConfig)
            else server.connect_id,
            description=server.description
            if isinstance(server, MCPServerConfig)
            else server.declaration.description
            if isinstance(server, McpPackageServer)
            else "",
            can_be_called=mcp_declared_server_status(
                server,
                credentials.get(
                    server.name
                    if isinstance(server, MCPServerConfig)
                    else server.connect_id
                ),
                resolver=secret_bindings,
            )
            is MCPServerStatus.AVAILABLE,
        )
        for server in (*settings.servers, *package_servers)
    )


async def read_effective_mcp_runtime_settings(
    ctx: StepKernelCtx,
    plugin_name: str,
    *,
    package_servers: tuple[PackageMcpServer, ...] = (),
    secret_resolver: SecretResolverPort,
) -> tuple[ExternalToolRuntimeConfig, ...]:
    service = await ctx.resolve_runtime_config(plugin_name)
    return read_resolved_mcp_runtime_settings(
        service,
        package_servers=package_servers,
        secret_resolver=secret_resolver,
    )


def expand_mcp_placeholder(
    value: str,
    *,
    plugin_root: Path,
    plugin_data: Path,
) -> str:
    """Expand the two runtime names once, without rescanning replacements."""

    replacements = {
        "PLUGIN_ROOT": str(plugin_root),
        "PLUGIN_DATA": str(plugin_data),
    }
    return _PLACEHOLDER_PATTERN.sub(
        lambda match: replacements[match.group(1)],
        value,
    )


def materialize_mcp_runtime_server(
    server: ExternalToolRuntimeConfig,
) -> ExternalToolRuntimeConfig:
    """Expand launch placeholders while leaving command, URL, and headers intact."""

    if isinstance(server, CodexAppRuntimeServerConfig):
        return server

    if server.package_root is None and _contains_runtime_placeholder(server):
        raise ValueError(
            "materialize_mcp_runtime_server: runtime placeholders require a "
            f"package root and data root; server={server.name!r}"
        )
    if _contains_runtime_placeholder(server) and server.data_root is None:
        raise ValueError(
            "materialize_mcp_runtime_server: package data root is missing for "
            f"server={server.name!r}"
        )
    if server.package_root is None or server.data_root is None:
        return server
    return server.model_copy(
        update={
            "args": tuple(
                expand_mcp_placeholder(
                    value,
                    plugin_root=server.package_root,
                    plugin_data=server.data_root,
                )
                for value in server.args
            ),
            "env": {
                key: expand_mcp_placeholder(
                    value,
                    plugin_root=server.package_root,
                    plugin_data=server.data_root,
                )
                for key, value in server.env.items()
            },
            "cwd": (
                expand_mcp_placeholder(
                    server.cwd,
                    plugin_root=server.package_root,
                    plugin_data=server.data_root,
                )
                if server.cwd is not None
                else None
            ),
        }
    )


def _resolve_ownerless_server(
    server: MCPServerConfig,
    secret_resolver: SecretResolverPort | None,
    *,
    used_credentials: list[str] | None = None,
) -> MCPRuntimeServerConfig:
    try:
        return _fill_ownerless_server(
            server, secret_resolver, used_credentials=used_credentials
        )
    except SecretNotBoundError:
        return MCPRuntimeServerConfig(
            name=server.name,
            transport=server.transport,
            command=server.command,
            args=server.args,
            description=server.description,
            url=server.url,
            credential_unbound=True,
            cwd=server.cwd,
            connect_timeout_ms=server.connect_timeout_ms,
        )


def _fill_ownerless_server(
    server: MCPServerConfig,
    secret_resolver: SecretResolverPort | None,
    *,
    used_credentials: list[str] | None = None,
) -> MCPRuntimeServerConfig:
    return MCPRuntimeServerConfig(
        name=server.name,
        transport=server.transport,
        command=server.command,
        args=server.args,
        env={
            key: _resolve_value(
                value,
                secret_resolver,
                sink="mcp.connect.env",
                used_credentials=used_credentials,
            )
            for key, value in server.env.items()
        },
        description=server.description,
        url=server.url,
        headers={
            key: _resolve_configured_header(
                key, value, secret_resolver, used_credentials=used_credentials
            )
            for key, value in server.headers.items()
        },
        cwd=server.cwd,
        connect_timeout_ms=server.connect_timeout_ms,
    )


def _resolve_package_or_unauthorized(
    package_server: PackageMcpServer,
    credentials: McpCredentialBinding | None,
    secret_resolver: SecretResolverPort | None,
    *,
    used_credentials: list[str] | None = None,
) -> ExternalToolRuntimeConfig:
    """A grant this owner cannot read leaves the package server unauthorized."""
    try:
        return _resolve_package_server(
            package_server,
            credentials,
            secret_resolver,
            used_credentials=used_credentials,
        )
    except SecretNotBoundError:
        return _resolve_package_server(
            package_server, None, secret_resolver, used_credentials=used_credentials
        )


def _resolve_package_server(
    package_server: PackageMcpServer,
    credentials: McpCredentialBinding | None,
    secret_resolver: SecretResolverPort | None,
    *,
    used_credentials: list[str] | None = None,
) -> ExternalToolRuntimeConfig:
    if isinstance(package_server, CodexAppPackageServer):
        if credentials is not None:
            raise ValueError(
                "_resolve_package_server: Codex App credentials belong to Codex; "
                f"server={package_server.connect_id!r}"
            )
        return CodexAppRuntimeServerConfig(
            name=package_server.connect_id,
            app_id=package_server.declaration.app_id,
            connect_timeout_ms=MCP_DEFAULT_CONNECT_TIMEOUT_MS,
        )
    declaration = package_server.declaration
    env = dict(declaration.env)
    headers = dict(declaration.headers)
    if credentials is not None:
        conflicting_env = sorted(set(env).intersection(credentials.env))
        if conflicting_env:
            raise ValueError(
                "_resolve_package_server: credentials may not override package "
                f"environment; server={package_server.connect_id!r} "
                f"keys={conflicting_env!r}"
            )
        conflicting_headers = sorted(set(headers).intersection(credentials.headers))
        if conflicting_headers:
            raise ValueError(
                "_resolve_package_server: credentials may not override package "
                f"headers; server={package_server.connect_id!r} "
                f"keys={conflicting_headers!r}"
            )
    env["PLUGIN_ROOT"] = str(package_server.package_root)
    env["PLUGIN_DATA"] = str(package_server.data_root)
    if credentials is not None:
        env.update(
            {
                key: _resolve_value(
                    reference,
                    secret_resolver,
                    sink="mcp.connect.env",
                    used_credentials=used_credentials,
                )
                for key, reference in credentials.env.items()
            }
        )
        headers.update(
            {
                key: _resolve_package_header(
                    key,
                    reference,
                    secret_resolver,
                    used_credentials=used_credentials,
                )
                for key, reference in credentials.headers.items()
            }
        )
    return MCPRuntimeServerConfig(
        name=package_server.connect_id,
        transport=declaration.transport,
        command=declaration.command,
        args=declaration.args,
        env=env,
        description=declaration.description,
        url=declaration.url,
        headers=headers,
        credential_required=declaration.transport is not McpTransport.STDIO,
        cwd=declaration.cwd,
        connect_timeout_ms=declaration.connect_timeout_ms,
        package_root=package_server.package_root,
        data_root=package_server.data_root,
    )


def _resolve_value(
    value: MCPConfigValue,
    secret_resolver: SecretResolverPort | None,
    *,
    sink: str,
    used_credentials: list[str] | None = None,
) -> str:
    packed: object = value if isinstance(value, OpaqueSecretRef) else value.value
    if not contains_secret_reference(packed) and not isinstance(value, OpaqueSecretRef):
        if not isinstance(packed, str):
            raise TypeError(
                f"{sink}: MCP configuration text must be str; "
                f"got {type(packed).__qualname__!r}"
            )
        return packed
    if secret_resolver is None:
        raise RuntimeError(
            f"{sink}: SecretResolver is required to fill a secret reference "
            "and none was bound"
        )
    filled = secret_resolver.resolve_allowed(packed, sink=sink)
    if not isinstance(filled.value, str):
        raise TypeError(
            f"{sink}: filled MCP configuration must be text; "
            f"got {type(filled.value).__qualname__!r}"
        )
    if used_credentials is not None:
        used_credentials.extend(filled.credentials)
    return filled.value


def _resolve_configured_header(
    name: str,
    value: MCPConfigValue,
    secret_resolver: SecretResolverPort | None,
    *,
    used_credentials: list[str] | None = None,
) -> str:
    """A stored token without a scheme, as a sign-in leaves it, is a Bearer token."""

    resolved = _resolve_value(
        value,
        secret_resolver,
        sink="mcp.connect.headers",
        used_credentials=used_credentials,
    )
    if (
        isinstance(value, OpaqueSecretRef)
        and name.casefold() == "authorization"
        and len(resolved.split()) == 1
    ):
        return f"Bearer {resolved.strip()}"
    return resolved


def _resolve_package_header(
    name: str,
    reference: OpaqueSecretRef,
    secret_resolver: SecretResolverPort | None,
    *,
    used_credentials: list[str] | None = None,
) -> str:
    value = _resolve_value(
        reference,
        secret_resolver,
        sink="mcp.connect.headers",
        used_credentials=used_credentials,
    )
    if name.casefold() == "authorization":
        return f"Bearer {value}"
    return value


def _credential_index(
    credentials: tuple[McpCredentialBinding, ...],
) -> dict[str, McpCredentialBinding]:
    indexed: dict[str, McpCredentialBinding] = {}
    for credential in credentials:
        if credential.connect_id in indexed:
            raise ValueError(
                "resolve_mcp_runtime_servers: duplicate credential binding; "
                f"connect_id={credential.connect_id!r}"
            )
        indexed[credential.connect_id] = credential
    return indexed


def _require_unique_names(servers: Iterable[MCPServerConfig]) -> None:
    names = tuple(server.name for server in servers)
    if len(names) != len(frozenset(names)):
        raise ValueError(
            "resolve_mcp_runtime_servers: duplicate ownerless server names; "
            f"names={names!r}"
        )


def _require_unique_package_ids(servers: Iterable[PackageMcpServer]) -> None:
    ids = tuple(server.connect_id for server in servers)
    if len(ids) != len(frozenset(ids)):
        raise ValueError(
            "resolve_mcp_runtime_servers: duplicate package server identities; "
            f"connect_ids={ids!r}"
        )


def _contains_runtime_placeholder(server: MCPRuntimeServerConfig) -> bool:
    values = (*server.args, *server.env.values(), *(server.cwd or "",))
    return any(_PLACEHOLDER_PATTERN.search(value) for value in values)


__all__ = [
    "ResolvedMCPTransport",
    "expand_mcp_placeholder",
    "materialize_mcp_runtime_server",
    "mcp_declared_server_status",
    "mcp_server_status",
    "read_effective_mcp_runtime_settings",
    "read_effective_mcp_servers",
    "read_mcp_runtime_settings",
    "read_resolved_mcp_runtime_settings",
    "resolve_mcp_runtime_servers",
    "resolve_prepared_mcp_runtime_server",
]
