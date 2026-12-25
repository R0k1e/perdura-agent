"""What each provider sends of the Agent's tool, read off the request itself.

The Kernel states one tool and one neutral policy; every route has its own words
for them. Each case completes one request and reads the body the endpoint
received. A model that cannot be sent the tool fails its connection test.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.network_egress import configured_transport_egress
from perdura.abi.plugin.ownership import INSTANCE_CONTRIBUTION_OWNER
from perdura.abi.plugin.provider import (
    LITELLM_PROVIDER_NAMES,
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    ILLMService,
    LLMMessage,
    NativeToolChoicePolicy,
    ProviderCapability,
    ProviderInferenceConfig,
    ProviderModelConfig,
    ProviderSpec,
    WireProtocol,
)
from perdura.app.code_tool_contract import CODE_TOOL_NAME
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.plugin_host.provider_registry import ProviderRegistry
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.contracts.config.models import ModelEntryPatch
from perdura.contracts.dashboard.setup import ProviderTestRequest, ProviderTestResponse
from perdura.infra.setup.provider_testing import ProviderSmokeTester
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
    HttpxClaudeCodeMessagesClient,
)
from perdura.plugins.builtin.litellm.service import (
    LiteLLMService,
    build_litellm_service,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexSubscriptionService,
    HttpxCodexResponsesClient,
)

pytestmark = pytest.mark.contract_family("runtime.provider")

_MODEL = "model"
_PARAMETERS = {"type": "object", "properties": {"code": {"type": "string"}}}
_TOOL = {
    "type": "function",
    "name": "execute_python",
    "description": "Run code",
    "parameters": _PARAMETERS,
}
_RESPONSE: dict[str, object] = {
    "id": "resp_1",
    "object": "response",
    "created_at": 0,
    "status": "completed",
    "model": "gpt-5",
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "hi", "annotations": []}],
        }
    ],
    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
}
_MESSAGE: dict[str, object] = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}
_CHAT: dict[str, object] = {
    "id": "chat_1",
    "object": "chat.completion",
    "created": 0,
    "model": "gpt",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "hi"},
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _answer(path: str) -> dict[str, object]:
    if path.endswith("/responses"):
        return _RESPONSE
    return _MESSAGE if path.endswith("/messages") else _CHAT


class _Endpoint:
    """A local endpoint for the LiteLLM routes, whose SDK opens its own socket."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, object]] = []
        self.refusal = ""
        bodies = self.bodies
        endpoint = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                bodies.append(json.loads(self.rfile.read(size)))
                refusal = endpoint.refusal
                content = (
                    {"error": {"message": refusal, "type": "invalid_request_error"}}
                    if refusal
                    else _answer(self.path)
                )
                answer = json.dumps(content).encode()
                self.send_response(400 if refusal else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> _Endpoint:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def endpoint() -> Iterator[_Endpoint]:
    with _Endpoint() as served:
        yield served


class _Login:
    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token="token")  # pragma: allowlist secret

    def resolve_access_token(self, model_config: ProviderModelConfig) -> str:
        del model_config
        return "token"


@dataclass(frozen=True)
class _Route:
    provider: str
    model_name: str

    def service(
        self, endpoint: _Endpoint, args: dict[str, object] | None = None
    ) -> ILLMService:
        # The Codex gateway has no non-streaming reply; the others answer whole.
        streams = self.provider == OPENAI_CODEX_PROVIDER
        suffix = "" if self.provider == "anthropic" else "/v1"
        config = ProviderInferenceConfig(
            default_model_id=_MODEL,
            seed=0,
            models={
                _MODEL: ProviderModelConfig(
                    model_name=self.model_name,
                    provider=self.provider,
                    stream=streams,
                    args=args or {},
                    api_base=endpoint.url + suffix,
                    api_key="test-key",  # pragma: allowlist secret
                )
            },
        )

        def receive(request: httpx.Request) -> httpx.Response:
            endpoint.bodies.append(json.loads(request.content))
            if not streams:
                return httpx.Response(200, json=_MESSAGE)
            event = {"type": "response.completed", "response": _RESPONSE}
            return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")

        egress = configured_transport_egress(httpx.MockTransport(receive))
        if self.provider == OPENAI_CODEX_PROVIDER:
            return CodexSubscriptionService(
                config, _MODEL, HttpxCodexResponsesClient(egress), _Login()
            )
        if self.provider == CLAUDE_CODE_PROVIDER:
            return ClaudeCodeSubscriptionService(
                config,
                _MODEL,
                _Login(),
                http_client=HttpxClaudeCodeMessagesClient(egress),
            )
        return LiteLLMService(config, _MODEL)


_CHAT_ROUTE = _Route("openai", "gpt-4o")
_NO_PARALLEL_CONTROL = _Route("openai", "o3-mini")
_RESPONSES_ROUTE = _Route("responses", "gpt-5")
_ANTHROPIC_ROUTE = _Route("anthropic", "claude-sonnet-4-5")
_CODEX_ROUTE = _Route(OPENAI_CODEX_PROVIDER, "gpt-5")
_CLAUDE_ROUTE = _Route(CLAUDE_CODE_PROVIDER, "claude-sonnet-4-5")
_AT_MOST_ONE = {"tool_choice": {"type": "auto", "disable_parallel_tool_use": True}}
_REQUIRED_ONE = {"tool_choice": "required", "parallel_tool_calls": False}


async def _sent(
    route: _Route,
    endpoint: _Endpoint,
    policy: NativeToolChoicePolicy | None,
    *,
    args: dict[str, object] | None = None,
    messages: list[LLMMessage] | None = None,
) -> dict[str, object]:
    """The one body the endpoint received for a completed request."""

    request: dict[str, object] = {"tools": [_TOOL]}
    if policy is not None:
        request[NATIVE_TOOL_CHOICE_POLICY_KEY] = policy
    result = await route.service(endpoint, args).complete(
        messages or [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=_MODEL,
        request_kwargs=request,
    )
    assert result.unwrap().content == "hi"
    (body,) = endpoint.bodies
    return body


def _policy_fields(body: dict[str, object]) -> dict[str, object]:
    return {
        name: body[name]
        for name in ("tool_choice", "parallel_tool_calls")
        if name in body
    }


@pytest.mark.parametrize(
    ("route", "single", "required_single"),
    [
        pytest.param(
            _CHAT_ROUTE, {"parallel_tool_calls": False}, _REQUIRED_ONE, id="chat"
        ),
        pytest.param(
            _RESPONSES_ROUTE,
            {"parallel_tool_calls": False},
            _REQUIRED_ONE,
            id="responses",
        ),
        pytest.param(
            _CODEX_ROUTE, {"parallel_tool_calls": False}, _REQUIRED_ONE, id="codex"
        ),
        # Messages models may refuse a forced tool, so both policies ask alike.
        pytest.param(_ANTHROPIC_ROUTE, _AT_MOST_ONE, _AT_MOST_ONE, id="anthropic"),
        pytest.param(_CLAUDE_ROUTE, _AT_MOST_ONE, _AT_MOST_ONE, id="claude-code"),
        # These models accept no such control: the request leaves without it and
        # the model may answer with several calls, of which the Step runs the first.
        pytest.param(
            _NO_PARALLEL_CONTROL,
            {},
            {"tool_choice": "required"},
            id="chat-model-without-the-control",
        ),
    ],
)
async def test_each_route_states_the_policy_in_its_own_words(
    route: _Route,
    single: dict[str, object],
    required_single: dict[str, object],
    endpoint: _Endpoint,
) -> None:
    sent: dict[NativeToolChoicePolicy | None, dict[str, object]] = {}
    for policy in (None, *NativeToolChoicePolicy):
        sent[policy] = _policy_fields(await _sent(route, endpoint, policy))
        endpoint.bodies.clear()

    assert sent == {
        None: {},
        NativeToolChoicePolicy.SINGLE: single,
        NativeToolChoicePolicy.REQUIRED_SINGLE: required_single,
    }


@pytest.mark.parametrize(
    "route", [_CHAT_ROUTE, _RESPONSES_ROUTE, _CODEX_ROUTE], ids=lambda r: r.provider
)
async def test_a_single_call_policy_outranks_configured_parallel_calls(
    route: _Route, endpoint: _Endpoint
) -> None:
    configured = {"tool_choice": "auto", "parallel_tool_calls": True}

    body = await _sent(route, endpoint, NativeToolChoicePolicy.SINGLE, args=configured)

    assert _policy_fields(body) == {"tool_choice": "auto", "parallel_tool_calls": False}


def _named_tool(body: dict[str, object]) -> tuple[object, object]:
    """The offered tool's name and schema, wherever the route puts them."""

    tools = body["tools"]
    assert isinstance(tools, list)
    (tool,) = tools
    declared = tool.get("function", tool)
    return declared["name"], declared.get("parameters", declared.get("input_schema"))


def _call_and_answer_ids(body: dict[str, object]) -> tuple[list[object], list[object]]:
    calls: list[object] = []
    answers: list[object] = []
    turns = body.get("input", body.get("messages"))
    assert isinstance(turns, list)
    for turn in turns:
        calls += [call["id"] for call in turn.get("tool_calls") or ()]
        if turn.get("role") == "tool":
            answers.append(turn["tool_call_id"])
        content = turn.get("content")
        for item in [turn, *(content if isinstance(content, list) else ())]:
            if item.get("type") == "function_call":
                calls.append(item["call_id"])
            elif item.get("type") == "function_call_output":
                answers.append(item["call_id"])
            elif item.get("type") == "tool_use":
                calls.append(item["id"])
            elif item.get("type") == "tool_result":
                answers.append(item["tool_use_id"])
    return calls, answers


@pytest.mark.parametrize(
    "route",
    [_CHAT_ROUTE, _RESPONSES_ROUTE, _CODEX_ROUTE, _ANTHROPIC_ROUTE, _CLAUDE_ROUTE],
    ids=lambda route: route.provider,
)
async def test_every_route_offers_the_tool_and_pairs_a_replayed_call(
    route: _Route, endpoint: _Endpoint
) -> None:
    replayed: list[LLMMessage] = [
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "fc_abc123",
                    "type": "function",
                    "function": {"name": "execute_python", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "fc_abc123", "content": "42"},
    ]

    body = await _sent(
        route, endpoint, NativeToolChoicePolicy.SINGLE, messages=replayed
    )

    assert _named_tool(body) == ("execute_python", _PARAMETERS)
    calls, answers = _call_and_answer_ids(body)
    assert len(calls) == 1
    assert answers == calls


async def _connection_test(
    endpoint: _Endpoint,
    provider: str,
    model_name: str,
    args: dict[str, object] | None = None,
) -> ProviderTestResponse:
    """The test Dashboard setup and Settings run on a model entry."""

    registry = ProviderRegistry()
    registry.register(
        ProviderSpec(
            name="litellm",
            provider_names=LITELLM_PROVIDER_NAMES,
            capabilities=tuple(
                ProviderCapability(
                    provider_name=name,
                    supports_custom_base_url=True,
                    wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
                )
                for name in LITELLM_PROVIDER_NAMES
            ),
            factory=build_litellm_service,
        ),
        owner="instance:instance:litellm:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    tester = ProviderSmokeTester(
        record_calls=lambda _made: None,
        plugin_registry=PluginRegistry(provider_registry=registry),
        inference_config_reader=lambda: ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="saved",
            models={"saved": ModelConfig(model_name="saved", provider="openai")},
        ),
        read_secret_values=lambda: {},
    )
    suffix = "" if provider == "anthropic" else "/v1"
    return await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="tested",
                model_name=model_name,
                protocol=provider,
                api_base=endpoint.url + suffix,
                api_key="test-key",  # pragma: allowlist secret
                stream=False,
                args=args or {},
            )
        )
    )


@pytest.mark.parametrize(
    ("provider", "model_name"),
    [
        ("openai", "gpt-4o"),
        ("openai", "a-self-hosted-model"),
        # litellm's model table says these take no tools.
        ("openai", "gpt-5-search-api"),
        ("openai", "o3-deep-research"),
        ("openai", "azure/eu/o3"),
        ("responses", "gpt-5"),
        ("responses", "o3-deep-research"),
        ("anthropic", "claude-sonnet-4-5"),
        ("anthropic", "a-self-hosted-model"),
    ],
)
async def test_every_litellm_route_sends_the_code_tool(
    provider: str, model_name: str, endpoint: _Endpoint
) -> None:
    response = await _connection_test(endpoint, provider, model_name)

    assert response.ok, response.message
    (body,) = endpoint.bodies
    assert _named_tool(body)[0] == CODE_TOOL_NAME


async def test_a_responses_request_another_route_answers_keeps_the_code_tool(
    endpoint: _Endpoint,
) -> None:
    """litellm turns it into a Chat request and lists no tools for that route."""

    response = await _connection_test(
        endpoint, "responses", "a-model", {"custom_llm_provider": "nscale"}
    )

    assert response.ok, response.message
    (body,) = endpoint.bodies
    assert _named_tool(body)[0] == CODE_TOOL_NAME


@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5-search-api"])
async def test_a_model_whose_endpoint_refuses_the_tool_fails_its_connection_test(
    model_name: str, endpoint: _Endpoint
) -> None:
    endpoint.refusal = "this model takes no tools"

    response = await _connection_test(endpoint, "openai", model_name)

    assert response.ok is False
    assert endpoint.refusal in response.message


@pytest.mark.parametrize("provider", LITELLM_PROVIDER_NAMES)
@pytest.mark.parametrize(
    "args",
    [
        {"custom_llm_provider": "custom"},
        {"custom_llm_provider": "langgraph"},
        {"additional_drop_params": ["tools"]},
        {"extra_body": {"tools": []}},
    ],
    ids=lambda args: next(iter(args)),
)
async def test_an_argument_that_loses_the_tool_fails_the_connection_test(
    provider: str, args: dict[str, object], endpoint: _Endpoint
) -> None:
    response = await _connection_test(endpoint, provider, "a-model", args)

    assert response.ok is False
    (argument,) = args
    assert argument in response.message
    assert endpoint.bodies == []


async def test_a_provider_name_nobody_registered_fails_naming_the_ones_to_use(
    endpoint: _Endpoint,
) -> None:
    response = await _connection_test(endpoint, "custom", "a-model")

    assert response.ok is False
    assert all(name in response.message for name in LITELLM_PROVIDER_NAMES)
    assert endpoint.bodies == []
