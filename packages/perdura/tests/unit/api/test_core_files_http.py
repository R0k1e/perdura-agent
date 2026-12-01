from __future__ import annotations

import gzip
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from perdura.api.http.app import create_app
from perdura.api.http.dashboard.assets import router as dashboard_assets_router
from perdura.api.http.dashboard.updates import router as ui_router
from perdura.api.http.deps import (
    SERVER_STATE_KEY,
    HostServerState,
    get_application_services,
    get_webhook_authenticator,
)
from perdura.api.http.host.root import router as host_root_router
from perdura.api.http.ingress.webhooks import router as ingress_router
from perdura.app.application_boundary import (
    BoundaryAuthorization,
)
from perdura.app.update_models import GuidedUpgradePlan, ProductUpdateSummary
from perdura.app.webhook_use_cases import AuthorizedWebhookIngress
from perdura.contracts.webhooks import (
    ValidatedWebhookIngress,
    WebhookIngressRequest,
    WebhookResult,
)
from perdura.primitive.identities import CapabilityToken, PrincipalId
from returns.result import Success
from starlette.applications import Starlette


class _TransportState:
    remote_url: str | None = None


class _TransportAuthority:
    @property
    def local_url(self) -> str:
        return "http://testserver"

    @property
    def public_base_url(self) -> str:
        return ""

    def state(self) -> _TransportState:
        return _TransportState()


class _FakeWebhooks:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def ingest_authorized(self, context, runtime, endpoint_id, request, ingress):
        del context, runtime, ingress
        self.calls.append(("ingest", (endpoint_id, request)))
        return Success(WebhookResult(status="ok"))


class _FakeWebhookAuthenticator:
    async def authenticate_challenge(self, endpoint_id, challenge, headers, *, peer=""):
        del headers
        return Success(
            BoundaryAuthorization(
                principal_id=PrincipalId(f"webhook:{endpoint_id}"),
                capabilities=frozenset({CapabilityToken("webhooks:deliver")}),
            )
        )

    async def authenticate_delivery(
        self, endpoint_id: str, request: WebhookIngressRequest
    ):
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


class _FakeUpdates:
    async def summary(self, context, surface_kind):
        del context
        return Success(
            ProductUpdateSummary(
                current_product_version="1.0.0",
                current_backend_version="1.0.0",
                latest_product_version=None,
                status="up-to-date",
                detail=surface_kind.value,
                guided_upgrade=GuidedUpgradePlan(
                    title="Upgrade",
                    summary="Use the documented path.",
                    steps=("Upgrade.",),
                    primary_command=None,
                    primary_url=None,
                ),
            )
        )


class _Services:
    def __init__(self) -> None:
        self.runtime = object()
        self.webhooks = _FakeWebhooks()
        self.updates = _FakeUpdates()


def _app(services: _Services) -> FastAPI:
    app = FastAPI()
    app.include_router(ui_router)
    app.include_router(ingress_router)
    app.include_router(dashboard_assets_router)
    app.include_router(host_root_router)
    app.dependency_overrides[get_application_services] = lambda: services
    app.dependency_overrides[get_webhook_authenticator] = (
        lambda: _FakeWebhookAuthenticator()
    )
    return app


@asynccontextmanager
async def _asset_lifespan(_app: Starlette) -> AsyncIterator[None]:
    yield


def _dashboard_app(dashboard_assets_dir: Path) -> FastAPI:
    transport_authority = _TransportAuthority()
    app = create_app(
        lifespan_context=_asset_lifespan, authority_reader=transport_authority
    )
    (dashboard_assets_dir / "contract-identity").write_text(
        app.state.dashboard_contract_identity, encoding="utf-8"
    )
    setattr(
        app.state,
        SERVER_STATE_KEY,
        HostServerState(
            services=MagicMock(),
            webhook_authenticator=MagicMock(),
            dashboard_url=None,
            dashboard_assets_dir=dashboard_assets_dir,
            transport_authority=transport_authority,
        ),
    )
    return app


def test_dashboard_ui_returns_built_index(tmp_path: Path) -> None:
    index_html = "<!doctype html><title>Perdura Dashboard</title>"
    (tmp_path / "index.html").write_text(index_html, encoding="utf-8")

    with TestClient(_dashboard_app(tmp_path)) as client:
        response = client.get("/dashboard/ui")

    assert response.status_code == 200
    assert response.text == index_html
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store, must-revalidate"


def test_dashboard_ui_with_query_returns_built_index(tmp_path: Path) -> None:
    index_html = "<!doctype html><title>Perdura Dashboard</title>"
    (tmp_path / "index.html").write_text(index_html, encoding="utf-8")

    with TestClient(_dashboard_app(tmp_path)) as client:
        response = client.get("/dashboard/ui?view=settings")

    assert response.status_code == 200
    assert response.text == index_html


def test_same_origin_browser_loads_dashboard_shell_theme_and_every_asset(
    tmp_path: Path,
) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    index_html = """<!doctype html>
<script type="module" src="/dashboard/app/assets/app.js"></script>
<link rel="stylesheet" href="/dashboard/app/assets/app.css">
"""
    (tmp_path / "index.html").write_text(index_html, encoding="utf-8")
    (tmp_path / "theme.css").write_text(":root {}", encoding="utf-8")
    (assets_dir / "app.js").write_text("export {};", encoding="utf-8")
    (assets_dir / "app.css").write_text("body {}", encoding="utf-8")
    for asset_name in ("app.js", "app.css"):
        (assets_dir / f"{asset_name}.gz").write_bytes(
            gzip.compress((assets_dir / asset_name).read_bytes())
        )
    headers = {
        "Accept-Encoding": "gzip",
        "Origin": "http://testserver",
        "X-Request-ID": "request-dashboard-assets",
    }

    with TestClient(_dashboard_app(tmp_path)) as client:
        shell_response = client.get("/dashboard/ui", headers=headers)
        asset_urls = re.findall(r'(?:src|href)="([^"]+)"', shell_response.text)
        asset_responses = [client.get(url, headers=headers) for url in asset_urls]
        theme_response = client.get("/dashboard/theme.css", headers=headers)

    assert shell_response.status_code == 200
    assert shell_response.headers["access-control-allow-origin"] == headers["Origin"]
    assert asset_urls == [
        "/dashboard/app/assets/app.js",
        "/dashboard/app/assets/app.css",
    ]
    assert [response.status_code for response in asset_responses] == [200, 200]
    assert [response.headers["content-encoding"] for response in asset_responses] == [
        "gzip",
        "gzip",
    ]
    assert [response.text for response in asset_responses] == ["export {};", "body {}"]
    assert all(
        response.headers["access-control-allow-origin"] == headers["Origin"]
        for response in asset_responses
    )
    assert theme_response.status_code == 200
    assert theme_response.headers["access-control-allow-origin"] == headers["Origin"]


def test_root_redirects_to_dashboard_ui(tmp_path: Path) -> None:
    with TestClient(_dashboard_app(tmp_path)) as client:
        response = client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/dashboard/ui"


def test_unknown_dashboard_path_is_not_claimed(tmp_path: Path) -> None:
    with TestClient(_dashboard_app(tmp_path)) as client:
        response = client.get(
            "/dashboard/unknown",
            headers={
                "Origin": "http://testserver",
                "X-Request-ID": "request-dashboard-unknown",
            },
        )

    assert response.status_code == 404


def test_webhook_and_update_routes_call_only_the_injected_application_services() -> (
    None
):
    services = _Services()
    headers = {"X-Request-ID": "request-core", "content-type": "application/json"}
    with TestClient(_app(services)) as client:
        summary = client.get(
            "/ui-api/v1/product/update-summary",
            params={"surface_kind": "web-browser"},
            headers=headers,
        )
        assert summary.json()["detail"] == "web-browser"
        assert (
            client.get(
                "/ingress/v1/webhooks/endpoint-1",
                params={"validationToken": "token-1"},
                headers=headers,
            ).text
            == "token-1"
        )
        assert (
            client.post(
                "/ingress/v1/webhooks/endpoint-1",
                json={"ok": True},
                headers=headers,
            ).text
            == "ok"
        )
    assert [name for name, _ in services.webhooks.calls] == ["ingest"]
