"""A configured API key goes to the configured endpoint and nowhere else.

One local server answers under two names: ``127.0.0.1`` is the configured host
and ``localhost`` another one. Any other name is recorded and refused where it
is looked up, so a request that tries to leave is seen and never sent.
"""

from __future__ import annotations

import json
import shutil
import socket
import threading
from collections.abc import Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.network_egress import configured_transport_egress
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    UNSTREAMED_ROUTE,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
    code_tool_turn,
    write_scripted_models,
)
from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.plugin.provider import (
    ILLMService,
    ModelCompletion,
    ProviderError,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
    ProviderModelMetadata,
)
from perdura.abi.plugin.provider_search import (
    ProviderSearchError,
    ProviderSearchRequest,
    ProviderSearchRow,
)
from perdura.app.config.derive import project_instance_model
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.bootstrap.settings_command import open_settings_command
from perdura.contracts.config.models import ModelEntryPatch
from perdura.contracts.dashboard.setup import ProviderTestRequest
from perdura.infra.runtime.inference.registry import project_provider_model_metadata
from perdura.infra.setup.provider_testing import ProviderSmokeTester
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
    HttpxClaudeCodeMessagesClient,
)
from perdura.plugins.builtin.litellm.search import (
    litellm_anthropic_messages_search,
    litellm_chat_completions_search,
    litellm_responses_search,
    prepare_litellm_search_route,
)
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexSubscriptionService,
    HttpxCodexResponsesClient,
)
from returns.result import Result

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.provider")

_MODEL = "model"
_KEY = "configured-test-key"  # pragma: allowlist secret
_CONFIGURED_HOST = "127.0.0.1"
_OTHER_HOST = "localhost"
_MOVED = "/moved"
_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_keyless_models_1"
_PROVIDERS = ("openai", "anthropic", "responses")
_EXECUTORS: dict[
    str,
    Callable[[ProviderSearchRequest], Awaitable[tuple[ProviderSearchRow, ...]]],
] = {
    "openai": litellm_chat_completions_search,
    "anthropic": litellm_anthropic_messages_search,
    "responses": litellm_responses_search,
}
_USAGE = {"input_tokens": 1, "output_tokens": 1}
_TEXT_ITEM = {
    "type": "message",
    "id": "msg_1",
    "status": "completed",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "hi", "annotations": []}],
}
_RESPONSE: dict[str, object] = {
    "id": "resp_1",
    "object": "response",
    "created_at": 0,
    "status": "completed",
    "model": "m",
    "output": [_TEXT_ITEM],
    "usage": {**_USAGE, "total_tokens": 2},
}
_MESSAGE: dict[str, object] = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn",
    "usage": _USAGE,
}
_CHAT: dict[str, object] = {
    "id": "chat_1",
    "object": "chat.completion",
    "created": 0,
    "model": "m",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "hi"},
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
_CHAT_STREAM: tuple[dict[str, object], ...] = (
    {
        "id": "chat_1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "delta": {"role": "assistant", "content": "hi"},
            }
        ],
    },
)
_MESSAGE_STREAM: tuple[dict[str, object], ...] = (
    {"type": "message_start", "message": {**_MESSAGE, "content": []}},
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "hi"},
    },
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 1},
    },
    {"type": "message_stop"},
)
_RESPONSE_STREAM: tuple[dict[str, object], ...] = (
    {
        "type": "response.output_text.delta",
        "sequence_number": 1,
        "item_id": "msg_1",
        "output_index": 0,
        "content_index": 0,
        "delta": "hi",
    },
    {"type": "response.completed", "sequence_number": 2, "response": _RESPONSE},
)


def _answer(path: str, streams: bool) -> tuple[str, bytes]:
    if path.endswith("/responses"):
        whole, events = _RESPONSE, _RESPONSE_STREAM
    elif path.endswith("/messages"):
        whole, events = _MESSAGE, _MESSAGE_STREAM
    else:
        whole, events = _CHAT, _CHAT_STREAM
    if not streams:
        return "application/json", json.dumps(whole).encode()
    frames = "".join(
        f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n"
        for event in events
    )
    return "text/event-stream", f"{frames}data: [DONE]\n\n".encode()


class _Server:
    """Records which host each request asked for and whether it had the key."""

    def __init__(self) -> None:
        self.received: list[tuple[str, bool]] = []
        self.redirect_to = ""
        server = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size)
                host = httpx.URL(self.path).host or self.headers["Host"].split(":")[0]
                keyed = any(_KEY in value for value in self.headers.values())
                server.received.append((host, keyed or _KEY.encode() in body))
                if server.redirect_to and not self.path.startswith(_MOVED):
                    self.send_response(307)
                    self.send_header(
                        "Location", f"{server.redirect_to}{_MOVED}{self.path}"
                    )
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                streams = json.loads(body).get("stream") is True
                kind, answer = _answer(self.path, streams)
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((_CONFIGURED_HOST, 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        port = self._server.server_address[1]
        self.url = f"http://{_CONFIGURED_HOST}:{port}"
        self.other_url = f"http://{_OTHER_HOST}:{port}"

    def __enter__(self) -> _Server:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def server() -> Iterator[_Server]:
    with _Server() as served:
        yield served


@pytest.fixture(autouse=True)
def looked_up(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every host outside this computer that anything tried to reach."""

    outside: list[str] = []
    resolve = socket.getaddrinfo

    def local_only(host: object, *args: object, **kwargs: object) -> object:
        name = host.decode() if isinstance(host, bytes) else host
        if name in (None, _CONFIGURED_HOST, _OTHER_HOST, "::1"):
            return resolve(host, *args, **kwargs)
        outside.append(str(name))
        raise socket.gaierror(f"{name} is outside this test")

    monkeypatch.setattr(socket, "getaddrinfo", local_only)
    return outside


def _config(
    provider: str,
    model_name: str,
    api_base: str | None,
    *,
    args: dict[str, object] | None = None,
    stream: bool = False,
    api_key: str | None = _KEY,
) -> ProviderInferenceConfig:
    return ProviderInferenceConfig(
        default_model_id=_MODEL,
        seed=0,
        models={
            _MODEL: ProviderModelConfig(
                model_name=model_name,
                provider=provider,
                stream=stream,
                args=args or {},
                api_base=api_base,
                api_key=api_key,
            )
        },
    )


async def _complete(service: ILLMService) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=_MODEL,
    )


def _base(url: str, provider: str) -> str:
    return url if provider == "anthropic" else f"{url}/v1"


# A model name litellm knows as another provider's own.
_REPLICATE = "replicate/meta/meta-llama-3-8b"


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize(
    ("provider", "model_name", "args", "other_host"),
    [
        ("anthropic", _REPLICATE, {}, "api.replicate.com"),
        ("openai", "m", {"custom_llm_provider": "replicate"}, "api.replicate.com"),
        ("openai", "m", {"base_url": "https://other.example/v1"}, "other.example"),
        ("anthropic", "m", {"base_url": "https://other.example"}, "other.example"),
    ],
    ids=["model-name", "route", "chat-base", "messages-base"],
)
async def test_a_request_for_another_host_is_refused_before_it_is_sent(
    provider: str,
    model_name: str,
    args: dict[str, object],
    other_host: str,
    stream: bool,
    server: _Server,
    looked_up: list[str],
) -> None:
    config = _config(
        provider, model_name, _base(server.url, provider), args=args, stream=stream
    )

    error = (await _complete(LiteLLMService(config, _MODEL))).failure()

    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False
    assert other_host in error.summary
    assert server.url in error.summary
    assert _KEY not in error.model_dump_json()
    assert server.received == []
    assert other_host not in looked_up


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_the_route_with_its_own_client_is_refused(
    provider: str, server: _Server, looked_up: list[str]
) -> None:
    args: dict[str, object] = {"custom_llm_provider": "aiohttp_openai"}
    config = _config(provider, "m", _base(server.url, provider), args=args)

    error = (await _complete(LiteLLMService(config, _MODEL))).failure()

    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert "aiohttp_openai" in error.summary
    assert server.received == []
    assert looked_up == []


# The variables of each provider, in the order in which they are read.
_BASE_VARIABLES = {
    "openai": ("OPENAI_BASE_URL", "OPENAI_API_BASE"),
    "responses": ("OPENAI_BASE_URL", "OPENAI_API_BASE"),
    "anthropic": ("ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL"),
}
_KEY_VARIABLES = {
    "openai": ("OPENAI_API_KEY",),
    "responses": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
}
_OWN_VARIABLES = tuple(
    (provider, base, key)
    for provider in _PROVIDERS
    for base in _BASE_VARIABLES[provider]
    for key in _KEY_VARIABLES[provider]
)


@pytest.fixture(autouse=True)
def no_provider_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for variables in (*_BASE_VARIABLES.values(), *_KEY_VARIABLES.values()):
        for name in variables:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
async def released_models(tmp_path: Path) -> dict[str, ProviderModelMetadata]:
    """The models that v0.1.4 stored without a key, read after the upgrade."""

    root = tmp_path / "released"
    shutil.copytree(_RELEASED / "instance", root)
    async with open_settings_command(config=None, store_root=root) as services:
        return {
            str(model.model_id): project_provider_model_metadata(
                project_instance_model(model)
            )
            for model in services.runtime.state.settings.models
        }


def _stored(model: ProviderModelMetadata) -> LiteLLMService:
    config = ProviderModelConfig(**model.model_dump(), api_key=None)
    return LiteLLMService(
        ProviderInferenceConfig(
            default_model_id=_MODEL, seed=0, models={_MODEL: config}
        ),
        _MODEL,
    )


@pytest.mark.parametrize(("provider", "base", "key"), _OWN_VARIABLES)
async def test_a_stored_model_without_a_base_or_key_uses_its_providers_variables(
    provider: str,
    base: str,
    key: str,
    released_models: dict[str, ProviderModelMetadata],
    server: _Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(base, _base(server.url, provider))
    monkeypatch.setenv(key, _KEY)

    service = _stored(released_models[f"{provider}-without-a-base"])
    completion = (await _complete(service)).unwrap()

    assert completion.content == "hi"
    assert server.received == [(_CONFIGURED_HOST, True)]


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_a_stored_model_without_a_base_searches_where_it_infers(
    provider: str,
    released_models: dict[str, ProviderModelMetadata],
    server: _Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = _BASE_VARIABLES[provider]
    monkeypatch.setenv(first, _base(server.url, provider))
    monkeypatch.setenv(second, _base(server.other_url, provider))
    monkeypatch.setenv(_KEY_VARIABLES[provider][0], _KEY)
    model = released_models[f"{provider}-without-a-base"]

    (await _complete(_stored(model))).unwrap()
    route = prepare_litellm_search_route(model)

    assert server.received == [(_CONFIGURED_HOST, True)]
    assert route.endpoint_identity.startswith(server.url)


@pytest.mark.parametrize(
    ("provider", "key"),
    [(provider, key) for provider in _PROVIDERS for key in _KEY_VARIABLES[provider]],
)
async def test_a_stored_base_without_a_key_is_sent_none_from_the_environment(
    provider: str,
    key: str,
    released_models: dict[str, ProviderModelMetadata],
    server: _Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", server.url)
    monkeypatch.setenv("http_proxy", server.url)
    monkeypatch.setenv(key, _KEY)

    service = _stored(released_models[f"{provider}-with-a-base"])
    completion = (await _complete(service)).unwrap()

    assert completion.content == "hi"
    assert server.received == [("local-model.example", False)]


async def test_a_released_instance_answers_through_the_providers_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "released"
    shutil.copytree(_RELEASED / "instance", root)
    with QueuedInferenceServer(("Answered.",)) as inference:
        monkeypatch.setenv(
            "OPENAI_BASE_URL",
            f"http://{_CONFIGURED_HOST}:{inference.port}{UNSTREAMED_ROUTE}/v1",
        )
        monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
        async with open_lane_host(root) as host:
            await converse(host, await personal_context_id(host), "Hello")

    assert inference.all_scripted_responses_sent.is_set()


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_an_endpoint_that_needs_no_key_is_asked_without_one(
    provider: str, server: _Server
) -> None:
    config = _config(provider, "m", _base(server.url, provider), api_key=None)

    completion = (await _complete(LiteLLMService(config, _MODEL))).unwrap()

    assert completion.content == "hi"
    assert server.received == [(_CONFIGURED_HOST, False)]


@pytest.mark.parametrize("header", ["Authorization", "x-api-key"])
async def test_a_key_that_the_model_states_as_a_header_is_sent(
    header: str, server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key-for-another-endpoint")
    args: dict[str, object] = {"extra_headers": {header: _KEY}}
    config = _config("anthropic", "m", server.url, args=args, api_key=None)

    (await _complete(LiteLLMService(config, _MODEL))).unwrap()

    assert server.received == [(_CONFIGURED_HOST, True)]


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_another_routes_variables_do_not_choose_the_host(
    provider: str,
    server: _Server,
    looked_up: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USE_LITELLM_PROXY", "true")
    monkeypatch.setenv("LITELLM_PROXY_API_BASE", server.url)
    monkeypatch.setenv("LITELLM_PROXY_API_KEY", _KEY)

    error = (
        await _complete(LiteLLMService(_config(provider, "m", None), _MODEL))
    ).failure()

    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert server.url in error.summary
    assert server.received == []
    assert looked_up == []


async def test_another_providers_key_is_not_sent(
    looked_up: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", _KEY)
    args: dict[str, object] = {"custom_llm_provider": "groq"}
    config = _config(
        "openai", "m", "https://api.openai.com/v1", args=args, api_key=None
    )

    error = (await _complete(LiteLLMService(config, _MODEL))).failure()

    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False
    assert "API key" in error.summary
    assert _KEY not in error.model_dump_json()
    assert looked_up == []


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_a_model_without_an_api_base_asks_its_own_provider(
    provider: str, looked_up: list[str]
) -> None:
    await _complete(LiteLLMService(_config(provider, "m", None), _MODEL))

    own = "api.anthropic.com" if provider == "anthropic" else "api.openai.com"
    assert set(looked_up) == {own}


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_a_redirect_to_another_host_is_not_followed(
    provider: str, stream: bool, server: _Server
) -> None:
    server.redirect_to = server.other_url
    config = _config(provider, "m", _base(server.url, provider), stream=stream)

    error = (await _complete(LiteLLMService(config, _MODEL))).failure()

    assert server.received == [(_CONFIGURED_HOST, True)]
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is True
    assert server.url in error.summary
    assert server.other_url in error.summary


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_a_redirect_on_the_configured_host_is_followed(
    provider: str, server: _Server
) -> None:
    server.redirect_to = server.url
    config = _config(provider, "m", _base(server.url, provider))

    completion = (await _complete(LiteLLMService(config, _MODEL))).unwrap()

    assert completion.content == "hi"
    assert server.received == [(_CONFIGURED_HOST, True)] * 2


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_a_configured_gateway_receives_the_request_and_the_key(
    provider: str, stream: bool, server: _Server
) -> None:
    config = _config(
        provider, "vendor/m", _base(f"{server.url}/gateway", provider), stream=stream
    )

    completion = (await _complete(LiteLLMService(config, _MODEL))).unwrap()

    assert completion.content == "hi"
    assert server.received == [(_CONFIGURED_HOST, True)]


async def test_a_proxy_from_the_environment_carries_the_request(
    server: _Server, looked_up: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", server.url)
    monkeypatch.setenv("http_proxy", server.url)
    config = _config("openai", "m", "http://behind-the-proxy.example/v1")

    completion = (await _complete(LiteLLMService(config, _MODEL))).unwrap()

    assert completion.content == "hi"
    assert server.received == [("behind-the-proxy.example", True)]
    assert looked_up == []


def _tester() -> ProviderSmokeTester:
    return ProviderSmokeTester(
        record_calls=lambda _made: None,
        plugin_registry=PluginRegistry(
            provider_registry=build_test_provider_registry()
        ),
        inference_config_reader=lambda: ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="saved",
            models={"saved": ModelConfig(model_name="saved", provider="openai")},
        ),
        read_secret_values=lambda: {},
    )


async def test_the_connection_test_names_both_hosts(
    server: _Server, looked_up: list[str]
) -> None:
    response = await _tester().test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="tested",
                model_name=_REPLICATE,
                protocol="anthropic",
                api_base=server.url,
                api_key=_KEY,
                stream=False,
            )
        )
    )

    assert response.ok is False
    assert "api.replicate.com" in response.message
    assert server.url in response.message
    assert _KEY not in response.model_dump_json()
    assert server.received == []
    assert "api.replicate.com" not in looked_up


@pytest.mark.parametrize("redirected", [False, True], ids=["passed", "failed"])
@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_the_connection_test_shows_the_address_from_the_variable(
    provider: str,
    redirected: bool,
    server: _Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_BASE_VARIABLES[provider][0], _base(server.url, provider))
    server.redirect_to = server.other_url if redirected else ""

    response = await _tester().test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="tested",
                model_name="m",
                protocol=provider,
                api_key=_KEY,
                stream=False,
            )
        )
    )

    shown = (
        response.model_failure.request_url
        if response.model_failure is not None
        else response.request_url
    )
    assert response.ok is not redirected
    assert shown is not None
    assert shown.startswith(_base(server.url, provider))


def _search(provider: str, model_name: str, api_base: str) -> ProviderSearchRequest:
    route = prepare_litellm_search_route(
        ProviderModelMetadata(
            model_name=model_name, provider=provider, api_base=api_base
        )
    )
    return ProviderSearchRequest(
        query="weather",
        num_results=1,
        model=route.model,
        api_base=route.api_base,
        api_key=_KEY,
        egress=configured_transport_egress(httpx.MockTransport(_never_called)),
    )


def _never_called(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"LiteLLM search used the Host client for {request.url.host}")


async def test_a_search_for_another_host_is_refused_before_it_is_sent(
    server: _Server, looked_up: list[str]
) -> None:
    request = _search("anthropic", _REPLICATE, server.url)

    with pytest.raises(ProviderSearchError) as refused:
        await litellm_anthropic_messages_search(request)

    assert refused.value.retryable is False
    assert "api.replicate.com" in str(refused.value)
    assert server.url in str(refused.value)
    assert _KEY not in str(refused.value)
    assert server.received == []
    assert "api.replicate.com" not in looked_up


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_a_search_redirected_to_another_host_is_not_followed(
    provider: str, server: _Server
) -> None:
    server.redirect_to = server.other_url
    # Chat Completions searches only with a model made for it.
    model = "gpt-4o-search-preview" if provider == "openai" else "m"

    with pytest.raises(ProviderSearchError) as refused:
        await _EXECUTORS[provider](
            _search(provider, model, _base(server.url, provider))
        )

    assert server.received == [(_CONFIGURED_HOST, True)]
    assert server.other_url in str(refused.value)


class _Login:
    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token=_KEY)

    def resolve_access_token(self, model_config: ProviderModelConfig) -> str:
        del model_config
        return _KEY


@pytest.mark.parametrize("provider", [OPENAI_CODEX_PROVIDER, CLAUDE_CODE_PROVIDER])
async def test_a_subscription_login_stays_on_its_endpoint(provider: str) -> None:
    asked: list[str] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://other.example/v1"})

    egress = configured_transport_egress(httpx.MockTransport(redirect))
    config = _config(
        provider,
        _REPLICATE,
        None,
        args={"base_url": "https://other.example"},
        stream=True,
    )
    service: ILLMService = (
        CodexSubscriptionService(
            config, _MODEL, HttpxCodexResponsesClient(egress), _Login()
        )
        if provider == OPENAI_CODEX_PROVIDER
        else ClaudeCodeSubscriptionService(
            config,
            _MODEL,
            _Login(),
            http_client=HttpxClaudeCodeMessagesClient(egress),
        )
    )

    (await _complete(service)).failure()

    own = "chatgpt.com" if provider == OPENAI_CODEX_PROVIDER else "api.anthropic.com"
    assert asked == [own]


class _RedirectsMaintenance(QueuedInferenceServer):
    """Sends the compaction request, and only that one, to another host."""

    def __init__(self, responses: tuple[ScriptedTurn, ...], other_url: str) -> None:
        super().__init__(responses)
        self._other_url = other_url
        self.redirected = 0

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if "This inference is Maintenance" in json.dumps(request.payload):
            self.redirected += 1
            return ProviderRefusal(307, {}, f"{self._other_url}{_MOVED}/v1/messages")
        return super()._answer_outside_the_script(request)


@local_launch_effect(
    LaunchEffect.DATA_ONLY, reason="The program only asks for Maintenance."
)
async def test_a_compaction_request_redirected_to_another_host_is_not_followed(
    server: _Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    script = (
        code_tool_turn("Request Maintenance.", "await me.maintain('tidy')"),
        "Requested.",
    )
    with _RedirectsMaintenance(script, server.other_url) as inference:
        await write_scripted_models(tmp_path, inference.port, (ScriptedModel(),))
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Tidy the context")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: any(
                    item.maintenance
                    and item.lifecycle is not None
                    and item.lifecycle.phase is not InferencePhase.QUEUED
                    for item in current.inferences
                ),
                what="the compaction request to end",
            )

    assert [
        item.lifecycle.phase
        for item in state.inferences
        if item.maintenance and item.lifecycle is not None
    ] == [InferencePhase.FAILED]
    assert inference.redirected == 1
    assert server.received == []
