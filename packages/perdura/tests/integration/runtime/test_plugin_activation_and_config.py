"""Dashboard activation uses the admitted Instance package and exact version."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.app.plugin_host.activation import PluginActivationRuntimeContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.primitive.object_identity import ObjectKind, is_short_object_id

pytestmark = pytest.mark.contract_family("runtime.plugins")


def _write_plugin_source(root: Path, *, name: str, version: str) -> Path:
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "version": version,
                "description": f"{name} {version}",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    entrypoint = root / "dev.perdura"
    entrypoint.mkdir()
    (entrypoint / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    return root


def _admit(client: TestClient, root: Path, *, key: str) -> None:
    package = build_canonical_plugin_package(root)
    response = client.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("package.zip", package.content, "application/zip")},
        headers={"Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text


def test_activation_changes_only_the_selected_scope_and_returns_canonical_shape(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    source = _write_plugin_source(
        tmp_path / "sources" / "weather",
        name="weather",
        version="1.0.0",
    )

    with open_test_http_sync_client(app) as client:
        _admit(client, source, key="admit-weather-1")
        before = client.get("/ui-api/v1/plugins/catalog").json()
        before_bindings = {
            binding["name"] for binding in before["bindings"]["instance"]
        }

        response = client.post(
            "/ui-api/v1/plugins/weather/1.0.0/activate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "activate-weather-1"},
        )

        assert response.status_code == 200, response.text
        result = response.json()
        assert result == {
            "name": "weather",
            "version": "1.0.0",
            "scope": "instance",
            "status": "active",
            "activation_message_id": result["activation_message_id"],
        }
        assert is_short_object_id(result["activation_message_id"], ObjectKind.MESSAGE)

        after = client.get("/ui-api/v1/plugins/catalog").json()
        after_bindings = after["bindings"]["instance"]
        assert {binding["name"] for binding in after_bindings} == (
            before_bindings | {"weather"}
        )
        weather_bindings = [
            binding for binding in after_bindings if binding["name"] == "weather"
        ]
        assert len(weather_bindings) == 1
        assert weather_bindings[0]["version"] == "1.0.0"


def test_activation_binds_the_requested_exact_version_not_an_implicit_latest(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    source_root = tmp_path / "sources"

    with open_test_http_sync_client(app) as client:
        for version in ("1.0.0", "2.0.0"):
            source = _write_plugin_source(
                source_root / version,
                name="weather",
                version=version,
            )
            _admit(client, source, key=f"admit-weather-{version}")

        response = client.post(
            "/ui-api/v1/plugins/weather/1.0.0/activate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "activate-weather-explicit-1"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["version"] == "1.0.0"

        catalog = client.get("/ui-api/v1/plugins/catalog").json()
        weather = next(
            package for package in catalog["packages"] if package["name"] == "weather"
        )
        assert weather["latest_version"] == "2.0.0"
        assert tuple(version["version"] for version in weather["versions"]) == (
            "2.0.0",
            "1.0.0",
        )
        active = [
            binding
            for binding in catalog["bindings"]["instance"]
            if binding["name"] == "weather"
        ]
        assert len(active) == 1
        assert active[0]["version"] == "1.0.0"
        selected_package = next(
            version for version in weather["versions"] if version["version"] == "1.0.0"
        )
        assert active[0]["content_digest"] == selected_package["content_digest"]


@pytest.mark.parametrize("message", ["", " \t\n"])
def test_an_activation_exception_without_text_retains_a_nonempty_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    app = create_test_http_app(tmp_path / "instance")
    source = _write_plugin_source(
        tmp_path / "sources" / "weather", name="weather", version="1.0.0"
    )
    activate_owner = PluginRegistry.activate_owner

    def fail_activation(context: PluginActivationRuntimeContext) -> None:
        del context
        raise RuntimeError(message)

    async def activate_with_callback(
        registry: PluginRegistry, owner: str, context: PluginActivationRuntimeContext
    ) -> None:
        if context.name == "weather":
            registry.register_activation_callback(fail_activation, owner=owner)
        await activate_owner(registry, owner, context)

    monkeypatch.setattr(PluginRegistry, "activate_owner", activate_with_callback)
    with open_test_http_sync_client(app) as client:
        _admit(client, source, key="admit-failing-weather")
        response = client.post(
            "/ui-api/v1/plugins/weather/1.0.0/activate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "activate-failing-weather"},
        )
        assert response.is_error, response.text
        catalog = client.get("/ui-api/v1/plugins/catalog").json()
        binding = next(
            item
            for item in catalog["bindings"]["instance"]
            if item["name"] == "weather"
        )
        assert binding["load_state"] == "failed"
        diagnostic = binding["load_diagnostic"]
        assert diagnostic["agent_sentence"].strip()
        assert diagnostic["developer"]["summary"].strip()
