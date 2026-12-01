"""Typed runtime configuration contracts for Plugin-owned MCP servers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum, unique
from pathlib import Path
from typing import Annotated, Literal, NewType, Protocol, runtime_checkable
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.plugin.browser import BrowserConfig
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.security import (
    ConfigValueKind,
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretBindingMetadataReader,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MCP_DEFAULT_CONNECT_TIMEOUT_MS = 30_000
_RESERVED_RUNTIME_ENV_NAMES = frozenset({"PLUGIN_ROOT", "PLUGIN_DATA"})
_PLACEHOLDER_PATTERN = re.compile(r"\$\{(PLUGIN_ROOT|PLUGIN_DATA)\}")

McpConnectId = NewType("McpConnectId", str)
CodexAppId = NewType("CodexAppId", str)


class CodexAppDeclaration(BaseModel):
    """One package-owned Codex App connector identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    app_key: str = Field(min_length=1)
    app_id: CodexAppId

    @field_validator("app_key", mode="before")
    @classmethod
    def normalize_app_key(cls, value: object) -> str:
        if not isinstance(value, str):
            raise TypeError(
                f"CodexAppDeclaration.app_key must be str; got {type(value).__name__}"
            )
        return value.strip()

    @field_validator("app_id", mode="before")
    @classmethod
    def normalize_app_id(cls, value: object) -> CodexAppId:
        if not isinstance(value, str):
            raise TypeError(
                f"CodexAppDeclaration.app_id must be str; got {type(value).__name__}"
            )
        normalized = value.strip()
        if not re.fullmatch(r"asdk_app_[A-Za-z0-9]+", normalized):
            raise ValueError(
                "CodexAppDeclaration.app_id must be a non-empty asdk_app_ identity; "
                f"got app_id={value!r}"
            )
        return CodexAppId(normalized)

    @model_validator(mode="after")
    def validate_app_key(self) -> CodexAppDeclaration:
        if not self.app_key or "/" in self.app_key or self.app_key in {".", ".."}:
            raise ValueError(
                "CodexAppDeclaration.app_key must be a non-empty path-safe key; "
                f"got app_key={self.app_key!r}"
            )
        return self


def parse_codex_app_declarations(
    payload: Mapping[str, object],
) -> tuple[CodexAppDeclaration, ...]:
    """Parse the strict Codex ``.app.json`` component."""

    if frozenset(payload) != {"apps"}:
        raise ValueError(
            "parse_codex_app_declarations: .app.json requires only the apps field; "
            f"fields={sorted(str(key) for key in payload)!r}"
        )
    raw_apps = payload.get("apps")
    if not isinstance(raw_apps, Mapping) or not raw_apps:
        raise ValueError(
            "parse_codex_app_declarations: .app.json apps must be a non-empty object; "
            f"actual_type={type(raw_apps).__qualname__!r}"
        )
    declarations: list[CodexAppDeclaration] = []
    for raw_key, raw_app in raw_apps.items():
        if not isinstance(raw_key, str):
            raise ValueError(
                "parse_codex_app_declarations: .app.json app keys must be strings; "
                f"key={raw_key!r}"
            )
        if not isinstance(raw_app, Mapping):
            raise ValueError(
                "parse_codex_app_declarations: .app.json app entry must be an object; "
                f"app_key={raw_key!r} actual_type={type(raw_app).__qualname__!r}"
            )
        if frozenset(raw_app) != {"id"}:
            raise ValueError(
                "parse_codex_app_declarations: .app.json app entry requires only id; "
                f"app_key={raw_key!r} fields={sorted(str(key) for key in raw_app)!r}"
            )
        declarations.append(
            CodexAppDeclaration.model_validate(
                {"app_key": raw_key, "app_id": raw_app.get("id")}
            )
        )
    app_ids = tuple(declaration.app_id for declaration in declarations)
    if len(app_ids) != len(frozenset(app_ids)):
        raise ValueError(
            "parse_codex_app_declarations: .app.json AppIDs must be unique; "
            f"app_ids={app_ids!r}"
        )
    return tuple(declarations)


def qualified_mcp_connect_id(plugin_name: str, server_key: str) -> McpConnectId:
    """Build the sole canonical identity for a package-owned MCP server."""

    normalized_plugin = plugin_name.strip()
    normalized_key = server_key.strip()
    if (
        not normalized_plugin
        or "/" in normalized_plugin
        or normalized_plugin in {".", ".."}
    ):
        raise ValueError(
            "qualified_mcp_connect_id: plugin_name must be a non-empty path-safe "
            f"name; got plugin_name={plugin_name!r}"
        )
    if not normalized_key or "/" in normalized_key or normalized_key in {".", ".."}:
        raise ValueError(
            "qualified_mcp_connect_id: server_key must be a non-empty path-safe "
            f"key; got server_key={server_key!r}"
        )
    return McpConnectId(f"{normalized_plugin}/{normalized_key}")


@unique
class McpTransport(StrEnum):
    """Canonical MCP transport vocabulary shared by package and OAuth ports."""

    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable-http"
    SSE = "sse"


class MCPTextValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ConfigValueKind.TEXT] = ConfigValueKind.TEXT
    value: str


# A stored secret has one representation everywhere a configuration value can
# appear, so an MCP server's env or headers reference it the same way a gateway
# profile does.
MCPConfigValue = Annotated[
    MCPTextValue | OpaqueSecretRef,
    Field(discriminator="kind"),
]


class McpUrlUserinfo(BaseModel):
    """Explicit public text or opaque bindings for URL authority components."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    username: MCPConfigValue | None = None
    password: MCPConfigValue | None = None


class _McpHttpUriFields(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    url: str = Field(repr=False)
    query_credentials: dict[str, OpaqueSecretRef] | None = None
    userinfo: McpUrlUserinfo | None = None


class McpUriValueKind(StrEnum):
    PUBLIC = "public"
    BINDING = "binding"


class McpHttpScheme(StrEnum):
    HTTP = "http"
    HTTPS = "https"


class McpPublicUriValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    kind: Literal[McpUriValueKind.PUBLIC] = McpUriValueKind.PUBLIC
    value: str


type McpDeclaredUriValue = Annotated[
    McpPublicUriValue | OpaqueSecretRef, Field(discriminator="kind")
]


class McpDeclaredQueryPart(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    raw_name: str
    had_equals: bool
    value: McpDeclaredUriValue


class McpDeclaredHttpEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    scheme: McpHttpScheme
    host: str
    port: int = Field(ge=1, le=65535)
    path: str
    query: tuple[McpDeclaredQueryPart, ...] = ()
    username: McpDeclaredUriValue | None = None
    password: McpDeclaredUriValue | None = None

    @property
    def credential_names(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                value.name
                for value in (
                    self.username,
                    self.password,
                    *(part.value for part in self.query),
                )
                if isinstance(value, OpaqueSecretRef)
            )
        )

    @property
    def declared_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        query = "&".join(
            part.raw_name
            + (
                "="
                if part.had_equals or isinstance(part.value, OpaqueSecretRef)
                else ""
            )
            + (part.value.value if isinstance(part.value, McpPublicUriValue) else "")
            for part in self.query
        )
        return urlunsplit((self.scheme, f"{host}:{self.port}", self.path, query, ""))


def classify_mcp_http_endpoint(
    url: str,
    *,
    query_credentials: Mapping[str, OpaqueSecretRef] | None,
    userinfo: McpUrlUserinfo | None,
) -> McpDeclaredHttpEndpoint:
    """Classify URI slots without reading values or inventing binding owners."""
    try:
        parsed = urlsplit(url.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Invalid endpoint")
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        destination = NetworkDestinationRequirement(host=parsed.hostname, port=port)
    except ValueError:
        raise ValueError("MCP requires a valid HTTP endpoint; URL omitted") from None
    if parsed.query and query_credentials is None:
        raise ValueError(
            "MCP URL query requires explicit public or opaque binding classification; URL omitted"
        )
    if (
        parsed.username is not None or parsed.password is not None
    ) and userinfo is None:
        raise ValueError(
            "MCP URL userinfo requires explicit typed provenance; URL omitted"
        )
    if parsed.username is not None and (userinfo is None or userinfo.username is None):
        raise ValueError("MCP URL username has no explicit provenance; URL omitted")
    if parsed.password is not None and (userinfo is None or userinfo.password is None):
        raise ValueError("MCP URL password has no explicit provenance; URL omitted")

    def value_of(value: MCPTextValue | OpaqueSecretRef) -> McpDeclaredUriValue:
        return (
            McpPublicUriValue(value=value.value)
            if isinstance(value, MCPTextValue)
            else value
        )

    parts = []
    matched = set()
    for raw_part in parsed.query.split("&") if parsed.query else ():
        raw_name, separator, raw_value = raw_part.partition("=")
        name = unquote_plus(raw_name)
        ref = None if query_credentials is None else query_credentials.get(name)
        if ref is not None:
            matched.add(name)
        parts.append(
            McpDeclaredQueryPart(
                raw_name=raw_name,
                had_equals=bool(separator),
                value=value_of(ref)
                if ref is not None
                else McpPublicUriValue(value=raw_value),
            )
        )
    if query_credentials is not None and set(query_credentials) != matched:
        raise ValueError(
            "MCP endpoint credential has no declared query slot; URL omitted"
        )
    return McpDeclaredHttpEndpoint(
        scheme=McpHttpScheme.HTTPS
        if parsed.scheme.lower() == "https"
        else McpHttpScheme.HTTP,
        host=destination.host,
        port=port,
        path=parsed.path or "/",
        query=tuple(parts),
        username=None
        if userinfo is None or userinfo.username is None
        else value_of(userinfo.username),
        password=None
        if userinfo is None or userinfo.password is None
        else value_of(userinfo.password),
    )


class McpServerDeclaration(BaseModel):
    """One package-owned entry from the canonical ``mcp.json`` component."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_by_alias=True,
        validate_by_name=True,
        hide_input_in_errors=True,
    )

    key: str = Field(min_length=1)
    transport: McpTransport = Field(
        validation_alias="type",
        serialization_alias="type",
    )
    command: str | None = None
    args: tuple[str, ...] = ()
    cwd: str | None = None
    url: str | None = Field(default=None, repr=False)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    description: str = ""
    connect_timeout_ms: int = Field(
        default=MCP_DEFAULT_CONNECT_TIMEOUT_MS,
        gt=0,
    )

    @field_validator("key", mode="before")
    @classmethod
    def normalize_key(cls, value: object) -> str:
        if not isinstance(value, str):
            raise TypeError(
                f"McpServerDeclaration.key must be str, got {type(value).__name__}"
            )
        return value.strip()

    @field_validator("command", "cwd", "url", mode="before")
    @classmethod
    def normalize_optional_text(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError(
                "McpServerDeclaration optional text fields must be str or None; "
                f"got {type(value).__name__}"
            )
        return value.strip()

    @model_validator(mode="after")
    def validate_transport_shape(self) -> McpServerDeclaration:
        key = self.key
        if not key:
            raise ValueError("McpServerDeclaration.key must be non-empty")
        if "/" in key:
            raise ValueError(
                f"McpServerDeclaration.key must not contain '/'; got key={self.key!r}"
            )
        if any(name in _RESERVED_RUNTIME_ENV_NAMES for name in self.env):
            reserved = sorted(
                name for name in self.env if name in _RESERVED_RUNTIME_ENV_NAMES
            )
            raise ValueError(
                "McpServerDeclaration.env may not declare runtime-owned names; "
                f"reserved={reserved!r}"
            )
        if any(_PLACEHOLDER_PATTERN.search(value) for value in self.headers.values()):
            raise ValueError(
                "McpServerDeclaration.headers values may not contain "
                "PLUGIN_ROOT or PLUGIN_DATA placeholders"
            )
        if self.url is not None and _PLACEHOLDER_PATTERN.search(self.url):
            raise ValueError(
                "McpServerDeclaration.url may not contain PLUGIN_ROOT or "
                "PLUGIN_DATA placeholders"
            )

        command = self.command
        url = self.url
        if self.transport is McpTransport.STDIO:
            if not command:
                raise ValueError(
                    "McpServerDeclaration.command is required for stdio transport"
                )
            if url is not None:
                raise ValueError(
                    "McpServerDeclaration.url is forbidden for stdio transport"
                )
        if self.transport in {
            McpTransport.STREAMABLE_HTTP,
            McpTransport.SSE,
        }:
            if not url:
                raise ValueError(
                    "McpServerDeclaration.url is required for HTTP transports"
                )
            if command is not None or self.args:
                raise ValueError(
                    "McpServerDeclaration.command and args are forbidden for "
                    "HTTP transports"
                )
        return self


class McpCredentialBinding(BaseModel):
    """Owner-scoped credential references for one package-declared server."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=3)
    env: dict[str, OpaqueSecretRef] = Field(default_factory=dict)
    headers: dict[str, OpaqueSecretRef] = Field(default_factory=dict)
    query_credentials: dict[str, OpaqueSecretRef] | None = None
    userinfo: McpUrlUserinfo | None = None

    @model_validator(mode="after")
    def validate_package_identity(self) -> McpCredentialBinding:
        if self.connect_id.count("/") != 1:
            raise ValueError(
                "McpCredentialBinding.connect_id must be a qualified "
                f"<plugin>/<server-key> identity; got {self.connect_id!r}"
            )
        if any(name in _RESERVED_RUNTIME_ENV_NAMES for name in self.env):
            raise ValueError(
                "McpCredentialBinding.env may not bind PLUGIN_ROOT or PLUGIN_DATA"
            )
        return self


class McpPackageServer(BaseModel):
    """A declaration joined to its pinned package and Job runtime roots."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: str = Field(min_length=1)
    declaration: McpServerDeclaration
    package_root: Path
    data_root: Path
    owner: IMProfileOwner

    @property
    def scope(self) -> OwnerScopeKind:
        return self.owner.scope

    @model_validator(mode="after")
    def validate_runtime_roots(self) -> McpPackageServer:
        plugin_name = self.plugin_name.strip()
        if not plugin_name or "/" in plugin_name:
            raise ValueError(
                "McpPackageServer.plugin_name must be a non-empty path-safe name; "
                f"got plugin_name={self.plugin_name!r}"
            )
        qualified_mcp_connect_id(plugin_name, self.declaration.key)
        if not self.package_root.is_absolute():
            raise ValueError(
                "McpPackageServer.package_root must be absolute; "
                f"got package_root={str(self.package_root)!r}"
            )
        if not self.data_root.is_absolute():
            raise ValueError(
                "McpPackageServer.data_root must be absolute; "
                f"got data_root={str(self.data_root)!r}"
            )
        return self

    @field_validator("plugin_name", mode="before")
    @classmethod
    def normalize_plugin_name(cls, value: object) -> str:
        if not isinstance(value, str):
            raise TypeError(
                f"McpPackageServer.plugin_name must be str; got {type(value).__name__}"
            )
        return value.strip()

    @property
    def connect_id(self) -> str:
        return qualified_mcp_connect_id(self.plugin_name, self.declaration.key)


class CodexAppPackageServer(BaseModel):
    """One effective package-owned Codex App projected into the MCP surface."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: str = Field(min_length=1)
    declaration: CodexAppDeclaration
    owner: IMProfileOwner

    @property
    def scope(self) -> OwnerScopeKind:
        return self.owner.scope

    @field_validator("plugin_name", mode="before")
    @classmethod
    def normalize_plugin_name(cls, value: object) -> str:
        if not isinstance(value, str):
            raise TypeError(
                "CodexAppPackageServer.plugin_name must be str; "
                f"got {type(value).__name__}"
            )
        return value.strip()

    @model_validator(mode="after")
    def validate_package_identity(self) -> CodexAppPackageServer:
        qualified_mcp_connect_id(self.plugin_name, self.declaration.app_key)
        return self

    @property
    def connect_id(self) -> str:
        return qualified_mcp_connect_id(
            self.plugin_name,
            self.declaration.app_key,
        )


PackageMcpServer = McpPackageServer | CodexAppPackageServer


class MCPServerConfig(BaseModel):
    """One ownerless, operator-configured MCP server.

    Package-owned declarations use :class:`McpServerDeclaration`; this model
    deliberately contains only the separate ownerless origin.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    name: str = Field(min_length=1)
    transport: McpTransport = McpTransport.STDIO
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, MCPConfigValue] = Field(
        default_factory=dict,
        json_schema_extra={"default": {}},
    )
    description: str = ""
    url: str | None = Field(default=None, repr=False)
    query_credentials: dict[str, OpaqueSecretRef] | None = None
    userinfo: McpUrlUserinfo | None = None
    headers: dict[str, MCPConfigValue] = Field(
        default_factory=dict,
        json_schema_extra={"default": {}},
    )
    cwd: str | None = None
    connect_timeout_ms: int = Field(
        default=MCP_DEFAULT_CONNECT_TIMEOUT_MS,
        gt=0,
    )

    @model_validator(mode="before")
    @classmethod
    def classify_http_uri(cls, value: object) -> object:
        """Publish only explicit public components and opaque credential slots."""
        if not isinstance(value, dict):
            return value
        transport = value.get("transport", McpTransport.STDIO)
        if not isinstance(transport, str) or transport not in {
            McpTransport.STREAMABLE_HTTP,
            McpTransport.SSE,
        }:
            return value
        fields = _McpHttpUriFields.model_validate(
            {
                "url": value.get("url"),
                "query_credentials": value.get("query_credentials"),
                "userinfo": value.get("userinfo"),
            }
        )
        declared = classify_mcp_http_endpoint(
            fields.url,
            query_credentials=fields.query_credentials,
            userinfo=fields.userinfo,
        )
        return {**value, "url": declared.declared_url}

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: object) -> str:
        if not isinstance(value, str):
            raise TypeError(
                f"MCPServerConfig.name must be str, got {type(value).__name__}"
            )
        return value.strip()

    @model_validator(mode="after")
    def validate_transport_shape(self) -> MCPServerConfig:
        name = self.name.strip()
        if not name:
            raise ValueError("MCPServerConfig.name must be non-empty")
        if "/" in name:
            raise ValueError(
                "MCPServerConfig.name must be a bare ownerless identity; "
                f"got name={self.name!r}"
            )
        command = self.command.strip() if self.command is not None else None
        url = self.url.strip() if self.url is not None else None
        if self.transport is McpTransport.STDIO:
            if not command:
                raise ValueError(
                    "MCPServerConfig.command is required for stdio transport"
                )
            if url is not None:
                raise ValueError("MCPServerConfig.url is forbidden for stdio")
        if self.transport in {McpTransport.STREAMABLE_HTTP, McpTransport.SSE}:
            if not url:
                raise ValueError("MCPServerConfig.url is required for HTTP transports")
            if command is not None or self.args:
                raise ValueError(
                    "MCPServerConfig.command and args are forbidden for HTTP transports"
                )
        return self


def parse_mcp_server_declarations(
    payload: Mapping[str, object],
) -> tuple[McpServerDeclaration, ...]:
    """Parse the typed ``mcpServers`` component without reading package files."""

    raw_servers = payload.get("mcpServers")
    if not isinstance(raw_servers, Mapping):
        raise ValueError(
            "parse_mcp_server_declarations: mcpServers must be an object; "
            f"actual_type={type(raw_servers).__qualname__!r}"
        )
    declarations: list[McpServerDeclaration] = []
    for key, raw_server in raw_servers.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(
                "parse_mcp_server_declarations: every server key must be non-empty"
            )
        if not isinstance(raw_server, Mapping):
            raise ValueError(
                "parse_mcp_server_declarations: server entry must be an object; "
                f"key={key!r} actual_type={type(raw_server).__qualname__!r}"
            )
        declaration_data = {str(field): value for field, value in raw_server.items()}
        declaration_data["key"] = key
        declarations.append(McpServerDeclaration.model_validate(declaration_data))
    return tuple(declarations)


MCP_PLUGIN_NAME = "tool-mcp"


class McpRegistrationAvailability(StrEnum):
    """When a registered server can be listed and connected to."""

    NEXT_EXECUTION = "next_execution"


class McpServerRegistration(BaseModel):
    """What one `mcp.register` wrote: an HTTP server in the caller's own Context.

    An execution keeps the configuration it was admitted with, so the server is
    listed and connectable from the caller's next execution.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    connect_id: str = Field(min_length=1)
    url: str = Field(min_length=1, repr=False)
    scope: OwnerScopeKind = OwnerScopeKind.CONTEXT
    available_from: McpRegistrationAvailability = (
        McpRegistrationAvailability.NEXT_EXECUTION
    )


def agent_registered_mcp_server(
    name: str,
    url: str,
    *,
    query_credentials: dict[str, OpaqueSecretRef] | None = None,
    userinfo: McpUrlUserinfo | None = None,
) -> MCPServerConfig:
    """The one entry `mcp.register` may write: an HTTP server at an http(s) URL."""

    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        raise ValueError(
            "mcp.register requires a valid HTTP endpoint; URL omitted"
        ) from None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(
            "mcp.register takes an http or https URL; a stdio server is "
            "configured by the operator; URL omitted"
        )
    return MCPServerConfig(
        name=name,
        transport=McpTransport.STREAMABLE_HTTP,
        url=url.strip(),
        query_credentials=query_credentials,
        userinfo=userinfo,
    )


class MCPSettingsView(BaseModel):
    """The stored `tool-mcp` configuration document as it is read back."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    servers: tuple[MCPServerConfig, ...] = ()
    credentials: tuple[McpCredentialBinding, ...] = ()
    # Eager MCP activation at Task bootstrap, threaded through the same job-scoped
    # "tool-mcp" config ContextCreateSpec.mcp_servers already reaches MCPDriver through. Applies
    # only to the ownerless servers above (ContextCreateSpec.mcp_servers); Plugin-declared/package
    # servers are out of scope for eager activation.
    mcp_eager_activation: bool = False


class MCPSettingsPatch(BaseModel):
    """The same document as it is submitted for normalization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    servers: tuple[MCPServerConfig, ...] = ()
    credentials: tuple[McpCredentialBinding, ...] = ()
    mcp_eager_activation: bool = False


class ToolRuntimeConfigServicePort(Protocol):
    def read_plugin_config_payload(
        self,
        name: str,
    ) -> dict[str, object]: ...

    def read_secret_values(self) -> dict[str, str]: ...


@runtime_checkable
class ScopedToolRuntimeConfigServicePort(ToolRuntimeConfigServicePort, Protocol):
    def read_plugin_config_value_sources(
        self,
    ) -> tuple[PluginConfigValueSource, ...]: ...


@runtime_checkable
class RuntimeConfigSecretBindingMetadataPort(Protocol):
    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]: ...


class BrowserRuntimeConfigReader(Protocol):
    def __call__(
        self,
        service: ToolRuntimeConfigServicePort,
    ) -> BrowserConfig: ...


class EffectiveMcpServer(BaseModel):
    """One MCP server effective for a Task, as the runtime can state it.

    `can_be_called` reports declared credential-binding availability without
    reading opaque values. The remote service can still refuse authorization
    when an admitted call actually uses those credentials.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=1)
    description: str = ""
    can_be_called: bool


class McpEffectiveServersReader(Protocol):
    """Read every effective server from one Task's resolved `tool-mcp` config.

    The service carries the Task's effective configuration with its secrets
    resolved; `package_servers` are the servers the Task's effective packages
    declare. Ownerless and package servers come back as one ordered tuple.
    """

    def __call__(
        self,
        service: ToolRuntimeConfigServicePort,
        package_servers: tuple[PackageMcpServer, ...],
        *,
        secret_bindings: SecretBindingMetadataReader,
    ) -> tuple[EffectiveMcpServer, ...]: ...


__all__ = [
    "MCP_DEFAULT_CONNECT_TIMEOUT_MS",
    "MCP_PLUGIN_NAME",
    "BrowserRuntimeConfigReader",
    "CodexAppDeclaration",
    "CodexAppId",
    "CodexAppPackageServer",
    "EffectiveMcpServer",
    "MCPConfigValue",
    "MCPServerConfig",
    "MCPSettingsPatch",
    "MCPSettingsView",
    "MCPTextValue",
    "McpConnectId",
    "McpCredentialBinding",
    "McpDeclaredHttpEndpoint",
    "McpEffectiveServersReader",
    "McpPackageServer",
    "McpRegistrationAvailability",
    "McpServerDeclaration",
    "McpServerRegistration",
    "McpTransport",
    "McpUrlUserinfo",
    "PackageMcpServer",
    "RuntimeConfigSecretBindingMetadataPort",
    "ScopedToolRuntimeConfigServicePort",
    "ToolRuntimeConfigServicePort",
    "agent_registered_mcp_server",
    "classify_mcp_http_endpoint",
    "parse_codex_app_declarations",
    "parse_mcp_server_declarations",
    "qualified_mcp_connect_id",
]
