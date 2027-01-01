"""Operator-owned authorization lifecycle for remote MCP servers."""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections import defaultdict
from collections.abc import Awaitable, Callable
from enum import StrEnum, unique
from functools import partial
from typing import Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import httpx
from loguru import logger
from perdura.abi.plugin.mcp_oauth import McpOAuthRenewalUnavailable
from perdura.abi.plugin.runtime_settings import MCPSettingsView, McpTransport
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.mcp_oauth_protocol import (
    MCP_OAUTH_CALLBACK_PATH,
    ClientRegistration,
    McpOAuthProtocolClient,
    OAuthTokenSet,
    build_authorization_request,
    build_token_request,
    union_scopes,
    validate_callback_issuer,
)
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.secret_reads import with_secrets
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId, ContextId, PluginName
from pydantic import BaseModel, ConfigDict, Field


@unique
class McpOAuthStatus(StrEnum):
    AUTHORIZED = "authorized"
    NEEDS_AUTHORIZATION = "needs_authorization"
    AUTHORIZATION_DENIED = "authorization_denied"


@unique
class McpOAuthServerOrigin(StrEnum):
    """The single ownership origin of one MCP server identity."""

    OWNERLESS = "ownerless"
    PACKAGE = "package"


class McpOAuthAttempt(BaseModel):
    """One pending operator authorization round trip."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    attempt_id: str = Field(min_length=1)
    connect_id: str = Field(min_length=3)
    resource: str = Field(min_length=1)
    issuer: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    state: str = Field(min_length=1)
    code_verifier: str = Field(min_length=1)
    scopes: tuple[str, ...] = ()
    operation_key: str | None = None
    created_at: float = Field(ge=0)
    expires_at: float = Field(gt=0)


class McpOAuthGrant(BaseModel):
    """One completed operator grant, holding only credential references."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=3)
    resource: str = Field(min_length=1)
    issuer: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    scopes: tuple[str, ...] = ()
    access_token: OpaqueSecretRef
    refresh_token: OpaqueSecretRef | None = None
    # When the Host renews the access token unasked; None when the server
    # did not say how long it lasts.
    renews_at: float | None = None


class McpOAuthStatePort(Protocol):
    """Durable authority for pending attempts and grant references."""

    def begin_attempt(
        self,
        *,
        connect_id: str,
        resource: str,
        issuer: str,
        client_id: str,
        scopes: tuple[str, ...],
        code_verifier: str,
        operation_key: str | None = None,
    ) -> McpOAuthAttempt: ...

    def consume_attempt(self, *, state: str, issuer: str) -> McpOAuthAttempt: ...

    def grant(self, connect_id: str) -> McpOAuthGrant | None: ...

    def save_grant(self, grant: McpOAuthGrant) -> None: ...

    def remove_grant(self, connect_id: str) -> None: ...


class McpOAuthServerDescriptor(BaseModel):
    """Resolved remote MCP identity and immutable endpoint with its origin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=3)
    plugin_name: str = Field(min_length=1)
    plugin_version: str = Field(min_length=1)
    origin: McpOAuthServerOrigin
    transport: McpTransport
    url: str = Field(min_length=1)


class McpOAuthAuthorizationStartView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str
    authorization_url: str
    scopes: tuple[str, ...]
    created_at: float
    expires_at: float


class McpOAuthCallbackView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str
    status: McpOAuthStatus
    scopes: tuple[str, ...] = ()
    issuer: str | None = None
    access_token_present: bool = False


class McpOAuthServerResolver(Protocol):
    def resolve(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthServerDescriptor: ...

    def bind_access_token(
        self,
        runtime: PluginCatalogRuntime,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: IdempotencyKey,
    ) -> Awaitable[None]: ...


class PackageMcpOAuthServerPort(Protocol):
    """Typed seam from package D's declaration authority into OAuth."""

    def resolve_package_server(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthServerDescriptor: ...

    async def bind_builtin_mcp_credential(
        self,
        runtime: PluginCatalogRuntime,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: IdempotencyKey,
    ) -> None: ...


class McpOAuthPluginConfigWriter(Protocol):
    async def write_instance_config(
        self,
        runtime: PluginCatalogRuntime,
        plugin_name: str,
        plugin_version: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
    ) -> object: ...


class OwnerlessMcpOAuthServerResolver:
    """Resolve ownerless MCP configuration and bind only an opaque credential."""

    def __init__(self, plugins: McpOAuthPluginConfigWriter) -> None:
        self._plugins = plugins

    def resolve(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthServerDescriptor:
        plugin_name = "tool-mcp"
        config = runtime.state.plugins.config_for(PluginName(plugin_name))
        if not isinstance(config, ValidatedPluginConfig):
            raise LookupError(
                "MCP OAuth server configuration is not bound; "
                f"connect_id={connect_id!r}"
            )
        settings = MCPSettingsView.model_validate(config.values)
        matches = tuple(
            server for server in settings.servers if server.name == connect_id
        )
        if len(matches) != 1:
            raise LookupError(
                "MCP OAuth server configuration must identify exactly one server; "
                f"connect_id={connect_id!r} matches={len(matches)}"
            )
        binding = runtime.state.plugins.binding(PluginName(plugin_name))
        if binding is None:
            raise LookupError(
                "MCP OAuth server plugin binding is missing; "
                f"plugin_name={plugin_name!r}"
            )
        selected = matches[0]
        if not selected.url:
            raise ValueError(
                "MCP OAuth server requires a package-owned URL; "
                f"connect_id={connect_id!r}"
            )
        return McpOAuthServerDescriptor(
            connect_id=connect_id,
            plugin_name=plugin_name,
            plugin_version=str(binding.version),
            origin=McpOAuthServerOrigin.OWNERLESS,
            transport=selected.transport,
            url=selected.url,
        )

    async def bind_access_token(
        self,
        runtime: PluginCatalogRuntime,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: IdempotencyKey,
    ) -> None:
        config = runtime.state.plugins.config_for(PluginName(descriptor.plugin_name))
        if not isinstance(config, ValidatedPluginConfig):
            raise LookupError(
                "MCP OAuth cannot bind a token without plugin configuration; "
                f"plugin_name={descriptor.plugin_name!r}"
            )
        settings = MCPSettingsView.model_validate(config.values)
        matches = tuple(
            server
            for server in settings.servers
            if server.name == descriptor.connect_id
        )
        if len(matches) != 1:
            raise LookupError(
                "MCP OAuth token binding target is not unique; "
                f"connect_id={descriptor.connect_id!r} matches={len(matches)}"
            )
        selected = matches[0]
        headers = dict(selected.headers)
        headers["Authorization"] = reference
        next_server = selected.model_copy(update={"headers": headers})
        values: dict[str, object] = {
            "servers": [
                (next_server if server is selected else server).model_dump(mode="json")
                for server in settings.servers
            ],
            "credentials": [
                credential.model_dump(mode="json")
                for credential in settings.credentials
            ],
            "mcp_eager_activation": settings.mcp_eager_activation,
        }
        await self._plugins.write_instance_config(
            runtime,
            descriptor.plugin_name,
            descriptor.plugin_version,
            values,
            idempotency_key,
        )


class PackageMcpOAuthServerResolver:
    """Adapt package D's typed declaration/config authority to OAuth."""

    def __init__(self, port: PackageMcpOAuthServerPort) -> None:
        self._port = port

    def resolve(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthServerDescriptor:
        if connect_id.count("/") != 1:
            raise LookupError(
                "package MCP OAuth identity must be <plugin>/<server-key>; "
                f"connect_id={connect_id!r}"
            )
        descriptor = self._port.resolve_package_server(runtime, connect_id)
        if descriptor.origin is not McpOAuthServerOrigin.PACKAGE:
            raise TypeError(
                "PackageMcpOAuthServerPort returned a non-package descriptor; "
                f"connect_id={connect_id!r} origin={descriptor.origin.value!r}"
            )
        if descriptor.connect_id != connect_id:
            raise ValueError(
                "PackageMcpOAuthServerPort returned the wrong package identity; "
                f"requested={connect_id!r} actual={descriptor.connect_id!r}"
            )
        return descriptor

    async def bind_access_token(
        self,
        runtime: PluginCatalogRuntime,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: IdempotencyKey,
    ) -> None:
        if descriptor.origin is not McpOAuthServerOrigin.PACKAGE:
            raise TypeError(
                "package OAuth binding requires a package descriptor; "
                f"connect_id={descriptor.connect_id!r} origin={descriptor.origin.value!r}"
            )
        await self._port.bind_builtin_mcp_credential(
            runtime, descriptor, reference, idempotency_key
        )


class CompositeMcpOAuthServerResolver:
    """Route bare ownerless and qualified package identities to one origin."""

    def __init__(
        self,
        *,
        ownerless: McpOAuthServerResolver,
        package: McpOAuthServerResolver,
    ) -> None:
        self._ownerless = ownerless
        self._package = package

    def resolve(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthServerDescriptor:
        if "/" in connect_id:
            return self._package.resolve(runtime, connect_id)
        return self._ownerless.resolve(runtime, connect_id)

    async def bind_access_token(
        self,
        runtime: PluginCatalogRuntime,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: IdempotencyKey,
    ) -> None:
        if descriptor.origin is McpOAuthServerOrigin.PACKAGE:
            await self._package.bind_access_token(
                runtime, descriptor, reference, idempotency_key
            )
            return
        await self._ownerless.bind_access_token(
            runtime, descriptor, reference, idempotency_key
        )


class McpOAuthAccessTokens(Protocol):
    """Where Agents resolve the token by the ordinary secret rules."""

    async def store(self, name: str, value: str, command_id: CommandId) -> None: ...

    async def holds(self, name: str) -> bool: ...

    async def reaches(self, name: str, context_id: ContextId) -> bool: ...


class McpOAuthSecretStore(Protocol):
    """The refresh token and the newest access token, which only the Host reads."""

    async def write_instance_secret(
        self,
        runtime: PluginCatalogRuntime,
        name: str,
        plaintext: str,
        idempotency_key: IdempotencyKey,
    ) -> object: ...

    def resolve_instance_secret(
        self, runtime: PluginCatalogRuntime, name: str | None
    ) -> str | None: ...


class McpOAuthApplicationService:
    """One application owner for operator authorization and grant projection."""

    def __init__(
        self,
        *,
        state_store: McpOAuthStatePort,
        resolver: McpOAuthServerResolver,
        secrets: McpOAuthSecretStore,
        access_tokens: McpOAuthAccessTokens,
        client_factory: Callable[[], httpx.AsyncClient],
        clock: Callable[[], float],
    ) -> None:
        self._state_store = state_store
        self._resolver = resolver
        self._secrets = secrets
        self._access_tokens = access_tokens
        self._client_factory = client_factory
        self._clock = clock
        # A server may accept each refresh token once, so one change at a time.
        self._changes: defaultdict[str, anyio.Lock] = defaultdict(anyio.Lock)

    async def begin(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
        *,
        scopes: tuple[str, ...],
        client: ClientRegistration,
        host_url: str,
        operation_key: IdempotencyKey | None = None,
    ) -> McpOAuthAuthorizationStartView:
        descriptor = self._resolver.resolve(runtime, connect_id)
        self._require_remote_transport(descriptor)
        async with self._client_factory() as client_http:
            protocol = McpOAuthProtocolClient(client_http)
            resource_metadata, authorization_metadata = await protocol.discover(
                resource_url=descriptor.url
            )
        _require_same_resource(descriptor.url, resource_metadata.resource)
        normalized_scopes = union_scopes(scopes)
        code_verifier = _new_code_verifier()
        code_challenge = _code_challenge(code_verifier)
        attempt = self._state_store.begin_attempt(
            connect_id=descriptor.connect_id,
            resource=resource_metadata.resource,
            issuer=authorization_metadata.issuer,
            client_id=client.client_id,
            scopes=normalized_scopes,
            code_verifier=code_verifier,
            operation_key=None if operation_key is None else str(operation_key),
        )
        authorization_request = build_authorization_request(
            metadata=authorization_metadata,
            client=client,
            resource=resource_metadata.resource,
            state=attempt.state,
            code_challenge=code_challenge,
            scopes=normalized_scopes,
            redirect_uri=_redirect_uri(host_url),
        )
        return McpOAuthAuthorizationStartView(
            connect_id=attempt.connect_id,
            authorization_url=authorization_request.url,
            scopes=attempt.scopes,
            created_at=attempt.created_at,
            expires_at=attempt.expires_at,
        )

    async def callback(
        self,
        runtime: PluginCatalogRuntime,
        *,
        state: str,
        issuer: str | None,
        code: str | None,
        host_url: str,
        error: str | None = None,
        error_description: str | None = None,
    ) -> McpOAuthCallbackView:
        if issuer is None:
            raise ValueError(
                "MCP OAuth callback requires iss for both success and error responses"
            )
        attempt = self._state_store.consume_attempt(state=state, issuer=issuer)
        if error is not None:
            del error_description
            return McpOAuthCallbackView(
                connect_id=attempt.connect_id,
                status=McpOAuthStatus.AUTHORIZATION_DENIED,
                scopes=attempt.scopes,
                issuer=attempt.issuer,
            )
        if code is None or not code.strip():
            raise ValueError(
                "MCP OAuth callback success requires a non-empty authorization code"
            )
        descriptor = self._resolver.resolve(runtime, attempt.connect_id)
        self._require_remote_transport(descriptor)
        validate_callback_issuer(
            expected_issuer=attempt.issuer,
            callback_issuer=issuer,
        )
        async with self._client_factory() as client_http:
            protocol = McpOAuthProtocolClient(client_http)
            resource_metadata, authorization_metadata = await protocol.discover(
                resource_url=attempt.resource
            )
            validate_callback_issuer(
                expected_issuer=attempt.issuer,
                callback_issuer=authorization_metadata.issuer,
            )
            token_set = await protocol.exchange_code(
                build_token_request(
                    metadata=authorization_metadata,
                    client=ClientRegistration(client_id=attempt.client_id),
                    resource=resource_metadata.resource,
                    code=code,
                    code_verifier=attempt.code_verifier,
                    redirect_uri=_redirect_uri(host_url),
                )
            )
        async with self._changing(attempt.connect_id):
            access_ref = OpaqueSecretRef(name=_access_secret_name(attempt.connect_id))
            await self._access_tokens.store(
                access_ref.name,
                token_set.access_token,
                CommandId(f"mcp-oauth-access-{attempt.attempt_id}"),
            )
            await self._keep_newest(
                runtime, attempt.connect_id, token_set, attempt.attempt_id
            )
            refresh_ref: OpaqueSecretRef | None = None
            if token_set.refresh_token is not None:
                refresh_ref = OpaqueSecretRef(
                    name=_refresh_secret_name(attempt.connect_id)
                )
                await self._secrets.write_instance_secret(
                    runtime,
                    refresh_ref.name,
                    token_set.refresh_token,
                    IdempotencyKey(f"mcp-oauth-refresh-{attempt.attempt_id}"),
                )
            await self._resolver.bind_access_token(
                runtime,
                descriptor,
                access_ref,
                IdempotencyKey(f"mcp-oauth-bind-{attempt.attempt_id}"),
            )
            self._state_store.save_grant(
                McpOAuthGrant(
                    connect_id=attempt.connect_id,
                    resource=attempt.resource,
                    issuer=attempt.issuer,
                    client_id=attempt.client_id,
                    scopes=union_scopes(attempt.scopes, token_set.scope),
                    access_token=access_ref,
                    refresh_token=refresh_ref,
                    renews_at=self._renews_at(token_set),
                )
            )
        return McpOAuthCallbackView(
            connect_id=attempt.connect_id,
            status=McpOAuthStatus.AUTHORIZED,
            scopes=union_scopes(attempt.scopes, token_set.scope),
            issuer=attempt.issuer,
            access_token_present=True,
        )

    async def status(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthCallbackView:
        grant = self._state_store.grant(connect_id)
        if grant is None:
            return McpOAuthCallbackView(
                connect_id=connect_id,
                status=McpOAuthStatus.NEEDS_AUTHORIZATION,
            )
        if not await self._access_tokens.holds(grant.access_token.name):
            return McpOAuthCallbackView(
                connect_id=connect_id,
                status=McpOAuthStatus.NEEDS_AUTHORIZATION,
                scopes=grant.scopes,
                issuer=grant.issuer,
            )
        return McpOAuthCallbackView(
            connect_id=connect_id,
            status=McpOAuthStatus.AUTHORIZED,
            scopes=grant.scopes,
            issuer=grant.issuer,
            access_token_present=True,
        )

    async def refresh(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthCallbackView:
        async with self._changing(connect_id):
            return await self._refresh(runtime, connect_id)

    async def renewed(
        self,
        runtime: PluginCatalogRuntime,
        *,
        connect_id: str,
        context_id: ContextId,
        secret_names: frozenset[str],
        token: str,
        refused: bool,
    ) -> str | None:
        """`McpSignIn.renewed`: callers that hold one old token cause one refresh.

        The Agent's Contexts keep the token of the sign-in itself. A renewed one
        stays with the Host, so a renewal changes no Context and ends no session.
        """

        grant = self._state_store.grant(connect_id)
        if grant is None or grant.access_token.name not in secret_names:
            return None
        ends = grant.renews_at is not None and self._clock() >= grant.renews_at
        if (
            not refused
            and not ends
            and await self._newest(runtime, connect_id) == token
        ):
            return None
        if not await self._access_tokens.reaches(grant.access_token.name, context_id):
            return None
        async with self._changing(connect_id):
            newest = await self._newest(runtime, connect_id)
            if newest is not None and newest != token:
                return newest
            if not refused and not ends:
                return None
            try:
                renewed = await self._refresh(runtime, connect_id)
            except (httpx.HTTPError, LookupError, ValueError) as error:
                logger.warning(
                    f"[mcp-oauth] sign-in not renewed connect_id={connect_id!r} "
                    f"refused={refused}: {type(error).__name__}"
                )
                if refused:
                    raise McpOAuthRenewalUnavailable(connect_id) from None
                return None
            if renewed.status is not McpOAuthStatus.AUTHORIZED:
                return None
            return await self._newest(runtime, connect_id)

    async def _newest(
        self, runtime: PluginCatalogRuntime, connect_id: str
    ) -> str | None:
        return await with_secrets(
            partial(
                self._secrets.resolve_instance_secret,
                runtime,
                _newest_secret_name(connect_id),
            )
        )

    async def _keep_newest(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
        token_set: OAuthTokenSet,
        key: str,
    ) -> None:
        await self._secrets.write_instance_secret(
            runtime,
            _newest_secret_name(connect_id),
            token_set.access_token,
            IdempotencyKey(f"mcp-oauth-newest-{key}"),
        )

    def _changing(self, connect_id: str) -> anyio.Lock:
        return self._changes[connect_id]

    def _renews_at(self, token_set: OAuthTokenSet) -> float | None:
        lasts = token_set.expires_in
        return None if lasts is None else self._clock() + lasts - min(60, lasts / 10)

    async def _refresh(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
    ) -> McpOAuthCallbackView:
        grant = self._state_store.grant(connect_id)
        if grant is None or grant.refresh_token is None:
            return McpOAuthCallbackView(
                connect_id=connect_id,
                status=McpOAuthStatus.NEEDS_AUTHORIZATION,
                scopes=() if grant is None else grant.scopes,
                issuer=None if grant is None else grant.issuer,
            )
        refresh_token = await with_secrets(
            partial(
                self._secrets.resolve_instance_secret,
                runtime,
                grant.refresh_token.name,
            )
        )
        if refresh_token is None:
            return McpOAuthCallbackView(
                connect_id=connect_id,
                status=McpOAuthStatus.NEEDS_AUTHORIZATION,
                scopes=grant.scopes,
                issuer=grant.issuer,
            )
        descriptor = self._resolver.resolve(runtime, connect_id)
        self._require_remote_transport(descriptor)
        async with self._client_factory() as client_http:
            protocol = McpOAuthProtocolClient(client_http)
            resource_metadata, authorization_metadata = await protocol.discover(
                resource_url=grant.resource
            )
            validate_callback_issuer(
                expected_issuer=grant.issuer,
                callback_issuer=authorization_metadata.issuer,
            )
            try:
                token_set = await protocol.refresh(
                    metadata=authorization_metadata,
                    client=ClientRegistration(client_id=grant.client_id),
                    resource=resource_metadata.resource,
                    refresh_token=refresh_token,
                )
            except httpx.HTTPStatusError as error:
                if error.response.status_code not in {400, 401, 403}:
                    raise
                self._state_store.remove_grant(connect_id)
                return McpOAuthCallbackView(
                    connect_id=connect_id,
                    status=McpOAuthStatus.NEEDS_AUTHORIZATION,
                )
        # One key per refresh: a shared one would keep the first refreshed value.
        renewal = uuid4().hex
        # The old refresh token may be spent: the new one is stored first.
        if token_set.refresh_token is not None:
            await self._secrets.write_instance_secret(
                runtime,
                grant.refresh_token.name,
                token_set.refresh_token,
                IdempotencyKey(f"mcp-oauth-refresh-token-{renewal}"),
            )
        await self._keep_newest(runtime, connect_id, token_set, renewal)
        scopes = union_scopes(grant.scopes, token_set.scope)
        self._state_store.save_grant(
            grant.model_copy(
                update={"scopes": scopes, "renews_at": self._renews_at(token_set)}
            )
        )
        return McpOAuthCallbackView(
            connect_id=connect_id,
            status=McpOAuthStatus.AUTHORIZED,
            scopes=scopes,
            issuer=grant.issuer,
            access_token_present=True,
        )

    async def begin_step_up(
        self,
        runtime: PluginCatalogRuntime,
        connect_id: str,
        required_scopes: tuple[str, ...],
        *,
        host_url: str,
        operation_key: IdempotencyKey | None = None,
    ) -> McpOAuthAuthorizationStartView:
        grant = self._state_store.grant(connect_id)
        if grant is None:
            raise ValueError(
                "MCP OAuth scope step-up requires an existing grant; "
                f"connect_id={connect_id!r}"
            )
        return await self.begin(
            runtime,
            connect_id,
            scopes=union_scopes(grant.scopes, required_scopes),
            client=ClientRegistration(client_id=grant.client_id),
            host_url=host_url,
            operation_key=operation_key,
        )

    @staticmethod
    def _require_remote_transport(descriptor: McpOAuthServerDescriptor) -> None:
        if descriptor.transport in {
            McpTransport.STREAMABLE_HTTP,
            McpTransport.SSE,
        }:
            return
        raise ValueError(
            "MCP OAuth is only available for streamable-http and sse transports; "
            f"connect_id={descriptor.connect_id!r} transport={descriptor.transport!r}"
        )


class HostMcpSignIn:
    """The `McpSignIn` that Plugins receive before the Host's services exist."""

    def __init__(self) -> None:
        self._bound: tuple[McpOAuthApplicationService, PluginCatalogRuntime] | None = (
            None
        )

    def bind(
        self, service: McpOAuthApplicationService, runtime: PluginCatalogRuntime
    ) -> None:
        self._bound = (service, runtime)

    async def renewed(
        self,
        *,
        connect_id: str,
        context_id: ContextId,
        secret_names: frozenset[str],
        token: str,
        refused: bool,
    ) -> str | None:
        if self._bound is None:
            return None
        service, runtime = self._bound
        return await service.renewed(
            runtime,
            connect_id=connect_id,
            context_id=context_id,
            secret_names=secret_names,
            token=token,
            refused=refused,
        )


def _redirect_uri(host_url: str) -> str:
    return host_url.rstrip("/") + MCP_OAUTH_CALLBACK_PATH


def _new_code_verifier() -> str:
    return secrets.token_urlsafe(32)


def _code_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _access_secret_name(connect_id: str) -> str:
    return f"mcp.oauth.{_connect_digest(connect_id)}.access"


def _newest_secret_name(connect_id: str) -> str:
    return f"mcp.oauth.{_connect_digest(connect_id)}.newest"


def _refresh_secret_name(connect_id: str) -> str:
    return f"mcp.oauth.{_connect_digest(connect_id)}.refresh"


def _connect_digest(connect_id: str) -> str:
    return hashlib.sha256(connect_id.encode("utf-8")).hexdigest()[:24]


def _require_same_resource(expected: str, actual: str) -> None:
    expected_parts = urlsplit(expected)
    actual_parts = urlsplit(actual)
    if (
        expected_parts.scheme != actual_parts.scheme
        or expected_parts.netloc != actual_parts.netloc
        or expected_parts.path != actual_parts.path
    ):
        raise ValueError(
            "MCP OAuth protected-resource metadata changed the package audience; "
            f"expected={expected!r} actual={actual!r}"
        )


__all__ = [
    "CompositeMcpOAuthServerResolver",
    "HostMcpSignIn",
    "McpOAuthAccessTokens",
    "McpOAuthApplicationService",
    "McpOAuthAttempt",
    "McpOAuthAuthorizationStartView",
    "McpOAuthCallbackView",
    "McpOAuthGrant",
    "McpOAuthServerDescriptor",
    "McpOAuthServerOrigin",
    "McpOAuthServerResolver",
    "McpOAuthStatePort",
    "McpOAuthStatus",
    "OwnerlessMcpOAuthServerResolver",
    "PackageMcpOAuthServerPort",
    "PackageMcpOAuthServerResolver",
]
