"""A rendered Context editor saves its own credentials and provider selection."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import scripted_inference
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from pydantic import BaseModel, ConfigDict

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


class _MutationObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    status: int
    expected_revision: int | None


class _ConfigurationAttempt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    expected_revision: int
    idempotency_key: str


class _EditorObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mutations: tuple[_MutationObservation, ...]
    configuration_attempts: tuple[_ConfigurationAttempt, ...]


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in contextWebSearchConfigurationFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def test_context_web_search_editor_binds_keys_and_saves_the_current_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, ("Setup verification succeeded.",)
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with serve_http_app(app) as base_url:
                token = http_app_token(app)
                async with served_app_client(base_url, token=token) as raw:
                    setup = await raw.post(
                        "/ui-api/v1/setup/config",
                        headers={"Idempotency-Key": "web-editor-setup"},
                        json={
                            "models": {
                                "default_model_id": "fake-model",
                                "models": [
                                    {
                                        "model_id": "fake-model",
                                        "model_name": "fake-model",
                                        "protocol": "openai",
                                        "api_base": f"http://127.0.0.1:{inference.port}/v1",
                                        "api_key": "local-test-key",  # pragma: allowlist secret
                                    }
                                ],
                            }
                        },
                    )
                    assert setup.status_code == 200, setup.text
                    completed = await raw.post(
                        "/ui-api/v1/setup/complete",
                        headers={"Idempotency-Key": "web-editor-complete"},
                    )
                    assert completed.status_code == 200, completed.text
                    personal = await raw.get("/ui-api/v1/personal-context")
                    assert personal.status_code == 200, personal.text
                    context_id = personal.json()["context_id"]
                    config_path = (
                        f"/ui-api/v1/contexts/{context_id}/plugins/tool-web/config"
                    )
                    settings = await raw.get(
                        f"/ui-api/v1/contexts/{context_id}/settings"
                    )
                    assert settings.status_code == 200, settings.text
                    initialized = await raw.patch(
                        config_path,
                        json={
                            "expected_revision": settings.json()["revision"],
                            "values": {"providers": []},
                            "removals": [],
                        },
                        headers={"Idempotency-Key": "web-editor-initial-route"},
                    )
                    assert initialized.status_code == 200, initialized.text
                    before = await raw.get(config_path)
                    assert before.status_code == 200, before.text
                    initial_revision = before.json()["revision"]
                    instance_before = await raw.get("/ui-api/v1/settings/instance")
                    assert instance_before.status_code == 200, instance_before.text

                    browser = await anyio.run_process(
                        [
                            node_executable(),
                            "apps/dashboard-web/tests/integration/contextWebSearchConfigurationFlow.mjs",
                            base_url,
                            context_id,
                        ],
                        env={
                            **subprocess_environment(
                                also_forwarding={"PERDURA_BROWSER_CAPTURE_DIR"}
                            ),
                            "PERDURA_TEST_API_TOKEN": token,
                        },
                        check=False,
                    )
                    assert browser.returncode == 0, browser.stderr.decode("utf-8")
                    observation = _EditorObservation.model_validate_json(browser.stdout)
                    assert [
                        mutation.model_dump() for mutation in observation.mutations
                    ] == [
                        {
                            "path": f"/ui-api/v1/contexts/{context_id}/secrets/JINA_API_KEY",
                            "status": 200,
                            "expected_revision": initial_revision,
                        },
                        {
                            "path": f"/ui-api/v1/contexts/{context_id}/secrets/TAVILY_API_KEY",
                            "status": 200,
                            "expected_revision": initial_revision + 1,
                        },
                        {
                            "path": config_path,
                            "status": 200,
                            "expected_revision": initial_revision + 2,
                        },
                    ]
                    assert len(observation.configuration_attempts) == 2
                    first_attempt, retry_attempt = observation.configuration_attempts
                    assert retry_attempt == first_attempt
                    assert first_attempt.expected_revision == initial_revision + 2
                    after = await raw.get(config_path)
                    assert after.status_code == 200, after.text
                    config = after.json()["config"]
                    assert config["local_values"] == {"providers": ["tavily"]}
                    assert config["values"]["configured_keys"] == [
                        "jina_api_key",
                        "tavily_api_key",
                    ]
                    assert config["values"]["ready_providers"] == ["jina", "tavily"]
                    instance_after = await raw.get("/ui-api/v1/settings/instance")
                    assert instance_after.status_code == 200, instance_after.text
                    instance_locators_before = next(
                        field["local_value"]
                        for field in instance_before.json()["fields"]
                        if field["key"] == "secrets.locators"
                    )
                    instance_locators_after = next(
                        field["local_value"]
                        for field in instance_after.json()["fields"]
                        if field["key"] == "secrets.locators"
                    )
                    assert instance_locators_after == instance_locators_before
