from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.http_app import create_test_http_app
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.api.http.plane_policy import HttpPlanePolicyMiddleware
from perdura.api.http.streaming import LiveStreamLifetime
from perdura.contracts.dashboard.backend import RemoteAccessReasonKind
from perdura.infra.persistence.security.api_token import InstanceApiToken


@dataclass(frozen=True)
class _ServeState:
    remote_url: str | None


@dataclass(frozen=True)
class _TransportAuthority:
    local_url: str
    remote_url: str | None
    public_base_url: str = ""

    def state(self) -> _ServeState:
        return _ServeState(remote_url=self.remote_url)


@pytest.fixture
def api_token(tmp_path: Path) -> InstanceApiToken:
    authority = InstanceApiToken(tmp_path / "instance")
    authority.ensure()
    return authority


def _authority_app(api_token: InstanceApiToken) -> FastAPI:
    app = FastAPI()
    app.state.live_stream_lifetime = LiveStreamLifetime()
    app.add_middleware(
        HttpPlanePolicyMiddleware,
        api_token=api_token,
        authority_reader=_TransportAuthority(
            local_url="http://127.0.0.1:8420",
            remote_url="https://backend.example-tailnet.ts.net:8443/dashboard/ui",
            public_base_url="https://hooks.example.com",
        ),
    )

    @app.get("/ui-api/v1/probe")
    async def probe(request: Request) -> dict[str, str | None]:
        return {"principal_id": getattr(request.state, "principal_id", None)}

    @app.get("/bridge/v1/probe")
    async def bridge_probe(request: Request) -> dict[str, str | None]:
        return {"principal_id": getattr(request.state, "principal_id", None)}

    @app.get("/api/v1/probe")
    async def public_probe(request: Request) -> dict[str, str | None]:
        return {"principal_id": getattr(request.state, "principal_id", None)}

    @app.get("/ingress/v1/probe")
    async def ingress_probe(request: Request) -> dict[str, str | None]:
        return {"principal_id": getattr(request.state, "principal_id", None)}

    @app.get("/host/probe")
    async def host_probe(request: Request) -> dict[str, str | None]:
        return {"principal_id": getattr(request.state, "principal_id", None)}

    return app


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("base_url", "headers", "expected_status", "expected_principal"),
    [
        (
            "http://127.0.0.1:8420",
            {},
            401,
            None,
        ),
        (
            "https://backend.example-tailnet.ts.net:8443",
            {"Tailscale-User-Login": "alice@example.com"},
            401,
            None,
        ),
        (
            "https://backend.example-tailnet.ts.net:8443",
            {},
            401,
            None,
        ),
        (
            "http://127.0.0.1:8420",
            {"Tailscale-User-Login": "alice@example.com"},
            401,
            None,
        ),
        (
            "https://unknown.example",
            {},
            403,
            None,
        ),
    ],
)
async def test_request_authority_refuses_anonymous_and_forged_identities(
    api_token: InstanceApiToken,
    base_url: str,
    headers: dict[str, str],
    expected_status: int,
    expected_principal: str | None,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_authority_app(api_token)),
        base_url=base_url,
    ) as client:
        response = await client.get(
            "/ui-api/v1/probe",
            headers={"X-Request-ID": "transport-authority", **headers},
        )

    assert response.status_code == expected_status
    if expected_principal is not None:
        assert response.json()["principal_id"] == expected_principal


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("base_url", "path", "expected_status"),
    [
        ("http://127.0.0.1:8420", "/api/v1/probe", 200),
        ("http://127.0.0.1:8420", "/ui-api/v1/probe", 200),
        ("https://backend.example-tailnet.ts.net:8443", "/ui-api/v1/probe", 200),
        ("https://backend.example-tailnet.ts.net:8443", "/api/v1/probe", 403),
        ("https://backend.example-tailnet.ts.net", "/ui-api/v1/probe", 403),
        ("https://backend.example-tailnet.ts.net:443", "/ui-api/v1/probe", 403),
        ("https://backend.example-tailnet.ts.net:10000", "/ui-api/v1/probe", 403),
    ],
)
@pytest.mark.parametrize("forged_identity", [False, True])
async def test_instance_token_is_the_operator_identity_on_each_admitted_transport(
    api_token: InstanceApiToken,
    base_url: str,
    path: str,
    expected_status: int,
    forged_identity: bool,
) -> None:
    headers = {
        "Authorization": f"Bearer {api_token.read()}",
        "X-Request-ID": "transport-authority-token",
    }
    if forged_identity:
        headers["Tailscale-User-Login"] = "alice@example.com"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_authority_app(api_token)),
        base_url=base_url,
        headers=headers,
    ) as client:
        response = await client.get(path)

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["principal_id"] == "local:operator"
    else:
        assert response.json()["detail"]["code"] == "forbidden"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "expected_status", "expected_principal"),
    [
        ("/ingress/v1/probe", 200, None),
        ("/api/v1/probe", 403, None),
        ("/ui-api/v1/probe", 403, None),
        ("/bridge/v1/probe", 403, None),
        ("/host/probe", 403, None),
    ],
)
async def test_public_authority_reaches_only_the_ingress_plane(
    api_token: InstanceApiToken,
    path: str,
    expected_status: int,
    expected_principal: str | None,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_authority_app(api_token)),
        base_url="https://hooks.example.com",
    ) as client:
        response = await client.get(
            path,
            headers={"X-Request-ID": "public-authority"},
        )

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["principal_id"] is expected_principal


@pytest.mark.anyio
async def test_public_ingress_ignores_a_tailscale_identity_header(
    api_token: InstanceApiToken,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_authority_app(api_token)),
        base_url="https://hooks.example.com",
    ) as client:
        response = await client.get(
            "/ingress/v1/probe",
            headers={
                "X-Request-ID": "public-authority-tailscale",
                "Tailscale-User-Login": "alice@example.com",
            },
        )

    assert response.status_code == 200
    assert response.json()["principal_id"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "origin"),
    [
        ("/ui-api/v1/probe", "tauri://localhost"),
        ("/ui-api/v1/probe", "http://tauri.localhost"),
        ("/bridge/v1/probe", "tauri://localhost"),
        ("/bridge/v1/probe", "http://tauri.localhost"),
    ],
)
async def test_packaged_tauri_origins_can_call_native_http_planes(
    api_token: InstanceApiToken,
    path: str,
    origin: str,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_authority_app(api_token)),
        base_url="http://127.0.0.1:8420",
    ) as client:
        response = await client.get(
            path,
            headers={
                "Authorization": f"Bearer {api_token.read()}",
                "Origin": origin,
                "X-Request-ID": "native-origin",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


@pytest.mark.anyio
async def test_arbitrary_web_origin_stays_forbidden_for_native_http_planes(
    api_token: InstanceApiToken,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_authority_app(api_token)),
        base_url="http://127.0.0.1:8420",
    ) as client:
        response = await client.get(
            "/ui-api/v1/probe",
            headers={
                "Origin": "https://arbitrary.example",
                "X-Request-ID": "native-origin-forbidden",
            },
        )

    assert response.status_code == 403


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("origin", "expected_status"),
    [
        ("https://backend.example-tailnet.ts.net:8443", 200),
        ("https://backend.example-tailnet.ts.net", 403),
        ("https://backend.example-tailnet.ts.net:443", 403),
    ],
)
async def test_funnel_browser_origin_requires_the_active_port(
    api_token: InstanceApiToken, origin: str, expected_status: int
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_authority_app(api_token)),
        base_url="https://backend.example-tailnet.ts.net:8443",
    ) as client:
        response = await client.get(
            "/ui-api/v1/probe",
            headers={
                "Authorization": f"Bearer {api_token.read()}",
                "Origin": origin,
                "X-Request-ID": "funnel-origin-port",
            },
        )
    assert response.status_code == expected_status


async def _backend_section_reads(root: Path) -> JsonObject:
    """One real Host serves the Backend section once with and once without a
    Serve identity."""
    root.mkdir(parents=True, exist_ok=True)
    authority = _TransportAuthority(
        local_url="http://127.0.0.1:8420",
        remote_url="https://backend.example-tailnet.ts.net:8443/dashboard/ui",
    )
    app = create_test_http_app(root / "instance", authority_reader=authority)
    reads: JsonObject = {}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://backend.example-tailnet.ts.net:8443",
        ) as client:
            for authenticated, identity in _SERVE_CREDENTIALS:
                headers = {"X-Request-ID": "real-host-transport-authority"}
                if authenticated:
                    headers["Authorization"] = (
                        f"Bearer {InstanceApiToken(root / 'instance').read()}"
                    )
                if identity is not None:
                    headers["Tailscale-User-Login"] = identity
                response = await client.get(
                    "/ui-api/v1/backend/section",
                    params={"surface_kind": "mobile-app"},
                    headers=headers,
                )
                reads[str((authenticated, identity))] = {
                    "status": response.status_code,
                    "body": response.json(),
                }
    return reads


_SERVE_CREDENTIALS = (
    (True, "alice@example.com"),
    (True, None),
    (False, "alice@example.com"),
    (False, None),
)


@pytest.mark.anyio
@pytest.mark.xdist_group("real-host-backend-section")
@pytest.mark.parametrize(
    ("authenticated", "identity", "expected_status"),
    [
        (True, "alice@example.com", 200),
        (True, None, 200),
        (False, "alice@example.com", 401),
        (False, None, 401),
    ],
)
async def test_real_host_backend_section_requires_instance_token_before_dispatch(
    module_temp_root: Path,
    authenticated: bool,
    identity: str | None,
    expected_status: int,
) -> None:
    reads = await observed_once(
        module_temp_root,
        "real-host-backend-section",
        lambda attempt_root: _backend_section_reads(attempt_root),
    )
    read = reads[str((authenticated, identity))]
    assert isinstance(read, dict)
    assert read["status"] == expected_status
    if authenticated:
        access = read["body"]["access"]
        assert set(access["reason"]) == {"kind", "detail"}
        assert access["reason"]["kind"] in {
            member.value for member in RemoteAccessReasonKind
        }


pytestmark = pytest.mark.contract_family("public.api")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    ["/api/v1/filesystem/directories", "/ui-api/v1/backend/section"],
)
@pytest.mark.parametrize("forged_identity", [False, True])
async def test_real_host_api_refuses_requests_without_an_instance_token(
    tmp_path: Path,
    path: str,
    forged_identity: bool,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
        ) as client:
            headers = {"X-Request-ID": "missing-instance-token"}
            if forged_identity:
                headers["Tailscale-User-Login"] = "alice@example.com"
            response = await client.get(
                path,
                headers=headers,
                params={"surface_kind": "web-browser"},
            )

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "unauthenticated"
