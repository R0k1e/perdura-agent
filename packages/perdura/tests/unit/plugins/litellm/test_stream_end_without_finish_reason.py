"""A chat stream that delivered content or tool calls and ended without a
finish_reason is a completed response; other stream failures stay failures."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers.config_service import build_test_runtime_config
from perdura.abi.plugin.provider_search import (
    ProviderSearchError,
    ProviderSearchRequest,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import (
    LiteLLMService,
    litellm_chat_completions_search,
)
from perdura.primitive.identities import SecretName
from perdura.primitive.secrets import EnvRef
from returns.result import Failure

_CONTENT = {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "hi"}}]}
_TOOL_START = {
    "choices": [
        {
            "index": 0,
            "delta": {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "execute_python", "arguments": ""},
                    }
                ],
            },
        }
    ]
}
_TOOL_ARGUMENTS = {
    "choices": [
        {
            "index": 0,
            "delta": {
                "tool_calls": [
                    {"index": 0, "function": {"arguments": '{"code": "return 1"}'}}
                ]
            },
        }
    ]
}
_TOOLS = [
    {
        "type": "function",
        "name": "execute_python",
        "description": "Run Python code.",
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
        },
    }
]


def _sse(*events: object) -> bytes:
    return "".join(
        f"data: {event if isinstance(event, str) else json.dumps(event)}\n\n"
        for event in events
    ).encode()


# Each route is one stream the stub serves; `cut` closes the connection before
# the declared body length has been sent.
_ROUTES: dict[str, tuple[bytes, bool]] = {
    "content-then-done": (_sse(_CONTENT, "[DONE]"), False),
    "content-then-close": (_sse(_CONTENT), False),
    "tool-call-then-done": (_sse(_TOOL_START, _TOOL_ARGUMENTS, "[DONE]"), False),
    "content-then-cut": (_sse(_CONTENT), True),
    "cut-before-any-chunk": (b"", True),
}


@contextmanager
def _stub_server() -> Iterator[int]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body, cut = _ROUTES[self.path.split("/")[1]]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body) + (500 if cut else 0)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            if cut:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def _complete(port: int, route: str):
    model_id = "stream-end"
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=model_id,
        models={
            model_id: ModelConfig(
                model_name="model-not-in-litellm-table",
                provider="openai",
                stream=True,
                api_base=f"http://127.0.0.1:{port}/{route}/v1",
                api_key=EnvRef(env_name=SecretName("LOCAL_TEST_KEY")),
                args={},
            )
        },
    )
    service = LiteLLMService(
        project_provider_config(config, {"LOCAL_TEST_KEY": "local-test-key"}),
        model_id,
    )
    return await service.complete(
        [{"role": "user", "content": "answer"}],
        deadline=create_local_deadline(30.0),
        stream_idle_timeout_seconds=5.0,
        model_name=model_id,
        request_kwargs={"tools": _TOOLS},
    )


def _search_request(port: int, route: str) -> ProviderSearchRequest:
    return ProviderSearchRequest(
        query="q",
        num_results=2,
        model="gpt-4o-search-preview",
        api_base=f"http://127.0.0.1:{port}/{route}/v1",
        api_key="local-test-key",  # pragma: allowlist secret
        egress=host_configured_egress,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["content-then-done", "content-then-close"])
async def test_inference_accepts_content_that_ends_without_a_finish_reason(
    route: str,
) -> None:
    with _stub_server() as port:
        completion = (await _complete(port, route)).unwrap()

    assert completion.content == "hi"
    assert completion.tool_calls == ()
    assert completion.finish_reason == "stop"


@pytest.mark.anyio
async def test_inference_accepts_tool_calls_that_end_without_a_finish_reason() -> None:
    with _stub_server() as port:
        completion = (await _complete(port, "tool-call-then-done")).unwrap()

    assert [call.arguments for call in completion.tool_calls] == [{"code": "return 1"}]
    assert completion.finish_reason == "tool_calls"


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["content-then-cut", "cut-before-any-chunk"])
async def test_inference_still_fails_when_the_connection_is_cut(route: str) -> None:
    with _stub_server() as port:
        result = await _complete(port, route)

    assert isinstance(result, Failure)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["content-then-done", "content-then-close"])
async def test_search_reads_a_stream_that_ends_without_a_finish_reason(
    route: str,
) -> None:
    """The stream is read to its end: the failure is the search's own
    no-citations answer, not the stream error."""
    with _stub_server() as port:
        with pytest.raises(ProviderSearchError) as caught:
            await litellm_chat_completions_search(_search_request(port, route))

    assert caught.value.retryable is True
    assert caught.value.answer_text == "hi"


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["content-then-cut", "cut-before-any-chunk"])
async def test_search_still_fails_when_the_connection_is_cut(route: str) -> None:
    with _stub_server() as port:
        with pytest.raises(Exception) as caught:
            await litellm_chat_completions_search(_search_request(port, route))

    assert getattr(caught.value, "answer_text", None) is None
