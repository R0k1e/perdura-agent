"""Switching the default model in Settings updates its account usage card in place."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import scripted_inference
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.plugins.builtin.claude_code_provider.credentials import (
    CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR,
)
from pydantic import BaseModel, ConfigDict

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


class _CardView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    supported: bool
    plan: str | None


class _SwitchObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    saved_status: int
    before: _CardView
    after: _CardView
    navigated: bool
    default_models: tuple[str | None, ...]


@pytest.mark.parametrize("locale", ["en-US", "zh-CN"])
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in defaultModelSwitchFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def test_the_usage_card_follows_a_default_switch_without_navigation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
) -> None:
    # The subscription model reads its credentials from a file that does not
    # exist, so its usage is the provider's own refusal and never a network call.
    monkeypatch.delenv(CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, raising=False)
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
                        headers={"Idempotency-Key": "default-switch-setup"},
                        json={
                            "models": {
                                "default_model_id": "api-model",
                                "models": [
                                    {
                                        "model_id": "api-model",
                                        "model_name": "api-model",
                                        "protocol": "openai",
                                        "api_base": f"http://127.0.0.1:{inference.port}/v1",
                                        "api_key": "local-test-key",  # pragma: allowlist secret
                                    },
                                    {
                                        "model_id": "subscription-model",
                                        "model_name": "claude-sonnet-4-5",
                                        "protocol": "claude-code",
                                        "args": {
                                            "auth_file": str(
                                                tmp_path / "absent-auth.json"
                                            )
                                        },
                                    },
                                ],
                            }
                        },
                    )
                    assert setup.status_code == 200, setup.text
                    completed = await raw.post(
                        "/ui-api/v1/setup/complete",
                        headers={"Idempotency-Key": "default-switch-complete"},
                    )
                    assert completed.status_code == 200, completed.text

                    browser = await anyio.run_process(
                        [
                            node_executable(),
                            "apps/dashboard-web/tests/integration/defaultModelSwitchFlow.mjs",
                            base_url,
                            "subscription-model",
                            locale,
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
                    observation = _SwitchObservation.model_validate_json(browser.stdout)
                    assert observation.saved_status == 200
                    assert observation.navigated is False
                    assert observation.default_models == ("subscription-model",)
                    assert observation.before == _CardView(supported=False, plan=None)
                    assert observation.after == _CardView(
                        supported=True, plan="claude-code"
                    )
