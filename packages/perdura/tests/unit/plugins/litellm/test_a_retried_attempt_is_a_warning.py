"""A provider request logs warnings only; whether its failure is an error is its caller's.

Each case drives the real LiteLLM adapter, behind the shared retry wrapper,
into a local server that answers from a script of HTTP statuses, and reads the
level of every log record the request produced: those of the retry wrapper and
the adapter, not whatever else the test process logs meanwhile.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import anyio
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.execution.profile_config import ModelConfig, RetryConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.primitive.identities import SecretName
from perdura.primitive.secrets import EnvRef
from returns.result import Success

_MODEL_ID = "configured-model"
# The packages whose records a provider request produces.
_REQUEST_LOGGERS = (
    RetryWrappedLLMService.__module__.rpartition(".")[0],
    LiteLLMService.__module__.rpartition(".")[0],
)
_KEY_NAME = "LOCAL_RETRY_LOGGING_KEY"
_COMPLETION: dict[str, object] = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "gpt-4o",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "ok"},
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


@contextmanager
def _scripted_provider(statuses: list[int]) -> Iterator[str]:
    """A Chat Completions origin answering each request with the next status."""

    script = list(statuses)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status = script.pop(0)
            body = (
                _COMPLETION
                if status == 200
                else {"error": {"message": "stub is down", "type": "server_error"}}
            )
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _retrying_service(api_base: str, *, max_attempts: int) -> RetryWrappedLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=_MODEL_ID,
        models={
            _MODEL_ID: ModelConfig(
                model_name="gpt-4o",
                provider="openai",
                stream=False,
                api_base=api_base,
                api_key=EnvRef(env_name=SecretName(_KEY_NAME)),
            )
        },
    )
    adapter = LiteLLMService(
        project_provider_config(config, {_KEY_NAME: "local-endpoint"}), _MODEL_ID
    )
    return RetryWrappedLLMService(
        adapter,
        RetryConfig(
            max_attempts=max_attempts, wait_min=0.0, wait_max=0.0, wait_multiplier=0.0
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "succeeds", "warnings", "errors"),
    [
        # Retried once, then answered: no error at all.
        ([503, 200], True, 1, 0),
        # Retried once, then failed for good: the retry and the final failure
        # are warnings; a Run the failure ends logs that Run's failure.
        ([503, 503], False, 2, 0),
    ],
)
async def test_each_failed_attempt_is_one_warning_and_no_error(
    statuses: list[int], succeeds: bool, warnings: int, errors: int
) -> None:
    levels: list[str] = []
    sink = logger.add(
        lambda message: levels.append(message.record["level"].name),
        level="DEBUG",
        filter=lambda record: (
            record["name"] is not None and record["name"].startswith(_REQUEST_LOGGERS)
        ),
    )
    try:
        with _scripted_provider(statuses) as api_base:
            service = _retrying_service(api_base, max_attempts=len(statuses))
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                result = await service.complete(
                    [{"role": "user", "content": "hello"}],
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                    model_name=_MODEL_ID,
                )
    finally:
        logger.remove(sink)

    assert isinstance(result, Success) is succeeds
    assert levels.count("WARNING") == warnings
    assert levels.count("ERROR") == errors
    assert "CRITICAL" not in levels
