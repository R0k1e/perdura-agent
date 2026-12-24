"""Receipts lists a request Perdura answered itself, in a real browser on a real Host."""

from __future__ import annotations

import time
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.sdk import Client
from pydantic import BaseModel, ConfigDict

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_REQUEST = "Write one line into note.txt."
_TURNS = (
    "Setup verification succeeded.",
    execute_python_turn(
        "Write the note.",
        "from pathlib import Path\n"
        "(Path(me.workspace) / 'note.txt').write_text('One line.')",
    ),
    execute_python_turn("Report that it is done.", return_expression()),
)


class _Opened(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    chat_shown: bool
    shows_request: bool


class _Receipts(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    groups: tuple[str, ...]
    listed: int
    empty_shown: bool
    opened: _Opened | None


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Run the checked-in receiptsListPersonalWorkFlow.mjs browser observation with prepared Node, Playwright and Chromium against the scratch test server; the runner and authentication helper issue browser/API operations, not package installation.",
)
async def _browser(token: str, base_url: str, locale: str) -> _Receipts:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/receiptsListPersonalWorkFlow.mjs",
            base_url,
            locale,
            _REQUEST,
        ],
        env={
            **subprocess_environment(also_forwarding={"PERDURA_BROWSER_CAPTURE_DIR"}),
            "PERDURA_TEST_API_TOKEN": token,
        },
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8")[-4000:]
    return _Receipts.model_validate_json(completed.stdout)


@pytest.mark.parametrize("locale", ["en-US", "zh-CN"])
async def test_receipts_lists_a_request_perdura_answered_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, _TURNS) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with serve_http_app(app) as base_url:
                token = http_app_token(app)
                async with (
                    served_app_client(base_url, token=token) as raw,
                    Client.connect(base_url, token=token) as sdk,
                ):
                    setup = await raw.post(
                        "/ui-api/v1/setup/config",
                        headers={"Idempotency-Key": "receipts-personal-setup"},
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
                        headers={"Idempotency-Key": "receipts-personal-complete"},
                    )
                    assert completed.status_code == 200, completed.text

                    host = LaneHost(
                        app=app,
                        http=raw,
                        sdk=sdk,
                        store_root=store_root,
                        base_url=base_url,
                    )
                    personal = await personal_context_id(host)
                    await converse(host, personal, _REQUEST)
                    period = await raw.get(
                        "/ui-api/v1/receipts/period",
                        params={"since": 0, "until": time.time() + 60},
                    )
                    assert period.status_code == 200, period.text
                    assert period.json()["code_run_count"] > 0

                    seen = await _browser(token, base_url, locale)

    # The figures count Perdura's own work, so the list shows it under one
    # group of its own, and its row opens the conversation that did it.
    assert seen.empty_shown is False
    assert len(seen.groups) == 1
    assert seen.listed == 1
    assert seen.opened == _Opened(chat_shown=True, shows_request=True)
