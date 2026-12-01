from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.sdk import Client, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.contract_family("public.api")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    ["/api/v1/filesystem/directories", "/ui-api/v1/workspaces"],
)
async def test_anonymous_loopback_api_requires_instance_token(
    tmp_path: Path, path: str
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test", transport=httpx.ASGITransport(app=app)
        ) as client:
            response = await client.get(path)
            refused_host_operations: list[httpx.Response] = []
            if path.startswith("/api/v1/"):
                for authorization in ({}, {"Authorization": "Bearer wrong"}):
                    headers = {
                        "Idempotency-Key": "refused-host-operation",
                        **authorization,
                    }
                    refused_host_operations.append(
                        await client.post(
                            "/api/v1/runs",
                            headers=headers,
                            json={
                                "task": "must not admit a Run",
                                "spec": {
                                    "model_id": "unconfigured-model",
                                    "mcp_servers": [
                                        {
                                            "name": "untrusted",
                                            "command": "perdura-test-mcp-must-not-start",
                                        }
                                    ],
                                    "plugins": [str(tmp_path / "untrusted-plugin")],
                                    "mounts": [
                                        {
                                            "name": "host-files",
                                            "source": str(tmp_path),
                                            "purpose": "auxiliary",
                                            "access": "read_write",
                                        }
                                    ],
                                },
                            },
                        )
                    )
                    refused_host_operations.append(
                        await client.put(
                            "/api/v1/contexts/missing/mounts/x",
                            headers=headers,
                            json={
                                "source": str(tmp_path),
                                "purpose": "auxiliary",
                                "access": "read_write",
                                "expected_revision": 0,
                            },
                        )
                    )

    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "unauthenticated"
    assert all(item.status_code == 401 for item in refused_host_operations)
    assert all(
        item.json()["detail"]["code"] == "unauthenticated"
        for item in refused_host_operations
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    ["/api/v1/filesystem/directories", "/ui-api/v1/workspaces"],
)
async def test_live_host_refuses_wrong_and_rotated_tokens(
    tmp_path: Path, path: str
) -> None:
    root = tmp_path / "instance"
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app):
        authority = InstanceApiToken(root)
        previous = authority.read()
        async with httpx.AsyncClient(
            base_url="http://perdura.test", transport=httpx.ASGITransport(app=app)
        ) as client:
            wrong = await client.get(path, headers={"Authorization": "Bearer wrong"})
            accepted = await client.get(
                path, headers={"Authorization": f"Bearer {previous}"}
            )
            refused_rotation = await client.post("/api/v1/auth/token:rotate")
            unidentified_rotation = await client.post(
                "/api/v1/auth/token:rotate",
                headers={"Authorization": f"Bearer {previous}"},
            )
            async with Client.connect(
                "http://perdura.test",
                token=previous,
                transport=httpx.ASGITransport(app=app),
            ) as sdk:
                rotation = await sdk.rotate_api_token(
                    idempotency_key=IdempotencyKey("rotate")
                )
            replacement = authority.read()
            stale = await client.get(
                path, headers={"Authorization": f"Bearer {previous}"}
            )
            renewed = await client.get(
                path,
                headers={"Authorization": f"Bearer {replacement}"},
            )
            shell = await client.get("/dashboard/ui")

    assert wrong.status_code == stale.status_code == 401
    assert refused_rotation.status_code == 401
    assert unidentified_rotation.status_code == 400
    assert rotation == Success(None)
    assert accepted.status_code == renewed.status_code == 200
    assert shell.status_code == 200
    for response in (wrong, accepted, stale, renewed, shell):
        assert previous not in response.text
        assert replacement not in response.text


@pytest.mark.anyio
async def test_running_host_uses_its_admitted_credential_until_rotation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app):
        authority = InstanceApiToken(root)
        admitted = authority.read()
        unadmitted = authority.rotate()
        async with httpx.AsyncClient(
            base_url="http://perdura.test", transport=httpx.ASGITransport(app=app)
        ) as client:
            admitted_response = await client.get(
                "/api/v1/filesystem/directories",
                headers={"Authorization": f"Bearer {admitted}"},
            )
            unadmitted_response = await client.get(
                "/api/v1/filesystem/directories",
                headers={"Authorization": f"Bearer {unadmitted}"},
            )

    assert admitted_response.status_code == 200
    assert unadmitted_response.status_code == 401
