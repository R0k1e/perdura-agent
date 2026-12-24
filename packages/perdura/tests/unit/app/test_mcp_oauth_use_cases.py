from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
import pytest
from perdura.abi.plugin.runtime_settings import McpTransport
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.mcp_oauth_protocol import ClientRegistration
from perdura.app.mcp_oauth_use_cases import (
    McpOAuthApplicationService,
    McpOAuthServerDescriptor,
    McpOAuthServerOrigin,
)
from perdura.infra.persistence.security.mcp_oauth_state import (
    JsonFileMcpOAuthStateStore,
)
from perdura.primitive.identities import ContextId

_HOST = "http://127.0.0.1:8420"


class _Runtime:
    pass


class _Resolver:
    def __init__(self, descriptor: McpOAuthServerDescriptor) -> None:
        self.descriptor = descriptor
        self.bound: list[tuple[str, OpaqueSecretRef]] = []

    def resolve(self, runtime: object, connect_id: str) -> McpOAuthServerDescriptor:
        del runtime
        if connect_id != self.descriptor.connect_id:
            raise LookupError(f"unknown MCP server {connect_id!r}")
        return self.descriptor

    async def bind_access_token(
        self,
        runtime: object,
        descriptor: McpOAuthServerDescriptor,
        reference: OpaqueSecretRef,
        idempotency_key: object,
    ) -> None:
        del runtime, idempotency_key
        self.bound.append((descriptor.connect_id, reference))


class _Secrets:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str]] = []
        self.values: dict[str, str] = {}
        self.keys: list[object] = []

    async def store(self, name: str, value: str, command_id: object) -> None:
        del command_id
        self.writes.append((name, value))
        self.values[name] = value

    async def holds(self, name: str) -> bool:
        return name in self.values

    async def reaches(self, name: str, context_id: ContextId) -> bool:
        return context_id != "disabled" and name in self.values

    async def write_instance_secret(
        self,
        runtime: object,
        name: str,
        plaintext: str,
        idempotency_key: object,
    ) -> object:
        del runtime
        self.keys.append(idempotency_key)
        self.writes.append((name, plaintext))
        self.values[name] = plaintext
        return object()

    def resolve_instance_secret(self, runtime: object, name: str | None) -> str | None:
        del runtime
        if name is None:
            return None
        return self.values.get(name)


def _descriptor(
    transport: McpTransport = McpTransport.STREAMABLE_HTTP,
) -> McpOAuthServerDescriptor:
    return McpOAuthServerDescriptor(
        connect_id="linear/cloud",
        plugin_name="linear",
        plugin_version="1.0.0",
        origin=McpOAuthServerOrigin.PACKAGE,
        transport=transport,
        url="https://mcp.example.test/mcp",
    )


def _service(
    tmp_path: Path,
    transport: httpx.AsyncBaseTransport,
    descriptor: McpOAuthServerDescriptor | None = None,
    clock: Callable[[], float] | None = None,
) -> tuple[McpOAuthApplicationService, _Resolver, _Secrets]:
    resolver = _Resolver(descriptor or _descriptor())
    secrets = _Secrets()
    state = JsonFileMcpOAuthStateStore(tmp_path / "oauth.json", clock=lambda: 100.0)

    def build_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    return (
        McpOAuthApplicationService(
            state_store=state,
            resolver=resolver,
            secrets=secrets,
            access_tokens=secrets,
            client_factory=build_client,
            clock=clock or (lambda: 100.0),
        ),
        resolver,
        secrets,
    )


def _transport(
    handler: Callable[[httpx.Request], httpx.Response],
) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _state(authorization_url: str) -> str:
    return parse_qs(urlsplit(authorization_url).query)["state"][0]


def _metadata_responses(request: httpx.Request) -> httpx.Response:
    if request.url == httpx.URL("https://mcp.example.test/mcp"):
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": (
                    'Bearer resource="https://mcp.example.test/mcp", '
                    'resource_metadata="https://mcp.example.test/.well-known/protected"'
                )
            },
            request=request,
        )
    if request.url == httpx.URL("https://mcp.example.test/.well-known/protected"):
        return httpx.Response(
            200,
            json={
                "resource": "https://mcp.example.test/mcp",
                "authorization_servers": ["https://issuer.example.test"],
            },
            request=request,
        )
    if request.url == httpx.URL(
        "https://issuer.example.test/.well-known/oauth-authorization-server"
    ):
        return httpx.Response(
            200,
            json={
                "issuer": "https://issuer.example.test",
                "authorization_endpoint": "https://issuer.example.test/authorize",
                "token_endpoint": "https://issuer.example.test/token",
            },
            request=request,
        )
    if request.url == httpx.URL("https://issuer.example.test/token"):
        return httpx.Response(
            200,
            json={
                "access_token": "access-token",  # pragma: allowlist secret
                "refresh_token": "refresh-token",  # pragma: allowlist secret
                "token_type": "Bearer",
            },
            request=request,
        )
    raise AssertionError(f"unexpected OAuth fixture request: {request.url!s}")


@pytest.mark.asyncio
async def test_begin_discovers_issuer_and_builds_pkce_resource_authorization_url(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path, _transport(_metadata_responses))

    view = await service.begin(
        _Runtime(),
        "linear/cloud",
        scopes=("issues:read",),
        client=ClientRegistration(client_id="linear-client"),
        host_url=_HOST,
    )

    query = parse_qs(urlsplit(view.authorization_url).query)
    assert query["resource"] == ["https://mcp.example.test/mcp"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["issues:read"]
    assert query["redirect_uri"] == [f"{_HOST}/mcp/oauth/callback"]
    assert query["state"] == [_state(view.authorization_url)]
    assert view.expires_at > view.created_at


@pytest.mark.asyncio
async def test_callback_exchanges_code_stores_opaque_grant_and_binds_header(
    tmp_path: Path,
) -> None:
    service, resolver, secrets = _service(tmp_path, _transport(_metadata_responses))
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
    assert result.connect_id == "linear/cloud"
    assert result.access_token_present is True
    assert secrets.writes == [
        (secrets.writes[0][0], "access-token"),
        (secrets.writes[1][0], "access-token"),
        (secrets.writes[2][0], "refresh-token"),
    ]
    assert resolver.bound == [
        ("linear/cloud", OpaqueSecretRef(name=secrets.writes[0][0]))
    ]
    _value_to_redact_1 = "access-token"
    assert _value_to_redact_1 not in result.model_dump_json()
    _value_to_redact_2 = "refresh-token"
    assert _value_to_redact_2 not in result.model_dump_json()


@pytest.mark.asyncio
async def test_callback_error_is_issuer_bound_and_single_use(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path, _transport(_metadata_responses))
    start = await service.begin(
        _Runtime(),
        "linear/cloud",
        scopes=(),
        client=ClientRegistration(client_id="linear-client"),
        host_url=_HOST,
    )

    result = await service.callback(
        _Runtime(),
        state=_state(start.authorization_url),
        code=None,
        issuer="https://issuer.example.test",
        host_url=_HOST,
        error="access_denied",
        error_description="operator denied",
    )

    assert result.status == "authorization_denied"
    with pytest.raises(ValueError, match="unknown or expired"):
        await service.callback(
            _Runtime(),
            state=_state(start.authorization_url),
            code="late-code",
            issuer="https://issuer.example.test",
            host_url=_HOST,
        )


@pytest.mark.asyncio
async def test_stdio_is_not_an_oauth_server(tmp_path: Path) -> None:
    service, _, _ = _service(
        tmp_path,
        _transport(_metadata_responses),
        descriptor=_descriptor(McpTransport.STDIO),
    )

    with pytest.raises(ValueError, match="stdio"):
        await service.begin(
            _Runtime(),
            "linear/cloud",
            scopes=(),
            client=ClientRegistration(client_id="linear-client"),
            host_url=_HOST,
        )


@pytest.mark.asyncio
async def test_refresh_keeps_the_new_token_with_the_host(
    tmp_path: Path,
) -> None:
    service, resolver, secrets = _service(tmp_path, _transport(_metadata_responses))
    start = await service.begin(
        _Runtime(),
        "linear/cloud",
        scopes=("issues:read",),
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
    before = secrets.writes[0][0]

    result = await service.refresh(_Runtime(), "linear/cloud")

    assert result.status == "authorized"
    await service.refresh(_Runtime(), "linear/cloud")
    # The Agent's secret stays: changing it would replace its live Plugins.
    assert [name for name, _ in secrets.writes].count(before) == 1
    # Each refresh is its own write: a repeated key would keep the older token.
    assert len(secrets.keys) == len(set(secrets.keys)) == 6
    assert resolver.bound[-1] == ("linear/cloud", OpaqueSecretRef(name=before))


@pytest.mark.asyncio
async def test_scope_step_up_requests_one_union_without_old_scope_loss(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path, _transport(_metadata_responses))
    start = await service.begin(
        _Runtime(),
        "linear/cloud",
        scopes=("issues:read",),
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

    step_up = await service.begin_step_up(
        _Runtime(),
        "linear/cloud",
        ("teams:read",),
        host_url=_HOST,
    )

    assert step_up.scopes == ("issues:read", "teams:read")


@pytest.mark.asyncio
async def test_invalid_grant_removes_authorization_and_projects_needs_authorization(
    tmp_path: Path,
) -> None:
    def revoked_handler(request: httpx.Request) -> httpx.Response:
        if request.url == httpx.URL("https://issuer.example.test/token"):
            form = httpx.QueryParams(request.content.decode("utf-8"))
            if form.get("grant_type") == "authorization_code":
                return _metadata_responses(request)
            return httpx.Response(
                400,
                json={"error": "invalid_grant"},
                request=request,
            )
        return _metadata_responses(request)

    service, _, _ = _service(tmp_path, _transport(revoked_handler))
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

    result = await service.refresh(_Runtime(), "linear/cloud")

    assert result.status == "needs_authorization"
    assert (await service.status(_Runtime(), "linear/cloud")).status == (
        "needs_authorization"
    )


@pytest.mark.asyncio
async def test_renewal_answers_only_the_sign_in_and_context_it_belongs_to(
    tmp_path: Path,
) -> None:
    now = [100.0]
    refreshed: list[str] = []

    def answers(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/token":
            return _metadata_responses(request)
        refreshed.append(request.content.decode())
        return httpx.Response(
            200,
            json={
                "access_token": f"access-{len(refreshed)}",
                "refresh_token": f"refresh-{len(refreshed)}",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
            request=request,
        )

    service, _, secrets = _service(tmp_path, _transport(answers), clock=lambda: now[0])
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
    name = secrets.writes[0][0]

    async def renewed(
        token: str,
        *,
        refused: bool = True,
        context: str = "agent",
        names: frozenset[str] = frozenset({name}),
    ) -> str | None:
        return await service.renewed(
            _Runtime(),
            connect_id="linear/cloud",
            context_id=ContextId(context),
            secret_names=names,
            token=token,
            refused=refused,
        )

    # A server configured with another secret, or a Context without this one.
    assert await renewed("access-1", names=frozenset({"other"})) is None
    assert await renewed("access-1", context="disabled") is None
    assert await renewed("access-1", refused=False) is None
    assert len(refreshed) == 1

    answered: list[str | None] = []

    async def refused_once() -> None:
        answered.append(await renewed("access-1"))

    async with anyio.create_task_group() as callers:
        for _ in range(4):
            callers.start_soon(refused_once)
    assert answered == ["access-2"] * 4
    assert len(refreshed) == 2

    now[0] += 3600 - 60
    assert await renewed("access-2", refused=False) == "access-3"
