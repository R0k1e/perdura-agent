"""Freeze public MCP URI components and explicit opaque credential bindings."""

import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit, urlunsplit

from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    SecretBindingPermissionObject,
)
from perdura.abi.plugin.runtime_settings import (
    McpDeclaredUriValue,
    McpHttpScheme,
    McpPublicUriValue,
    MCPServerConfig,
    McpServerDeclaration,
    MCPTextValue,
    McpTransport,
    McpUriValueKind,
    McpUrlUserinfo,
    classify_mcp_http_endpoint,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadataReader,
    SecretResolverPort,
)
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import InstanceId
from pydantic import BaseModel, ConfigDict, Field


def prepare_mcp_stdio_endpoint(
    declaration: MCPServerConfig | McpServerDeclaration,
) -> str:
    """Identify the declared process without reading opaque credential values."""
    if declaration.transport is not McpTransport.STDIO:
        raise ValueError("MCP stdio endpoint requires a stdio declaration")
    public_env = {
        key: value.model_dump(mode="json")
        if isinstance(value, MCPTextValue | OpaqueSecretRef)
        else value
        for key, value in declaration.env.items()
    }
    return "stdio:" + sha256_hex(
        json.dumps(
            {
                "command": declaration.command,
                "args": declaration.args,
                "cwd": declaration.cwd,
                "env": public_env,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )


class McpBoundUriValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    kind: Literal[McpUriValueKind.BINDING] = McpUriValueKind.BINDING
    binding: SecretBindingPermissionObject


type McpUriValue = Annotated[
    McpPublicUriValue | McpBoundUriValue, Field(discriminator="kind")
]


class McpQueryPart(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    raw_name: str
    had_equals: bool
    value: McpUriValue


class PreparedMcpHttpEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    scheme: McpHttpScheme
    host: str
    port: int = Field(ge=1, le=65535)
    path: str
    query: tuple[McpQueryPart, ...] = ()
    username: McpUriValue | None = None
    password: McpUriValue | None = None

    @property
    def public_base_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return urlunsplit((self.scheme, f"{host}:{self.port}", self.path, "", ""))

    @property
    def declared_url(self) -> str:
        """A safe persisted URL retaining public query and credential slots."""
        parts = []
        for part in self.query:
            value = (
                part.value.value if isinstance(part.value, McpPublicUriValue) else ""
            )
            parts.append(
                part.raw_name
                + (
                    "="
                    if part.had_equals or isinstance(part.value, McpBoundUriValue)
                    else ""
                )
                + value
            )
        base = urlsplit(self.public_base_url)
        return urlunsplit((base.scheme, base.netloc, base.path, "&".join(parts), ""))

    @property
    def identity(self) -> str:
        return self.model_dump_json()

    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]:
        values = (self.username, self.password, *(part.value for part in self.query))
        return tuple(
            dict.fromkeys(
                PermissionRequirement(object=value.binding, level=PermissionLevel.READ)
                for value in values
                if isinstance(value, McpBoundUriValue)
            )
        )


def prepare_mcp_http_endpoint(
    url: str,
    *,
    query_credentials: Mapping[str, OpaqueSecretRef] | None,
    userinfo: McpUrlUserinfo | None,
    instance_id: InstanceId,
    resolver: SecretBindingMetadataReader | None,
) -> PreparedMcpHttpEndpoint:
    """Bind classified slots to actual owners without reading credential values."""
    declared = classify_mcp_http_endpoint(
        url, query_credentials=query_credentials, userinfo=userinfo
    )

    def bind(value: McpDeclaredUriValue) -> McpUriValue:
        if isinstance(value, McpPublicUriValue):
            return value
        if resolver is None:
            raise ValueError("MCP endpoint credential has no owner-scoped resolver")
        return McpBoundUriValue(
            binding=secret_binding_object(
                instance_id, resolver.binding_metadata(value.name)
            )
        )

    return PreparedMcpHttpEndpoint(
        scheme=declared.scheme,
        host=declared.host,
        port=declared.port,
        path=declared.path,
        query=tuple(
            McpQueryPart(
                raw_name=part.raw_name,
                had_equals=part.had_equals,
                value=bind(part.value),
            )
            for part in declared.query
        ),
        username=None if declared.username is None else bind(declared.username),
        password=None if declared.password is None else bind(declared.password),
    )


@dataclass(frozen=True)
class MaterializedMcpHttpEndpoint:
    """Transient transport data and the exact values its error mask must cover."""

    url: str = field(repr=False)
    credentials: tuple[str, ...] = field(repr=False)
    derived_credentials: tuple[str, ...] = field(repr=False)


def materialize_mcp_http_endpoint(
    endpoint: PreparedMcpHttpEndpoint, *, resolver: SecretResolverPort | None
) -> MaterializedMcpHttpEndpoint:
    """Construct the admitted URI with component-encoded, same-binding values."""
    used: dict[SecretBindingPermissionObject, str] = {}

    def resolved(value: McpUriValue) -> str:
        if isinstance(value, McpPublicUriValue):
            return value.value
        if (
            resolver is None
            or secret_binding_object(
                value.binding.instance_id,
                resolver.binding_metadata(str(value.binding.name)),
            )
            != value.binding
        ):
            raise PermissionError(
                "MCP endpoint credential binding changed after preparation"
            )
        if value.binding not in used:
            used[value.binding] = resolver.resolve(str(value.binding.name))
        return used[value.binding]

    host = f"[{endpoint.host}]" if ":" in endpoint.host else endpoint.host
    authority = f"{host}:{endpoint.port}"
    derived = []
    if endpoint.username is not None or endpoint.password is not None:
        username = "" if endpoint.username is None else resolved(endpoint.username)
        password = "" if endpoint.password is None else resolved(endpoint.password)
        userinfo = quote(username, safe="")
        if endpoint.password is not None:
            userinfo += ":" + quote(password, safe="")
        authority = userinfo + "@" + authority
        if isinstance(endpoint.username, McpBoundUriValue) or isinstance(
            endpoint.password, McpBoundUriValue
        ):
            derived.append(base64.b64encode(f"{username}:{password}".encode()).decode())
    query = []
    for part in endpoint.query:
        value = (
            part.value.value
            if isinstance(part.value, McpPublicUriValue)
            else quote(resolved(part.value), safe="")
        )
        query.append(
            part.raw_name
            + (
                "="
                if part.had_equals or isinstance(part.value, McpBoundUriValue)
                else ""
            )
            + value
        )
    return MaterializedMcpHttpEndpoint(
        url=urlunsplit(
            (endpoint.scheme, authority, endpoint.path, "&".join(query), "")
        ),
        credentials=tuple(dict.fromkeys(used.values())),
        derived_credentials=tuple(derived),
    )
