"""A held package admission leaves the live Host event loop responsive."""

from __future__ import annotations

import json
from pathlib import Path
from threading import Event, get_ident

import anyio
import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.plugin.package_archive import (
    CanonicalPluginArchiveAdapter,
    build_canonical_source_package,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]


@pytest.mark.parametrize("operation", ["admission", "activation"])
async def test_package_preparation_does_not_block_host_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    source = tmp_path / "source"
    (source / "dev.perdura").mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "loop-responsive",
                "version": "1.0.0",
                "description": "Held admission",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (source / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    pass\n", encoding="utf-8"
    )
    package = build_canonical_source_package(source)
    entered, release = Event(), Event()
    validate_source = CanonicalPluginArchiveAdapter.validate_source
    declaration_document = PluginPackageRootStore.declaration_document
    loop_thread = get_ident()

    def held(self, package, **admission):
        entered.set()
        assert get_ident() != loop_thread, "Admission ran on the Host event loop"
        if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("Host did not serve health while admission was held")
        return validate_source(self, package, **admission)

    def held_document(self, package, **admission):
        if package.manifest.name == "loop-responsive":
            entered.set()
            assert get_ident() != loop_thread, (
                "Declaration recovery ran on the Host event loop"
            )
            if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError(
                    "Host did not serve health while declaration recovery was held"
                )
        return declaration_document(self, package, **admission)

    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            if operation == "activation":
                installed = await client.post(
                    "/ui-api/v1/plugins/package",
                    files={
                        "file": (
                            "loop-responsive.zip",
                            package.content,
                            "application/zip",
                        )
                    },
                    headers={"Idempotency-Key": "loop-responsive-install"},
                )
                assert installed.status_code == 200, installed.text
                monkeypatch.setattr(
                    PluginPackageRootStore, "declaration_document", held_document
                )
            else:
                monkeypatch.setattr(
                    CanonicalPluginArchiveAdapter, "validate_source", held
                )
            admitted: list[httpx.Response] = []

            async def install() -> None:
                if operation == "activation":
                    admitted.append(
                        await client.post(
                            "/ui-api/v1/plugins/loop-responsive/1.0.0/activate",
                            params={"scope": "instance"},
                            headers={"Idempotency-Key": "loop-responsive-activation"},
                        )
                    )
                    return
                admitted.append(
                    await client.post(
                        "/ui-api/v1/plugins/package",
                        files={
                            "file": (
                                "loop-responsive.zip",
                                package.content,
                                "application/zip",
                            )
                        },
                        headers={"Idempotency-Key": "loop-responsive-admission"},
                    )
                )

            async def observe_health() -> None:
                if not await anyio.to_thread.run_sync(
                    entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                ):
                    raise TimeoutError(
                        "Admission did not reach its validation boundary"
                    )
                try:
                    response = await client.get("/health")
                    assert response.status_code == 200
                finally:
                    release.set()

            try:
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(install)
                    tasks.start_soon(observe_health)
            finally:
                release.set()
            assert admitted[0].status_code == 200, admitted[0].text
            assert admitted[0].json()["name"] == package.manifest.name
            if operation == "activation":
                assert admitted[0].json()["status"] == "active", admitted[0].text
