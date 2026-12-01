"""The outgoing provider body keeps a configured reasoning effort.

Each case drives a public completion into a local server and reads the JSON
that server received. Responses carries effort inside ``reasoning`` with
``context``. Chat Completions carries it as ``reasoning_effort``. Codex
carries both fields on ``reasoning``.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import anyio
from helpers.config_service import build_test_runtime_config
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.provider import ReasoningEffort
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import (
    OPENAI_CODEX_PROVIDER,
)
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexSubscriptionService,
    HttpxCodexResponsesClient,
)
from perdura.primitive.identities import SecretName
from perdura.primitive.secrets import EnvRef

_MODEL_ID = "configured-model"
_API_MODEL = "gpt-5.1"
_KEY_NAME = "LOCAL_REASONING_EFFORT_KEY"
_CHAT_BODY: dict[str, object] = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": _API_MODEL,
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "ok"},
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
_RESPONSES_BODY: dict[str, object] = {
    "id": "resp_1",
    "object": "response",
    "created_at": 0,
    "status": "completed",
    "model": _API_MODEL,
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
        }
    ],
    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
}


class _RecordingOrigin:
    """Local provider that records each POST body and answers in its shape."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.bodies: list[dict[str, object]] = []
        paths = self.paths
        bodies = self.bodies

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw)
                paths.append(self.path)
                bodies.append(body)
                if self.path.endswith("/chat/completions"):
                    self._json(_CHAT_BODY)
                    return
                if body.get("stream") is True:
                    self._events()
                    return
                self._json(_RESPONSES_BODY)

            def _json(self, payload: dict[str, object]) -> None:
                encoded = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def _events(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                event = {"type": "response.completed", "response": _RESPONSES_BODY}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> _RecordingOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _litellm_service(
    *,
    provider: str,
    api_base: str,
    reasoning_effort: ReasoningEffort | None = None,
    args: dict[str, object] | None = None,
) -> LiteLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=_MODEL_ID,
        models={
            _MODEL_ID: ModelConfig(
                model_name=_API_MODEL,
                provider=provider,
                stream=False,
                reasoning_effort=reasoning_effort,
                args=args or {},
                api_base=api_base,
                api_key=EnvRef(env_name=SecretName(_KEY_NAME)),
            )
        },
    )
    return LiteLLMService(
        project_provider_config(config, {_KEY_NAME: "local-endpoint"}),
        _MODEL_ID,
    )


async def _complete_litellm(service: LiteLLMService) -> dict[str, object]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        result = await service.complete(
            [{"role": "user", "content": "hello"}],
            deadline=create_local_deadline(60.0),
            stream_idle_timeout_seconds=15.0,
            model_name=_MODEL_ID,
        )
    assert result.unwrap().content == "ok"
    return {}


class _CodexToken:
    def resolve_credentials(self, model_config: object) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token="local-endpoint", account_id=None)


async def test_responses_body_carries_configured_effort_with_current_turn() -> None:
    with _RecordingOrigin() as origin:
        service = _litellm_service(
            provider="responses",
            api_base=f"{origin.origin}/v1",
            reasoning_effort=ReasoningEffort.LOW,
        )
        await _complete_litellm(service)
        body = origin.bodies[0]
        path = origin.paths[0]

    assert path.endswith("/responses")
    assert body["reasoning"] == {"effort": "low", "context": "current_turn"}
    assert "reasoning_effort" not in body


async def test_responses_body_without_effort_sends_only_current_turn() -> None:
    with _RecordingOrigin() as origin:
        service = _litellm_service(
            provider="responses",
            api_base=f"{origin.origin}/v1",
        )
        await _complete_litellm(service)
        body = origin.bodies[0]

    assert body["reasoning"] == {"context": "current_turn"}
    assert "reasoning_effort" not in body


async def test_responses_body_keeps_an_explicit_reasoning_effort() -> None:
    """Model args already naming reasoning.effort win over the configured default."""

    with _RecordingOrigin() as origin:
        service = _litellm_service(
            provider="responses",
            api_base=f"{origin.origin}/v1",
            reasoning_effort=ReasoningEffort.LOW,
            args={"reasoning": {"effort": "high", "summary": "auto"}},
        )
        await _complete_litellm(service)
        body = origin.bodies[0]

    assert body["reasoning"] == {
        "effort": "high",
        "summary": "auto",
        "context": "current_turn",
    }
    assert "reasoning_effort" not in body


async def test_chat_body_carries_effort_as_reasoning_effort() -> None:
    with _RecordingOrigin() as origin:
        service = _litellm_service(
            provider="openai",
            api_base=f"{origin.origin}/v1",
            reasoning_effort=ReasoningEffort.LOW,
        )
        await _complete_litellm(service)
        body = origin.bodies[0]
        path = origin.paths[0]

    assert path.endswith("/chat/completions")
    assert body["reasoning_effort"] == "low"


async def test_codex_body_carries_effort_and_current_turn() -> None:
    with _RecordingOrigin() as origin:
        config = ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id=_MODEL_ID,
            models={
                _MODEL_ID: ModelConfig(
                    model_name=_API_MODEL,
                    provider=OPENAI_CODEX_PROVIDER,
                    stream=True,
                    reasoning_effort=ReasoningEffort.LOW,
                    api_base=origin.origin,
                )
            },
        )
        service = CodexSubscriptionService(
            project_provider_config(config, {}),
            _MODEL_ID,
            HttpxCodexResponsesClient(host_configured_egress),
            _CodexToken(),
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            result = await service.complete(
                [{"role": "user", "content": "hello"}],
                deadline=create_local_deadline(60.0),
                stream_idle_timeout_seconds=15.0,
                model_name=_MODEL_ID,
            )
        body = origin.bodies[0]

    assert result.unwrap().content == "ok"
    assert body["reasoning"] == {"effort": "low", "context": "current_turn"}
