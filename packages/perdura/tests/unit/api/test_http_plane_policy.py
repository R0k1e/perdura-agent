from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.json import JsonObject, JsonValue
from perdura.api.http.bridge.plugin_ports import router as plugin_ports_router
from perdura.api.http.deps import (
    get_application_services,
    get_plugin_port_use_cases,
    get_webhook_authenticator,
)
from perdura.api.http.ingress.webhooks import router as webhook_router
from perdura.api.http.plane_policy import (
    HTTP_PLANE_POLICIES,
    HttpPlanePolicyMiddleware,
    http_plane_for_path,
)
from perdura.api.http.router_catalog import (
    STREAMING_ROUTE_ENDPOINTS,
    HttpPlane,
    streaming_routes_for_plane,
)
from perdura.api.http.streaming import LiveStreamLifetime, live_stream_lifetime
from perdura.app.application_boundary import (
    BoundaryAuthorization,
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    MutationCallContext,
    UnauthenticatedBoundaryError,
)
from perdura.app.webhook_use_cases import AuthorizedWebhookIngress
from perdura.contracts.webhooks import (
    ValidatedWebhookIngress,
    WebhookIngressRequest,
    WebhookResult,
)
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.primitive.identities import CapabilityToken, PrincipalId
from returns.result import Failure, Result, Success
from starlette.responses import StreamingResponse
from starlette.types import Message

_REQUEST_HEADERS = {
    "Idempotency-Key": "request-plane-policy",
    "X-Request-ID": "request-plane-policy",
}


@pytest.fixture
def api_token(tmp_path: Path) -> InstanceApiToken:
    token = InstanceApiToken(tmp_path / "instance")
    token.ensure()
    return token


class _AuthorityState:
    def __init__(self, remote_url: str | None) -> None:
        self.remote_url = remote_url


class _AuthorityReader:
    def __init__(
        self,
        *,
        local_url: str = "http://testserver",
        remote_url: str | None = None,
        public_base_url: str = "",
    ) -> None:
        self._local_url = local_url
        self._remote_url = remote_url
        self._public_base_url = public_base_url

    @property
    def local_url(self) -> str:
        return self._local_url

    @property
    def public_base_url(self) -> str:
        return self._public_base_url

    def state(self) -> _AuthorityState:
        return _AuthorityState(self._remote_url)


def _add_policy(
    app: FastAPI,
    *,
    local_url: str = "http://testserver",
    remote_url: str | None = None,
    public_base_url: str = "",
    api_token: InstanceApiToken | None = None,
) -> None:
    app.state.live_stream_lifetime = LiveStreamLifetime()
    app.add_middleware(
        HttpPlanePolicyMiddleware,
        api_token=api_token,
        authority_reader=_AuthorityReader(
            local_url=local_url,
            remote_url=remote_url,
            public_base_url=public_base_url,
        ),
    )


def _policy_app(
    *,
    api_token: InstanceApiToken,
    local_url: str = "http://testserver",
    remote_url: str | None = None,
    public_base_url: str = "",
) -> FastAPI:
    app = FastAPI()
    _add_policy(
        app,
        api_token=api_token,
        local_url=local_url,
        remote_url=remote_url,
        public_base_url=public_base_url,
    )

    async def probe(request: Request) -> dict[str, object]:
        body = await request.body()
        return {
            "auth_mode": request.state.auth_mode,
            "principal_id": request.state.principal_id,
            "capabilities": request.state.capabilities,
            "body_size": len(body),
        }

    for path in (
        "/api/v1/probe",
        "/ui-api/v1/probe",
        "/ingress/v1/probe",
        "/bridge/v1/probe",
        "/host/probe",
        "/api/v10/probe",
        "/dashboard/ui",
        "/dashboard/theme.css",
        "/dashboard/app/assets/app.js",
        "/dashboard/unknown",
    ):
        app.add_api_route(path, probe, methods=["GET", "POST"])
    return app


@pytest.mark.parametrize(
    ("path", "expected_plane"),
    [
        ("/dashboard/ui", HttpPlane.HOST),
        ("/dashboard/theme.css", HttpPlane.HOST),
        ("/dashboard/app/assets/app.js", HttpPlane.HOST),
        ("/ui-api/v1/settings", HttpPlane.DASHBOARD),
        ("/", HttpPlane.HOST),
        ("/health", HttpPlane.HOST),
        ("/host/openapi.json", HttpPlane.HOST),
        ("/dashboard/unknown", HttpPlane.HOST),
        ("/mcp/oauth/callback", HttpPlane.HOST),
        ("/mcp/oauth/callback/", None),
        ("/mcp/oauth", None),
        ("/mcp/oauth/reviews/begin", None),
    ],
)
def test_dashboard_and_host_paths_have_exact_plane_ownership(
    path: str,
    expected_plane: HttpPlane | None,
) -> None:
    assert http_plane_for_path(path) is expected_plane


@pytest.mark.anyio
async def test_version_prefix_requires_an_exact_path_segment(
    api_token: InstanceApiToken,
) -> None:
    app = _policy_app(api_token=api_token)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:
        response = await client.get("/api/v10/probe", headers=_REQUEST_HEADERS)

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "not_found"


@pytest.mark.anyio
async def test_instance_token_establishes_operator_independently_of_serve_header(
    api_token: InstanceApiToken,
) -> None:
    app = _policy_app(
        api_token=api_token,
        local_url="http://127.0.0.1:8420",
        remote_url="https://testserver/dashboard/ui",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="https://testserver",
    ) as client:
        response = await client.get(
            "/ui-api/v1/probe",
            headers={
                **_REQUEST_HEADERS,
                "Tailscale-User-Login": "alice@example.com",
            },
        )

    assert response.status_code == 200
    assert response.json()["principal_id"] == "local:operator"


_PUBLIC_ADDRESS = "https://hooks.example.com"
_FIVE_PLANE_PATHS = (
    "/api/v1/probe",
    "/ui-api/v1/probe",
    "/ingress/v1/probe",
    "/bridge/v1/probe",
    "/host/probe",
)


@pytest.mark.anyio
@pytest.mark.parametrize("path", _FIVE_PLANE_PATHS)
@pytest.mark.parametrize(
    "headers",
    [{}, {"Tailscale-User-Login": "alice@example.com"}],
)
async def test_public_authority_is_admitted_only_on_the_ingress_plane(
    api_token: InstanceApiToken,
    path: str,
    headers: dict[str, str],
) -> None:
    app = _policy_app(api_token=api_token, public_base_url=_PUBLIC_ADDRESS)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url=_PUBLIC_ADDRESS,
    ) as client:
        response = await client.get(path, headers={**_REQUEST_HEADERS, **headers})

    if path == "/ingress/v1/probe":
        assert response.status_code == 200
        body = response.json()
        assert body["principal_id"] is None
        return
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "forbidden"


@pytest.mark.anyio
@pytest.mark.parametrize("path", _FIVE_PLANE_PATHS)
async def test_empty_public_base_url_admits_no_additional_authority(
    api_token: InstanceApiToken,
    path: str,
) -> None:
    app = _policy_app(api_token=api_token, public_base_url="")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url=_PUBLIC_ADDRESS,
    ) as client:
        response = await client.get(path, headers=_REQUEST_HEADERS)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "forbidden"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "origin", "expected_status", "allowed_origin"),
    [
        ("/api/v1/probe", "https://external.example", 403, None),
        ("/api/v1/probe", "http://testserver", 200, "http://testserver"),
        ("/ui-api/v1/probe", "http://testserver", 200, "http://testserver"),
        ("/ui-api/v1/probe", "https://external.example", 403, None),
        ("/ingress/v1/probe", "https://external.example", 403, None),
        ("/bridge/v1/probe", "http://testserver", 200, "http://testserver"),
        ("/bridge/v1/probe", "https://external.example", 403, None),
        ("/host/probe", "http://testserver", 200, "http://testserver"),
        ("/dashboard/ui", "http://testserver", 200, "http://testserver"),
        ("/dashboard/theme.css", "http://testserver", 200, "http://testserver"),
        (
            "/dashboard/app/assets/app.js",
            "http://testserver",
            200,
            "http://testserver",
        ),
        ("/dashboard/ui", "https://external.example", 403, None),
        ("/dashboard/theme.css", "https://external.example", 403, None),
        ("/dashboard/app/assets/app.js", "https://external.example", 403, None),
    ],
)
async def test_each_http_plane_enforces_its_declared_cors_policy(
    api_token: InstanceApiToken,
    path: str,
    origin: str,
    expected_status: int,
    allowed_origin: str | None,
) -> None:
    app = _policy_app(api_token=api_token)
    headers = {**_REQUEST_HEADERS, "Origin": origin}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:
        response = await client.get(path, headers=headers)

    assert response.status_code == expected_status
    assert response.headers.get("access-control-allow-origin") == allowed_origin


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/ingress/v1/probe", "/host/probe"])
async def test_cors_disabled_planes_accept_requests_without_an_origin(
    api_token: InstanceApiToken,
    path: str,
) -> None:
    app = _policy_app(api_token=api_token)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:
        response = await client.get(path, headers=_REQUEST_HEADERS)

    assert response.status_code == 200


async def _oversized_stream() -> AsyncIterator[bytes]:
    yield b"x" * (64 * 1024)
    yield b"x"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("content", "extra_headers"),
    [
        (b"x", {"Content-Length": str(64 * 1024 + 1)}),
        (_oversized_stream(), {}),
        (b"x" * (64 * 1024 + 1), {"Content-Length": "1"}),
    ],
)
async def test_body_limit_rejects_declared_streamed_and_falsely_small_lengths(
    api_token: InstanceApiToken,
    content: bytes | AsyncIterator[bytes],
    extra_headers: dict[str, str],
) -> None:
    app = _policy_app(api_token=api_token)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/host/probe",
            headers={**_REQUEST_HEADERS, **extra_headers},
            content=content,
        )

    assert response.status_code == 400


def _http_scope(path: str, *, spec_version: str) -> dict[str, object]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"x-request-id", b"sse-liveness"), (b"host", b"testserver")],
        "server": ("testserver", 80),
        "client": ("testclient", 12345),
        "state": {},
    }


@pytest.mark.anyio
async def test_streaming_response_ends_when_the_client_disconnects(
    api_token: InstanceApiToken,
) -> None:
    """The freeze (ASGI spec_version < 2.4, the path py-spy caught in the
    incident): a StreamingResponse runs listen_for_disconnect against the
    receive channel. The old buffered-replay stub never emitted http.disconnect,
    so that loop spun the single event loop forever. The transparent wrapper
    forwards the real disconnect, so the stream ends and the loop stays live."""

    stream_cancelled = anyio.Event()

    async def forever() -> AsyncIterator[bytes]:
        try:
            while True:
                yield b"data: tick\n\n"
                await anyio.sleep(0.01)
        finally:
            stream_cancelled.set()

    app = FastAPI()
    _add_policy(app)

    @app.get("/host/sse")
    async def sse() -> StreamingResponse:
        return StreamingResponse(forever(), media_type="text/event-stream")

    inbound: list[Message] = [
        {"type": "http.request", "body": b"", "more_body": False},
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        if inbound:
            return inbound.pop(0)
        await anyio.sleep_forever()
        raise AssertionError("unreachable: sleep_forever never returns")

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    # A sentinel task must keep scheduling throughout: if the loop were seized,
    # it would never advance and fail_after would trip.
    ticks = 0

    async def sentinel() -> None:
        nonlocal ticks
        while not stream_cancelled.is_set():
            ticks += 1
            await anyio.sleep(0.005)

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(sentinel)
            await app(_http_scope("/host/sse", spec_version="2.3"), receive, send)

    assert stream_cancelled.is_set()
    assert ticks > 0


@pytest.mark.anyio
async def test_unknown_path_returns_the_stable_not_found_problem(
    api_token: InstanceApiToken,
) -> None:
    app = _policy_app(api_token=api_token)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:
        response = await client.get("/unregistered", headers=_REQUEST_HEADERS)

    assert response.status_code == 404


@pytest.mark.anyio
async def test_host_bulkhead_returns_stable_unavailable_without_entering_the_app(
    api_token: InstanceApiToken,
) -> None:
    app = FastAPI()
    _add_policy(app)
    release = anyio.Event()
    all_started = anyio.Event()
    lock = anyio.Lock()
    entered = 0

    @app.get("/host/block")
    async def block() -> dict[str, str]:
        nonlocal entered
        async with lock:
            entered += 1
            if entered == 16:
                all_started.set()
        await release.wait()
        return {"status": "released"}

    responses: list[httpx.Response] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:

        async def occupy_slot() -> None:
            response = await client.get("/host/block", headers=_REQUEST_HEADERS)
            responses.append(response)

        async with anyio.create_task_group() as task_group:
            for _ in range(16):
                task_group.start_soon(occupy_slot)
            await all_started.wait()
            overflow = await client.get("/host/block", headers=_REQUEST_HEADERS)
            assert entered == 16
            release.set()

    assert overflow.status_code == 503
    problem = overflow.json()["detail"]
    assert problem["code"] == "unavailable"
    assert problem["detail"] == {
        "refusal": "plane_saturation",
        "plane": "host",
        "budget": "work",
        "limit": 16,
    }
    assert overflow.headers["retry-after"].isdigit()
    assert int(overflow.headers["retry-after"]) >= 1
    assert len(responses) == 16
    assert all(response.status_code == 200 for response in responses)


def test_plane_policies_record_separate_work_and_stream_derivations() -> None:
    assert HTTP_PLANE_POLICIES[HttpPlane.PUBLIC].concurrency_limit == 64
    assert HTTP_PLANE_POLICIES[HttpPlane.PUBLIC].stream_limit == 1024
    assert HTTP_PLANE_POLICIES[HttpPlane.PUBLIC].stream_readers == 16
    assert HTTP_PLANE_POLICIES[HttpPlane.PUBLIC].streams_per_reader == 64

    assert HTTP_PLANE_POLICIES[HttpPlane.DASHBOARD].concurrency_limit == 32
    assert HTTP_PLANE_POLICIES[HttpPlane.DASHBOARD].stream_limit == 64
    assert HTTP_PLANE_POLICIES[HttpPlane.DASHBOARD].stream_readers == 16
    assert HTTP_PLANE_POLICIES[HttpPlane.DASHBOARD].streams_per_reader == 4

    for plane in (HttpPlane.INGRESS, HttpPlane.BRIDGE, HttpPlane.HOST):
        policy = HTTP_PLANE_POLICIES[plane]
        assert policy.stream_limit == 0
        assert policy.stream_readers == 0
        assert policy.streams_per_reader == 0


@pytest.mark.anyio
async def test_host_stop_answers_an_in_flight_work_request_as_unavailable(
    api_token: InstanceApiToken,
) -> None:
    app = FastAPI()
    _add_policy(app, api_token=api_token)
    held = anyio.Event()

    @app.get("/host/hold")
    async def hold() -> dict[str, str]:
        held.set()
        await anyio.sleep_forever()
        return {"status": "released"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:
        response_box: list[httpx.Response] = []

        async def wait_for_hold() -> None:
            response_box.append(
                await client.get("/host/hold", headers=_REQUEST_HEADERS)
            )

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(wait_for_hold)
                await held.wait()
                live_stream_lifetime(app).close()

    assert len(response_box) == 1
    response = response_box[0]
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"


@pytest.mark.anyio
async def test_a_stopping_host_refuses_new_work_as_unavailable(
    api_token: InstanceApiToken,
) -> None:
    app = _policy_app(api_token=api_token)
    live_stream_lifetime(app).close()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": f"Bearer {api_token.read()}"},
        base_url="http://testserver",
    ) as client:
        response = await client.get("/api/v1/probe", headers=_REQUEST_HEADERS)

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"


@pytest.mark.anyio
async def test_a_stopping_host_refuses_unauthenticated_work_as_unavailable(
    api_token: InstanceApiToken,
) -> None:
    app = _policy_app(api_token=api_token)
    live_stream_lifetime(app).close()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        response = await client.get("/api/v1/probe", headers=_REQUEST_HEADERS)

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "unavailable"


def test_streaming_routes_are_declared_by_the_router_catalog() -> None:
    assert {
        route.endpoint
        for plane in HttpPlane
        for route in streaming_routes_for_plane(plane)
    } == STREAMING_ROUTE_ENDPOINTS
    assert all(
        HTTP_PLANE_POLICIES[plane].stream_limit > 0
        for plane in HttpPlane
        for _route in streaming_routes_for_plane(plane)
    )


def _unauthenticated() -> UnauthenticatedBoundaryError:
    return UnauthenticatedBoundaryError(
        problem=BoundaryProblem(message="The route credential is invalid.")
    )


class _BridgePorts:
    def __init__(self, *, authorized: bool) -> None:
        self._authorized = authorized
        self.contexts: list[MutationCallContext] = []

    async def authenticate_bridge(
        self,
        bridge_token: CapabilityToken,
    ) -> Result[BoundaryAuthorization, BoundaryError]:
        if not self._authorized:
            return Failure(_unauthenticated())
        return Success(
            BoundaryAuthorization(
                principal_id=PrincipalId("plugin-bridge:binding-1"),
                capabilities=frozenset({bridge_token}),
            )
        )

    async def dispatch_bridge_call(
        self,
        context: BoundaryCallContext,
        *,
        bridge_token: CapabilityToken,
        port_name: str,
        request: JsonObject,
    ) -> Result[JsonObject, BoundaryError]:
        del port_name, request
        self.contexts.append(context)
        capabilities: list[JsonValue] = []
        for item in sorted(context.capabilities):
            capabilities.append(str(item))
        response: JsonObject = {
            "principal_id": str(context.principal_id),
            "capabilities": capabilities,
            "bridge_token": str(bridge_token),
        }
        return Success(response)


class _WebhookAuthenticator:
    def __init__(self, *, authorized: bool) -> None:
        self._authorized = authorized

    async def authenticate_delivery(
        self,
        endpoint_id: str,
        request: WebhookIngressRequest,
    ) -> Result[AuthorizedWebhookIngress, BoundaryError]:
        if not self._authorized:
            return Failure(_unauthenticated())
        authorization = BoundaryAuthorization(
            principal_id=PrincipalId(f"webhook:{endpoint_id}"),
            capabilities=frozenset({CapabilityToken("webhooks:deliver")}),
        )
        return Success(
            AuthorizedWebhookIngress(
                authorization=authorization,
                request=request,
                ingress=ValidatedWebhookIngress(
                    payload={"accepted": True},
                    headers=request.headers,
                ),
            )
        )


class _WebhookApplication:
    def __init__(self) -> None:
        self.contexts: list[BoundaryCallContext] = []

    async def ingest_authorized(
        self,
        context: BoundaryCallContext,
        runtime: object,
        endpoint_id: str,
        request: WebhookIngressRequest,
        ingress: ValidatedWebhookIngress,
    ) -> Result[WebhookResult, BoundaryError]:
        del runtime, endpoint_id, request, ingress
        self.contexts.append(context)
        return Success(WebhookResult(status="ok"))


class _RouteServices:
    def __init__(self, webhooks: _WebhookApplication | None = None) -> None:
        self.runtime = object()
        self.webhooks = webhooks


def _bridge_app(ports: _BridgePorts) -> FastAPI:
    app = FastAPI()
    _add_policy(app)
    app.include_router(plugin_ports_router)
    services = _RouteServices()
    app.dependency_overrides[get_application_services] = lambda: services
    app.dependency_overrides[get_plugin_port_use_cases] = lambda: ports
    return app


@pytest.mark.anyio
@pytest.mark.parametrize("authorized", [False, True])
async def test_bridge_authentication_precedes_application_and_owns_context(
    api_token: InstanceApiToken,
    authorized: bool,
) -> None:
    ports = _BridgePorts(authorized=authorized)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_bridge_app(ports)),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/bridge/v1/plugin-ports/token-1/send",
            headers=_REQUEST_HEADERS,
            json={"message": "hello"},
        )

    if not authorized:
        assert response.status_code == 401
        assert ports.contexts == []
        return
    assert response.status_code == 200
    assert response.json() == {
        "principal_id": "plugin-bridge:binding-1",
        "capabilities": ["token-1"],
        "bridge_token": "token-1",
    }
    assert len(ports.contexts) == 1


def _ingress_app(
    authenticator: _WebhookAuthenticator,
    webhooks: _WebhookApplication,
) -> FastAPI:
    app = FastAPI()
    _add_policy(app)
    app.include_router(webhook_router)
    services = _RouteServices(webhooks)
    app.dependency_overrides[get_application_services] = lambda: services
    app.dependency_overrides[get_webhook_authenticator] = lambda: authenticator
    return app


@pytest.mark.anyio
@pytest.mark.parametrize("authorized", [False, True])
async def test_ingress_authentication_precedes_application_and_owns_context(
    api_token: InstanceApiToken,
    authorized: bool,
) -> None:
    authenticator = _WebhookAuthenticator(authorized=authorized)
    webhooks = _WebhookApplication()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_ingress_app(authenticator, webhooks)),
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/ingress/v1/webhooks/orders",
            headers={**_REQUEST_HEADERS, "Content-Type": "application/json"},
            json={"event": "created"},
        )

    if not authorized:
        assert response.status_code == 401
        assert webhooks.contexts == []
        return
    assert response.status_code == 200
    assert response.text == "ok"
    assert len(webhooks.contexts) == 1
    context = webhooks.contexts[0]
    assert str(context.principal_id) == "webhook:orders"
    assert {str(item) for item in context.capabilities} == {"webhooks:deliver"}
