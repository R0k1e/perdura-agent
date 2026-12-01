"""The model test fails exactly when a Step's request would be refused.

A Step sends the ``execute_python`` tool and its tool-choice policy. An
endpoint that refuses any request carrying a tool answers a plain chat
request, so a test that sent no tool would report a working model while every
Step failed. Both the Settings model test and the setup completion check go
through the public Host boundary against such an endpoint.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from helpers.anthropic_messages_endpoint import (
    AnthropicModel,
    messages_refusal,
    messages_reply,
    route_messages_to,
)
from helpers.http_sdk_lane_app import headers, open_shared_lane_host
from helpers.queued_inference import write_scripted_models

pytestmark = pytest.mark.contract_family("runtime.provider")

_TOOL_REFUSAL = "tools are not supported for this model."
_CLAUDE_CODE_TOKEN = "model-test-token"  # pragma: allowlist secret


class _ToolRefusingEndpoint:
    """Refuses every Messages request that carries a tool; answers the rest."""

    def __init__(self) -> None:
        self.requests = 0

    def answer(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.requests += 1
        if payload.get("tools"):
            return messages_refusal(request, _TOOL_REFUSAL)
        return messages_reply(request, payload, sequence=self.requests, text="ok")


@pytest.mark.asyncio(loop_scope="session")
async def test_the_model_test_fails_where_a_step_request_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_CODE_TOKEN)
    endpoint = _ToolRefusingEndpoint()
    route_messages_to(endpoint.answer, monkeypatch)
    async with open_shared_lane_host(tmp_path / "instance") as isolated:
        response = await isolated.http.post(
            "/ui-api/v1/setup/provider/test",
            json={
                "model_entry": {
                    "model_id": "claude-step",
                    "model_name": "claude-opus-5-5",
                    "protocol": "claude-code",
                    "api_key_ref": "",
                }
            },
            headers=headers("model-test-step-shape", "model-test-step-shape-key"),
        )
    assert response.status_code == 200, response.text
    outcome = response.json()
    assert outcome["ok"] is False, outcome
    assert outcome["error_code"] == "invalid_configuration", outcome
    assert _TOOL_REFUSAL in outcome["message"]
    assert _CLAUDE_CODE_TOKEN not in outcome["message"]
    assert endpoint.requests > 0


@pytest.mark.asyncio(loop_scope="session")
async def test_the_model_test_passes_where_a_step_request_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_CODE_TOKEN)
    answered = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal answered
        answered += 1
        payload = json.loads(request.content)
        return messages_reply(request, payload, sequence=answered, code='return "ok"')

    route_messages_to(answer, monkeypatch)
    async with open_shared_lane_host(tmp_path / "instance") as isolated:
        response = await isolated.http.post(
            "/ui-api/v1/setup/provider/test",
            json={
                "model_entry": {
                    "model_id": "claude-step",
                    "model_name": "claude-opus-5-5",
                    "protocol": "claude-code",
                    "api_key_ref": "",
                }
            },
            headers=headers("model-test-step-answered", "model-test-step-answered-key"),
        )
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True, response.json()
    assert answered == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_setup_does_not_complete_where_a_step_request_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_CODE_TOKEN)
    await write_scripted_models(
        store_root,
        0,
        (AnthropicModel(protocol="claude-code", model_name="claude-opus-5-5"),),
    )
    endpoint = _ToolRefusingEndpoint()
    route_messages_to(endpoint.answer, monkeypatch)
    async with open_shared_lane_host(store_root) as isolated:
        completion = await isolated.http.post(
            "/ui-api/v1/setup/complete",
            headers=headers("setup-step-shape", "setup-step-shape-key"),
        )
    assert completion.status_code == 200, completion.text
    assert completion.json()["completed"] is False, completion.json()
    assert _TOOL_REFUSAL in completion.json()["message"]
    assert endpoint.requests > 0


@pytest.mark.asyncio(loop_scope="session")
async def test_a_connect_refused_by_its_model_test_saves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_CODE_TOKEN)
    endpoint = _ToolRefusingEndpoint()
    route_messages_to(endpoint.answer, monkeypatch)
    async with open_shared_lane_host(tmp_path / "instance") as isolated:
        completion = await isolated.http.post(
            "/ui-api/v1/setup/complete",
            json={
                "models": {
                    "default_model_id": "claude-step",
                    "models": [
                        {
                            "model_id": "claude-step",
                            "model_name": "claude-opus-5-5",
                            "protocol": "claude-code",
                            "api_key_ref": "",
                        }
                    ],
                }
            },
            headers=headers("setup-connect-refused", "setup-connect-refused-key"),
        )
        config = await isolated.http.get("/ui-api/v1/setup/config")
        status = await isolated.http.get("/ui-api/v1/setup/status")
    assert completion.status_code == 200, completion.text
    outcome = completion.json()
    assert outcome["completed"] is False, outcome
    assert outcome["model_test"]["ok"] is False
    assert outcome["model_test"]["error_code"] == "invalid_configuration"
    assert endpoint.requests == 1
    assert config.json() == {"models": None}
    assert status.json()["phase"] != "complete"
