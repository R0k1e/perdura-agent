"""Real Host and browser regression for the Plugin catalog filter contract."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import scripted_inference
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from pydantic import BaseModel, ConfigDict

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_EXAMPLES_ROOT = Path(__file__).resolve().parents[5] / "examples" / "plugins"
_EXPECTED_STATUSES = ("all", "needs_attention", "disabled")
_GROUP_ORDER = ("tools", "model_services", "im", "skills", "interface", "other")


class _PluginCatalogObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    action_labels: tuple[str, ...]
    example_group: str
    filtered_names: tuple[str, ...]
    group_types: tuple[str, ...]
    header_action: str
    requested_paths: tuple[str, ...]
    status_option_values: tuple[str, ...]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in pluginCatalogFiltersFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def _browser_observation(
    base_url: str, *, token: str
) -> _PluginCatalogObservation:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/pluginCatalogFiltersFlow.mjs",
            base_url,
        ],
        env={**subprocess_environment(), "PERDURA_TEST_API_TOKEN": token},
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "test_dashboard_plugin_catalog_filters._browser_observation: "
            f"reason=browser runner exited with {completed.returncode}; "
            f"context=stderr={completed.stderr.decode('utf-8')[-4000:]!r}"
        )
    return _PluginCatalogObservation.model_validate_json(completed.stdout)


async def test_real_plugin_catalog_filters_and_actions_are_actionable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the public catalog upload, read, route, and rendered controls."""

    store_root = tmp_path / "instance"
    package = build_canonical_plugin_package(_EXAMPLES_ROOT / "example_config")
    async with scripted_inference(
        store_root,
        monkeypatch,
        ("Setup verification succeeded.",),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with serve_http_app(app) as base_url:
                async with served_app_client(
                    base_url, token=http_app_token(app)
                ) as raw:
                    setup = await raw.post(
                        "/ui-api/v1/setup/config",
                        headers={"Idempotency-Key": "plugin-catalog-filters-setup"},
                        json={
                            "models": {
                                "default_model_id": "fake-model",
                                "models": [
                                    {
                                        "model_id": "fake-model",
                                        "model_name": "fake-model",
                                        "protocol": "openai",
                                        "api_base": (
                                            f"http://127.0.0.1:{inference.port}/v1"
                                        ),
                                        "api_key": "local-test-key",  # pragma: allowlist secret
                                    }
                                ],
                            }
                        },
                    )
                    assert setup.status_code == 200, setup.text
                    completed = await raw.post(
                        "/ui-api/v1/setup/complete",
                        headers={"Idempotency-Key": "plugin-catalog-filters-complete"},
                    )
                    assert completed.status_code == 200, completed.text
                    assert completed.json()["completed"] is True

                    admitted = await raw.post(
                        "/ui-api/v1/plugins/package",
                        files={
                            "file": (
                                "example-config.zip",
                                package.content,
                                "application/zip",
                            )
                        },
                        headers={"Idempotency-Key": "plugin-catalog-filters-admission"},
                    )
                    assert admitted.status_code == 200, admitted.text
                    assert admitted.json()["name"] == "example-config"
                    assert admitted.json()["artifact_location"] == "catalog"

                    catalog = await raw.get("/ui-api/v1/plugins/catalog")
                    assert catalog.status_code == 200, catalog.text
                    families = catalog.json()["packages"]
                    example_family = next(
                        family
                        for family in families
                        if family["name"] == "example-config"
                    )
                    assert example_family["versions"][0]["surfaces"] == ["config"]

                observation = await _browser_observation(
                    base_url, token=http_app_token(app)
                )

    assert observation.status_option_values == _EXPECTED_STATUSES
    # The uploaded package declares only `config`, which reads as Other.
    assert observation.example_group == "other"
    assert observation.group_types == tuple(
        group for group in _GROUP_ORDER if group in observation.group_types
    )
    assert observation.filtered_names == ("example-config",)
    assert observation.header_action == "Browse plugins"
    assert observation.action_labels == ("Export", "Delete")
    assert any(
        path.endswith("/ui-api/v1/plugins/catalog")
        for path in observation.requested_paths
    )


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
