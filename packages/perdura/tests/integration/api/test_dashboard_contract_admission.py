from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app
from helpers.served_http_app import serve_http_app
from perdura.api.http.transport_authority import SERVER_STATE_KEY
from perdura.infra.persistence.security.api_token import InstanceApiToken

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


async def test_resident_host_refuses_replaced_dashboard_contract(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    assets = tmp_path / "dashboard"
    assets.mkdir()
    (assets / "index.html").write_text(
        "<!doctype html><title>Rebuilt Dashboard</title>"
    )
    (assets / "contract-identity").write_text(app.state.dashboard_contract_identity)
    async with app.router.lifespan_context(app):
        state = getattr(app.state, SERVER_STATE_KEY)
        setattr(
            app.state, SERVER_STATE_KEY, replace(state, dashboard_assets_dir=assets)
        )
        async with (
            serve_http_app(app) as origin,
            httpx.AsyncClient(base_url=origin) as browser,
        ):
            assert (await browser.get("/dashboard/ui")).status_code == 200
            (assets / "contract-identity").write_text("f" * 64)
            response = await browser.get("/dashboard/ui")
            assert response.status_code == 503
            assert response.headers["content-type"].startswith("text/html")
            assert response.headers["cache-control"].startswith("no-store")
            assert (await browser.get("/health")).status_code == 200


async def test_authenticated_contract_refusal_precedes_concurrent_mutation_dispatch(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    dispatched: list[str] = []

    @app.post("/ui-api/v1/contract-admission-probe")
    async def mutate() -> dict[str, bool]:
        dispatched.append("mutation")
        return {"completed": True}

    async with app.router.lifespan_context(app):
        async with (
            serve_http_app(app) as origin,
            httpx.AsyncClient(base_url=origin) as client,
        ):
            mismatch = {"X-Perdura-Dashboard-Contract": "f" * 64}
            unauthenticated = await client.post(
                "/ui-api/v1/contract-admission-probe", headers=mismatch
            )
            assert unauthenticated.status_code == 401
            bearer = {
                "Authorization": f"Bearer {InstanceApiToken(tmp_path / 'instance').read()}"
            }
            schema = await client.get("/ui-api/v1/openapi.json", headers=bearer)
            assert schema.status_code == 200
            identity = schema.headers["X-Perdura-Dashboard-Contract"]
            session = await client.get("/ui-api/v1/auth/session", headers=bearer)
            assert session.status_code == 204
            assert session.content == b""
            assert session.headers["X-Perdura-Dashboard-Contract"] == identity
            refused = await asyncio.gather(
                *[
                    client.post(
                        "/ui-api/v1/contract-admission-probe",
                        headers={**bearer, **mismatch},
                    )
                    for _ in range(12)
                ]
            )
            assert {response.status_code for response in refused} == {503}
            assert {response.json()["detail"]["code"] for response in refused} == {
                "unavailable"
            }
            assert dispatched == []
            accepted = await client.post(
                "/ui-api/v1/contract-admission-probe",
                headers={**bearer, "X-Perdura-Dashboard-Contract": identity},
            )
            assert accepted.json() == {"completed": True}
            assert dispatched == ["mutation"]
