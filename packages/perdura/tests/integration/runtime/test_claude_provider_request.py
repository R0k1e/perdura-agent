from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import Future
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.config_service import build_test_runtime_config
from helpers.held_loop_clock import held_loop_clock
from helpers.runtime_registries import build_test_provider_registry
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    TaskEgressUpstreamProxy,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    PromptCacheBoundary,
    PromptCacheDirective,
    ProviderError,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
    ProviderModelListRequest,
    ProviderModelOption,
    UsageMetrics,
    fingerprint_prompt_cache_prefix,
    fingerprint_prompt_cache_retained_tail,
)
from perdura.abi.plugin.provider_search import ProviderSearchRequest
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.runtime.execution.output_limit_code import salvage_output_limit_code
from perdura.infra.runtime.inference.output_processor import OutputProcessor
from perdura.infra.runtime.inference.registry import (
    project_provider_config,
)
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.infra.runtime.sandbox.network_egress import (
    host_configured_egress,
    host_process_egress_environment,
    stream_http,
)
from perdura.kernel.execution.profile_config import ModelConfig, RetryConfig
from perdura.kernel.execution.step_decision import (
    StepCompletionShape,
    classify_step_completion,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider import service as claude_code_module
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ANTHROPIC_MESSAGES_URL,
    ClaudeCodeCredentialResolver,
)
from perdura.plugins.builtin.claude_code_provider.model_discovery import (
    parse_models_payload,
)
from perdura.plugins.builtin.claude_code_provider.search import claude_code_search
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
)
from perdura.plugins.builtin.litellm.sdk import bind
from perdura.plugins.builtin.litellm.service import LiteLLMService
from PIL import Image
from returns.result import Failure, Result, Success

pytestmark = pytest.mark.contract_family("runtime.provider")


async def _complete(
    service: ILLMService,
    messages: Sequence[LLMMessage],
    timeout_seconds: float = 60.0,
    **kwargs: object,
) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        messages,
        deadline=create_local_deadline(timeout_seconds),
        stream_idle_timeout_seconds=timeout_seconds,
        model_name="claude-subscription",
        request_kwargs=kwargs,
    )


class FakeClaudeCodeHttpClient:
    """Yields preset SSE event dicts for testing."""

    def __init__(self, events: list[dict[str, object]]) -> None:
        self._events = events
        self.access_tokens: list[str] = []
        self.payloads: list[dict[str, object]] = []

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del timeout
        self.access_tokens.append(access_token)
        self.payloads.append(payload)
        for event in self._events:
            yield event


class HttpStatusErrorHttpClient:
    """Rejects with the status code the provider returned."""

    def __init__(self, status_code: int, body: bytes = b"denied") -> None:
        self._status_code = status_code
        self._body = body

    def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        request = httpx.Request("POST", ANTHROPIC_MESSAGES_URL)
        response = httpx.Response(
            self._status_code, request=request, content=self._body
        )
        raise httpx.HTTPStatusError(
            f"Anthropic Messages API request failed: status={self._status_code}",
            request=request,
            response=response,
        )


class FixedTokenProvider:
    def __init__(self, token: str) -> None:
        self._token = token

    def resolve_access_token(self, model_config: object) -> str:
        del model_config
        return self._token


def _sse_events(
    text: str,
    stop_reason: str = "end_turn",
    input_tokens: int = 10,
    output_tokens: int = 5,
    cached_input_tokens: int = 0,
) -> list[dict[str, object]]:
    return [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": input_tokens,
                    "cache_read_input_tokens": cached_input_tokens,
                    "output_tokens": 0,
                }
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": output_tokens},
        },
        {"type": "message_stop"},
    ]


def _config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                # This fixture backs every streaming (SSE) scenario in this
                # file, which is why every test built on it exercises the
                # streaming transport. Real `stream=False` non-streaming
                # coverage lives in its own scenarios below and in
                # test_provider_completion_parity.py (ACE-004).
                stream=True,
            ),
            "api-model": ModelConfig(model_name="gpt-5.5", provider="openai"),
        },
    )


def _claude_service(http_client: object) -> ClaudeCodeSubscriptionService:
    return ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=http_client,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("renewal", ["accepted", "unchanged", "absent", "rejected"])
async def test_subscription_request_can_use_renewed_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool, renewal: str
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        tmp_path / "absent.json",
    )
    stored_token: str | None = "original-token"

    def keychain(service: str, account: str | None = None) -> str | None:
        del service, account
        if stored_token is None:
            return None
        return json.dumps({"claudeAiOauth": {"accessToken": stored_token}})

    requests: list[httpx.Request] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        nonlocal stored_token
        requests.append(request)
        if request.headers["Authorization"] == "Bearer original-token":
            clock.advance(3.0)
            stored_token = {
                "accepted": "renewed-token",
                "rejected": "renewed-token",
                "unchanged": "original-token",
                "absent": None,
            }[renewal]
        elif renewal == "accepted":
            if stream:
                return httpx.Response(
                    200, content=_sse_body(_sse_events("renewed")), request=request
                )
            return httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": "renewed"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
                request=request,
            )
        else:
            stored_token = "third-token"
        return httpx.Response(
            401, json={"error": {"type": "authentication_error"}}, request=request
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.read_macos_keychain_password",
        keychain,
    )
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    config = _config()
    config.models["claude-subscription"] = config.models[
        "claude-subscription"
    ].model_copy(update={"stream": stream})
    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}),
        "claude-subscription",
        http_client=claude_code_module.HttpxClaudeCodeMessagesClient(
            host_configured_egress
        ),
    )
    with held_loop_clock() as clock:
        # product-budget: a deadline on the held loop clock, which advances only when the test moves it
        result = await _complete(
            service, [{"role": "user", "content": "hello"}], timeout_seconds=10
        )

    assert requests[0].headers["Authorization"] == "Bearer original-token"
    if renewal == "accepted":
        assert isinstance(result, Success), result
        assert result.unwrap().content == "renewed"
        assert result.unwrap().usage.total_tokens == 15
        attempts = result.unwrap().prior_attempts
    else:
        assert isinstance(result, Failure)
        assert result.failure().code is ProviderErrorCode.AUTHENTICATION_FAILED
        assert result.failure().usage is None
        attempts = result.failure().prior_attempts
    assert [attempt.code for attempt in attempts] == (
        [ProviderErrorCode.AUTHENTICATION_FAILED]
        if renewal in {"accepted", "rejected"}
        else []
    )
    assert all(attempt.usage is None for attempt in attempts)
    expected_tokens = ["Bearer original-token"]
    if renewal in {"accepted", "rejected"}:
        expected_tokens.append("Bearer renewed-token")
    assert [request.headers["Authorization"] for request in requests] == expected_tokens
    assert json.loads(requests[0].content)["stream"] is stream
    assert all(request.content == requests[0].content for request in requests)
    # The read timeout is the deadline less the loop clock, and that difference
    # rounds with the clock's magnitude (10.000000000000057 on a long-running host).
    assert [
        request.extensions["timeout"]["read"] for request in requests
    ] == pytest.approx([10.0, 7.0] if len(expected_tokens) == 2 else [10.0])


@pytest.mark.asyncio
async def test_a_refusal_after_claude_stream_content_is_never_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    auth_file = tmp_path / "auth"
    auth_file.write_text("original-token", encoding="utf-8")
    config = _config()
    config.models["claude-subscription"] = config.models[
        "claude-subscription"
    ].model_copy(update={"args": {"auth_file": str(auth_file)}})
    tokens: list[str] = []

    class Client:
        async def stream_events(
            self,
            *,
            access_token: str,
            payload: dict[str, object],
            timeout: float | None,
        ) -> AsyncIterator[dict[str, object]]:
            del payload, timeout
            tokens.append(access_token)
            yield _sse_events("partial")[1]
            auth_file.write_text("renewed-token", encoding="utf-8")
            request = httpx.Request("POST", ANTHROPIC_MESSAGES_URL)
            response = httpx.Response(401, request=request)
            raise httpx.HTTPStatusError("refused", request=request, response=response)

    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}), "claude-subscription", http_client=Client()
    )
    result = await _complete(service, [{"role": "user", "content": "hello"}])
    assert isinstance(result, Failure)
    assert result.failure().code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert tokens == ["original-token"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "role", "retained"),
    [
        ("anthropic", "user", False),
        ("anthropic", "assistant", False),
        ("anthropic", "tool", False),
        ("claude-code", "user", False),
        ("claude-code", "assistant", False),
        ("claude-code", "tool", False),
        ("claude-code", "tool", True),
    ],
)
async def test_a_picture_on_the_cache_boundary_reaches_anthropic(
    tmp_path: Path, provider: str, role: str, retained: bool
) -> None:
    image_path = tmp_path / "chart.png"
    Image.new("RGB", (8, 8), "red").save(image_path)
    image = image_path.read_bytes()
    system = "Describe the chart."
    leading_text = "The chart"
    marked_message: LLMMessage = {
        "role": role,
        "content": [
            {"type": "text", "text": leading_text},
            {
                "type": "media_ref",
                "media_type": "image/png",
                "filename": image_path.name,
                "path": str(image_path),
                "source_path": str(image_path),
                "sha256": hashlib.sha256(image).hexdigest(),
                "resource_id": "chart",
            },
        ],
    }
    messages: list[LLMMessage] = [{"role": "system", "content": system}]
    if role != "user":
        messages.append({"role": "user", "content": "Show the trend."})
    if role == "tool":
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-chart",
                        "type": "function",
                        "function": {"name": "chart", "arguments": "{}"},
                    }
                ],
            }
        )
        marked_message["tool_call_id"] = "call-chart"
    if (provider, role) == ("claude-code", "assistant"):
        # The Messages API takes pictures in user turns alone.
        marked_message["content"] = [{"type": "text", "text": leading_text}]
    offset = len(leading_text) if role == "tool" else len("The")
    directive = PromptCacheDirective(
        message_index=len(messages),
        content_characters=offset,
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content=system,
            first_user_prefix=leading_text[:offset],
        ),
    )
    if retained:
        first_user = "Show the trend."
        directive = PromptCacheDirective(
            message_index=1,
            content_characters=len(first_user),
            fingerprint=fingerprint_prompt_cache_prefix(
                system_role="system",
                system_content=system,
                first_user_prefix=first_user,
            ),
            retained_tail=PromptCacheBoundary(
                message_index=len(messages),
                content_characters=len(leading_text),
                fingerprint=fingerprint_prompt_cache_retained_tail(
                    system_role="system",
                    system_content=system,
                    messages_through_boundary=(
                        ("user", first_user),
                        ("assistant", ""),
                        ("tool", leading_text),
                    ),
                ),
            ),
        )
    messages.append(marked_message)
    messages.append({"role": "user", "content": "What is the trend?"})
    payloads: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "msg-test",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Rising."}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 20, "output_tokens": 3},
            },
        )

    tools = (
        [{"type": "function", "name": "chart", "parameters": {"type": "object"}}]
        if role == "tool"
        else []
    )
    if provider == "claude-code":
        http_client = FakeClaudeCodeHttpClient(_sse_events("Rising."))
        result = await _complete(
            _claude_service(http_client),
            messages,
            prompt_cache_directive=directive,
            tools=tools,
        )
        payloads.extend(http_client.payloads)
    else:
        config = ProviderInferenceConfig(
            default_model_id="claude-subscription",
            seed=0,
            models={
                "claude-subscription": ProviderModelConfig(
                    model_name="claude-sonnet-4-6",
                    provider="anthropic",
                    stream=False,
                    api_key="test-token",  # pragma: allowlist secret
                    api_base="http://127.0.0.1:1",
                )
            },
        )
        handler_type = bind(
            "litellm.llms.custom_httpx.http_handler", "AsyncHTTPHandler"
        )
        handler = handler_type(transport=httpx.MockTransport(respond))
        try:
            result = await _complete(
                LiteLLMService(config, "claude-subscription"),
                messages,
                client=handler,
                prompt_cache_directive=directive,
                tools=tools,
            )
        finally:
            await handler.close()

    assert isinstance(result, Success), result
    assert result.unwrap().content == "Rising."
    assert len(payloads) == 1
    sent_messages = payloads[0]["messages"]
    assert isinstance(sent_messages, list)
    if role == "tool":
        tool_use = sent_messages[1]["content"][0]
        result_block = sent_messages[2]["content"][0]
        assert (tool_use["type"], result_block["type"]) == ("tool_use", "tool_result")
        assert result_block["tool_use_id"] == tool_use["id"]
        assert result_block["content"][0] == {"type": "text", "text": leading_text}
        assert result_block["content"][1]["type"] == "image"
        assert "cache_control" not in result_block
        assert all("cache_control" not in part for part in result_block["content"])
        if retained:
            assert sent_messages[0]["content"][0]["cache_control"] == {
                "type": "ephemeral"
            }
    else:
        sent = sent_messages[directive.message_index - 1]
        assert sent["role"] == role
        assert sent["content"][:2] == [
            {"type": "text", "text": "The", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": " chart"},
        ]
        if role == "user":
            assert sent["content"][2]["type"] == "image"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (
            400,
            b'{"error":{"type":"invalid_request_error","message":"bad parameter"}}',
            ProviderErrorCode.INVALID_CONFIGURATION,
        ),
        (
            400,
            b'{"type":"error","error":{"type":"invalid_request_error",'
            b'"message":"this client version does not support this model",'
            b'"details":{"error_code":"claude_code_version_too_old"}}}',
            ProviderErrorCode.CLIENT_OUTDATED,
        ),
        (404, b"unknown model", ProviderErrorCode.INVALID_CONFIGURATION),
        (422, b"invalid input", ProviderErrorCode.INVALID_CONFIGURATION),
        (
            400,
            b'{"error":{"type":"invalid_request_error","message":"prompt is too long: 250000 tokens"}}',
            ProviderErrorCode.CONTEXT_OVERFLOW,
        ),
        (429, b"slow down", ProviderErrorCode.RATE_LIMITED),
        (503, b"overloaded", ProviderErrorCode.UNAVAILABLE),
    ],
)
async def test_http_refusal_preserves_its_classification(
    status: int, body: bytes, code: ProviderErrorCode
) -> None:
    result = await _complete(
        _claude_service(HttpStatusErrorHttpClient(status, body)),
        [{"role": "user", "content": "hello"}],
    )
    assert isinstance(result, Failure)
    assert result.failure().code is code
    assert result.failure().provider_called is True
    assert len(result.failure().calls()) == 1


@pytest.mark.asyncio
async def test_eof_before_message_stop_is_a_measured_transport_failure() -> None:
    result = await _complete(
        _claude_service(FakeClaudeCodeHttpClient(_sse_events("partial")[:-1])),
        [{"role": "user", "content": "hello"}],
    )
    assert isinstance(result, Failure)
    assert result.failure().code is ProviderErrorCode.TRANSPORT_FAILED
    assert result.failure().usage == UsageMetrics(
        input_tokens=10, cached_input_tokens=0, output_tokens=5, total_tokens=15
    )


class _TerminalBoundedClaudeClient:
    def __init__(self) -> None:
        self.closed = False

    async def stream_events(
        self, *, access_token: str, payload: dict[str, object], timeout: float
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        try:
            for event in _sse_events("complete"):
                yield event
            raise AssertionError("message_stop must terminate consumption")
        finally:
            self.closed = True


@pytest.mark.asyncio
async def test_message_stop_returns_without_reading_another_event() -> None:
    client = _TerminalBoundedClaudeClient()
    result = await _complete(
        _claude_service(client), [{"role": "user", "content": "hi"}]
    )
    assert isinstance(result, Success)
    assert result.unwrap().content == "complete"
    assert client.closed


@pytest.mark.asyncio
async def test_credential_lookup_does_not_occupy_the_event_loop() -> None:
    loop_thread = threading.get_ident()

    class WorkerOnlyTokenProvider:
        def resolve_access_token(self, model_config: object) -> str:
            del model_config
            if threading.get_ident() == loop_thread:
                raise RuntimeError("credential lookup occupied the event loop")
            return "test-token"

    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=WorkerOnlyTokenProvider(),
        http_client=FakeClaudeCodeHttpClient(_sse_events("ok")),
    )
    result = await _complete(service, [{"role": "user", "content": "hi"}])
    assert isinstance(result, Success)


@pytest.mark.asyncio
async def test_cache_creation_contributes_to_total_input_and_breakdown() -> None:
    events = _sse_events("cached", input_tokens=50, cached_input_tokens=25)
    events[0] = {
        "type": "message_start",
        "message": {
            "usage": {
                "input_tokens": 50,
                "cache_read_input_tokens": 25,
                "cache_creation_input_tokens": 100000,
            }
        },
    }
    result = await _complete(
        _claude_service(FakeClaudeCodeHttpClient(events)),
        [{"role": "user", "content": "hi"}],
    )
    usage = result.unwrap().usage
    assert usage.input_tokens == 100075
    assert usage.cache_write_input_tokens == 100000
    assert usage.cached_input_tokens == 25
    assert usage.total_tokens == 100080


def _tool_reply_events(arguments: str, stop_reason: str) -> list[dict[str, object]]:
    events = _sse_events("", stop_reason=stop_reason)
    events[1:2] = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "call-1",
                "name": "execute_python",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": arguments,
            },
        },
    ]
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["max_tokens", "model_context_window_exceeded"])
async def test_output_limit_keeps_truncated_call_for_length_policy(
    stop_reason: str,
) -> None:
    """A reply cut inside a string literal of its code is not a call, and the
    code it wrote up to the cut is still there to show."""

    raw = '{"code": "kept = 1\\nbody = \\"\\"\\"\\nfirst line\\nsecond'
    result = await _complete(
        _claude_service(FakeClaudeCodeHttpClient(_tool_reply_events(raw, stop_reason))),
        [{"role": "user", "content": "hi"}],
    )
    assert isinstance(result, Success)
    completion = result.unwrap()
    decision = OutputProcessor().assess_success(
        completion.content, completion.usage, completion.finish_reason
    )
    assert decision.finish_reason == "length"
    assert completion.tool_calls == ()
    assert salvage_output_limit_code(completion, tool_name="execute_python") == (
        'kept = 1\nbody = """\nfirst line\nsecond'
    )


def _model_service(
    model_name: str,
    args: dict[str, object],
    http_client: object,
    model_option: ProviderModelOption | None = None,
) -> ClaudeCodeSubscriptionService:
    config = _config()
    model = config.models["claude-subscription"].model_copy(
        update={"model_name": model_name, "args": args}
    )
    return ClaudeCodeSubscriptionService(
        project_provider_config(
            config.model_copy(
                update={"models": {**config.models, "claude-subscription": model}}
            ),
            {},
        ),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=http_client,
        model_option=model_option,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "args", "request_kwargs", "expected"),
    [
        (192_000, {}, {}, 32_000),
        (None, {}, {}, 32_000),
        (8_192, {}, {}, 8_192),
        (192_000, {"max_tokens": 2048}, {}, 2048),
        (192_000, {"max_tokens": 2048}, {"max_tokens": 900}, 900),
    ],
)
async def test_request_carries_the_reply_output_cap_unless_overridden(
    reported: int | None,
    args: dict[str, object],
    request_kwargs: dict[str, object],
    expected: int,
) -> None:
    entry: dict[str, object] = {"id": "claude-new-model"}
    if reported is not None:
        entry["max_tokens"] = reported
    option = parse_models_payload({"data": [entry]})[0]
    client = FakeClaudeCodeHttpClient(_sse_events("ok"))
    result = await _complete(
        _model_service(option.model_name, args, client, option),
        [{"role": "user", "content": "hi"}],
        **request_kwargs,
    )
    assert isinstance(result, Success)
    assert client.payloads[0]["max_tokens"] == expected


@pytest.mark.asyncio
async def test_malformed_native_call_retains_measured_usage() -> None:
    result = await _complete(
        _claude_service(
            FakeClaudeCodeHttpClient(_tool_reply_events("{invalid", "tool_use"))
        ),
        [{"role": "user", "content": "hi"}],
    )
    assert isinstance(result, Success)
    completion = result.unwrap()
    assert completion.malformed_call is not None
    assert completion.malformed_call.arguments == "{invalid"
    assert (
        classify_step_completion(completion, mode=StepMode.NORMAL)
        is StepCompletionShape.MALFORMED_CALL
    )
    assert completion.usage == UsageMetrics(
        input_tokens=10, cached_input_tokens=0, output_tokens=5, total_tokens=15
    )


@pytest.mark.asyncio
async def test_search_uses_selected_auth_file_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_file = tmp_path / "selected-token"
    auth_file.write_text("selected-token", encoding="utf-8")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    loop_thread = threading.get_ident()
    observed: list[tuple[Path | None, int]] = []

    def resolve_token(path: Path | None = None) -> str:
        observed.append((path, threading.get_ident()))
        return path.read_text(encoding="utf-8") if path is not None else "default-token"

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer selected-token"
        return httpx.Response(
            200,
            text='data: {"type":"content_block_start","content_block":{"type":"web_search_tool_result","content":[{"type":"web_search_result","title":"Result","url":"https://example.com"}]}}\n\n',
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.resolve_claude_code_token",
        resolve_token,
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.host_configured_client",
        lambda *_args, **_kwargs: client,
    )
    rows = await claude_code_search(
        ProviderSearchRequest(
            query="q",
            num_results=1,
            model="sonnet",
            auth_file=auth_file,
            egress=host_configured_egress,
        )
    )
    assert rows[0].url == "https://example.com"
    assert observed[0][0] == auth_file
    assert observed[0][1] != loop_thread


@pytest.mark.asyncio
async def test_repeated_completions_reuse_keychain_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        tmp_path / "absent.json",
    )
    reads: list[str] = []

    def keychain(service: str, account: str | None = None) -> str:
        del account
        reads.append(service)
        return json.dumps({"claudeAiOauth": {"accessToken": "cached-keychain-token"}})

    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.read_macos_keychain_password",
        keychain,
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        http_client=FakeClaudeCodeHttpClient(_sse_events("ok")),
    )
    for _ in range(2):
        assert isinstance(
            await _complete(service, [{"role": "user", "content": "hi"}]), Success
        )
    assert len(reads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["max_tokens", "model_context_window_exceeded"])
async def test_empty_output_limit_reaches_canonical_length_policy(
    stop_reason: str,
) -> None:
    result = await _complete(
        _claude_service(
            FakeClaudeCodeHttpClient(_sse_events("", stop_reason=stop_reason))
        ),
        [{"role": "user", "content": "hi"}],
    )
    assert isinstance(result, Success)
    completion = result.unwrap()
    decision = OutputProcessor().assess_success(
        completion.content, completion.usage, completion.finish_reason
    )
    assert decision.finish_reason == "length"


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True])
async def test_registered_inference_and_search_share_and_invalidate_keychain_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepared: bool,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    package = next(
        package
        for package in builtin_plugin_package_snapshot()
        if str(package.manifest.name) == "claude-code-provider"
    )
    identity = PluginModulePackage(
        name=package.manifest.name,
        content_digest=package.content_digest,
        root=package.root,
    )
    credentials_module = await anyio.to_thread.run_sync(
        PLUGIN_MODULE_LOADER.load_module, identity, "credentials"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    reads: list[str] = []

    def keychain(service: str, account: str | None = None) -> str:
        del service, account
        token = f"keychain-token-{len(reads)}"
        reads.append(token)
        return json.dumps({"claudeAiOauth": {"accessToken": token}})

    monkeypatch.setattr(
        credentials_module,
        "read_macos_keychain_password",
        keychain,
    )
    tokens: list[str] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        assert str(request.url) == ANTHROPIC_MESSAGES_URL
        tokens.append(request.headers["Authorization"])
        payload = json.loads(request.content)
        if payload.get("tools"):
            if tokens[-1] == "Bearer keychain-token-0":
                return httpx.Response(401, request=request)
            return httpx.Response(
                200,
                text='data: {"type":"content_block_start","content_block":{"type":"web_search_tool_result","content":[{"type":"web_search_result","title":"Result","url":"https://example.com"}]}}\n\n',
                request=request,
            )
        body = "".join(
            "data: " + json.dumps(event) + "\n\n" for event in _sse_events("ok")
        )
        return httpx.Response(
            200,
            text=body,
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    # A lazy factory import can retain a patched constructor after teardown.
    # Intercept requests so the registered factory and transport stay real.
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    spec = build_test_provider_registry().require(
        CLAUDE_CODE_PROVIDER, chain=INSTANCE_CONFIGURATION_CHAIN
    )
    config = project_provider_config(_config(), {})
    service = spec.factory(config, "claude-subscription")
    assert isinstance(
        await _complete(service, [{"role": "user", "content": "hi"}]), Success
    )
    capability = spec.capability_for(CLAUDE_CODE_PROVIDER)
    search = capability.search_executor
    api_base = None
    if prepared:
        assert capability.search_credential_preparer is not None
        materialized = await capability.search_credential_preparer(
            config.models["claude-subscription"]
        )
        search = materialized.executor
        api_base = ANTHROPIC_MESSAGES_URL
    assert search is not None
    rows = await search(
        ProviderSearchRequest(
            query="q",
            num_results=1,
            model="sonnet",
            egress=host_configured_egress,
            api_base=api_base,
        )
    )
    assert rows[0].url == "https://example.com"
    assert isinstance(
        await _complete(service, [{"role": "user", "content": "hi"}]), Success
    )
    assert tokens == [
        "Bearer keychain-token-0",
        "Bearer keychain-token-0",
        "Bearer keychain-token-1",
        "Bearer keychain-token-1",
    ]
    assert reads == ["keychain-token-0", "keychain-token-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "missing", "cancel_owner"])
async def test_concurrent_credential_requests_join_one_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        tmp_path / "absent.json",
    )
    entered = anyio.Event()
    joined = anyio.Event()
    released = threading.Event()
    reads: list[str] = []

    class JoinedFuture(Future[str | None]):
        def result(self, timeout: float | None = None) -> str | None:
            anyio.from_thread.run_sync(joined.set)
            return super().result(timeout)

    def keychain(service: str, account: str | None = None) -> str | None:
        del account
        reads.append(service)
        anyio.from_thread.run_sync(entered.set)
        released.wait()
        if outcome == "missing":
            return None
        return json.dumps({"claudeAiOauth": {"accessToken": "shared-token"}})

    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.Future", JoinedFuture
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.read_macos_keychain_password",
        keychain,
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        http_client=FakeClaudeCodeHttpClient(_sse_events("ok")),
    )
    results: list[Result[ModelCompletion, ProviderError]] = []
    owner_scope = anyio.CancelScope()

    async def owner() -> None:
        with owner_scope:
            results.append(
                await _complete(service, [{"role": "user", "content": "hi"}])
            )

    async def waiter() -> None:
        results.append(await _complete(service, [{"role": "user", "content": "hi"}]))

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(owner)
            await entered.wait()
            group.start_soon(waiter)
            await joined.wait()
            if outcome == "cancel_owner":
                owner_scope.cancel()
            released.set()
    finally:
        released.set()
    assert len(reads) == 1
    assert len(results) == (1 if outcome == "cancel_owner" else 2)
    assert all(
        isinstance(result, Failure if outcome == "missing" else Success)
        for result in results
    )


@pytest.mark.asyncio
async def test_auth_refusal_during_a_stale_read_uses_the_renewed_sign_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        tmp_path / "absent.json",
    )
    clock = [0.0]
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.time",
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]),
    )
    provider_entered = anyio.Event()
    refuse = anyio.Event()
    refresh_entered = anyio.Event()
    invalidated = anyio.Event()
    refresh_release = threading.Event()
    reads: list[str] = []

    def keychain(service: str, account: str | None = None) -> str:
        del account
        reads.append(service)
        if len(reads) == 2:
            anyio.from_thread.run_sync(refresh_entered.set)
            refresh_release.wait()
            token = "rejected-token"
        else:
            token = "rejected-token" if len(reads) == 1 else "renewed-token"
        return json.dumps({"claudeAiOauth": {"accessToken": token}})

    class ObservedResolver(ClaudeCodeCredentialResolver):
        def invalidate(self, rejected_token: str) -> None:
            super().invalidate(rejected_token)
            anyio.from_thread.run_sync(invalidated.set)

    class RefusalClient:
        def __init__(self) -> None:
            self.tokens: list[str] = []

        async def stream_events(
            self, *, access_token: str, payload: dict[str, object], timeout: float
        ) -> AsyncIterator[dict[str, object]]:
            del payload, timeout
            self.tokens.append(access_token)
            if len(self.tokens) == 2:
                provider_entered.set()
                await refuse.wait()
                request = httpx.Request("POST", ANTHROPIC_MESSAGES_URL)
                response = httpx.Response(401, request=request)
                raise httpx.HTTPStatusError(
                    "rejected", request=request, response=response
                )
            for event in _sse_events("ok"):
                yield event

    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.read_macos_keychain_password",
        keychain,
    )
    client = RefusalClient()
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        http_client=client,
        credentials=ObservedResolver(),
    )
    assert isinstance(
        await _complete(service, [{"role": "user", "content": "hi"}]), Success
    )

    async def rejected_call() -> None:
        result = await _complete(service, [{"role": "user", "content": "hi"}])
        assert isinstance(result, Success)
        assert (
            result.unwrap().prior_attempts[0].code
            is ProviderErrorCode.AUTHENTICATION_FAILED
        )

    async def refreshed_call() -> None:
        assert isinstance(
            await _complete(service, [{"role": "user", "content": "hi"}]), Success
        )

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(rejected_call)
            await provider_entered.wait()
            clock[0] = 60.0
            group.start_soon(refreshed_call)
            await refresh_entered.wait()
            refuse.set()
            await invalidated.wait()
            refresh_release.set()
    finally:
        refresh_release.set()
    assert isinstance(
        await _complete(service, [{"role": "user", "content": "hi"}]), Success
    )
    assert len(reads) == 3
    assert client.tokens[:2] == ["rejected-token", "rejected-token"]
    assert client.tokens[-1] == "renewed-token"
    assert sorted(client.tokens[2:-1]) == ["rejected-token", "renewed-token"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lifetime", [30.0, 60.0])
async def test_keychain_snapshot_refreshes_at_its_bounded_lifetime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lifetime: float,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        tmp_path / "absent.json",
    )
    clock = [0.0]
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.time",
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]),
    )
    reads: list[str] = []

    def keychain(service: str, account: str | None = None) -> str:
        del account
        reads.append(service)
        return json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "cached-token",
                    "expiresAt": lifetime * 1000,
                }
            }
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.credentials.read_macos_keychain_password",
        keychain,
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        http_client=FakeClaudeCodeHttpClient(_sse_events("ok")),
    )
    for moment in [0.0, lifetime - 1.0]:
        clock[0] = moment
        assert isinstance(
            await _complete(service, [{"role": "user", "content": "hi"}]), Success
        )
    assert len(reads) == 1
    clock[0] = lifetime
    assert isinstance(
        await _complete(service, [{"role": "user", "content": "hi"}]), Success
    )
    assert len(reads) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_kind", ["stop", "auth", "payload", "deadline", "one_shot_client"]
)
async def test_local_failures_do_not_count_an_upstream_call(failure_kind: str) -> None:
    class MissingTokenProvider:
        def resolve_access_token(self, model_config: object) -> str:
            del model_config
            raise RuntimeError("local credentials unavailable")

    config = project_provider_config(_config(), {})
    if failure_kind == "one_shot_client":
        model_config = config.models["claude-subscription"].model_copy(
            update={"stream": False}
        )
        config = config.model_copy(
            update={"models": {**config.models, "claude-subscription": model_config}}
        )
    client = FakeClaudeCodeHttpClient(_sse_events("ok"))
    service = ClaudeCodeSubscriptionService(
        config,
        "claude-subscription",
        token_provider=MissingTokenProvider()
        if failure_kind == "auth"
        else FixedTokenProvider("token"),
        http_client=client,
    )
    kwargs: dict[str, object] = {}
    if failure_kind == "stop":
        kwargs["stop"] = 42
    if failure_kind == "payload":
        kwargs["tools"] = "invalid tools"
    result = await service.complete(
        [{"role": "user", "content": "hi"}],
        deadline=LocalDeadline(0.0)
        if failure_kind == "deadline"
        else create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
        request_kwargs=kwargs,
    )
    assert isinstance(result, Failure)
    assert client.payloads == []
    assert result.failure().provider_called is False
    assert result.failure().calls() == ()


@pytest.mark.asyncio
async def test_a_call_withheld_at_the_output_limit_reaches_the_length_policy() -> None:
    # The Messages API withholds a tool call cut at max_tokens: it opens the
    # tool_use block, streams one empty input_json_delta and stops.
    events = _tool_reply_events("", "max_tokens")
    result = await _complete(
        _claude_service(FakeClaudeCodeHttpClient(events)),
        [{"role": "user", "content": "hi"}],
    )
    assert isinstance(result, Success)
    completion = result.unwrap()
    assert len(completion.tool_calls) == 1
    assert completion.tool_calls[0].arguments == {}
    decision = OutputProcessor().assess_success(
        completion.content, completion.usage, completion.finish_reason
    )
    assert decision.finish_reason == "length"
    normalized = completion.model_copy(update={"finish_reason": decision.finish_reason})
    assert (
        classify_step_completion(normalized, mode=StepMode.NORMAL)
        is StepCompletionShape.CUT_AT_LIMIT
    )


def _sse_body(events: list[dict[str, object]]) -> bytes:
    return b"".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
        for event in events
    )


async def _serve_messages(cuts: int) -> tuple[asyncio.Server, int, list[int]]:
    served: list[int] = []
    events = _sse_events("complete")

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        await reader.readexactly(length)
        served.append(len(served))
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        )
        body = _sse_body(events)
        if len(served) <= cuts:
            part = body[: len(body) // 2]
            writer.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            await writer.drain()
            writer.close()
            return
        writer.write(f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], served


async def _serve_connect_proxy() -> tuple[asyncio.Server, int]:
    async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            while data := await source.read(65536):
                sink.write(data)
                await sink.drain()
        except OSError:
            pass
        finally:
            sink.close()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        host, port = request.split()[1].decode().rsplit(":", 1)
        upstream_reader, upstream_writer = await asyncio.open_connection(
            host, int(port)
        )
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(
            pipe(reader, upstream_writer), pipe(upstream_reader, writer)
        )

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


class _ProxiedEgress:
    """The Host egress owner for one endpoint, routed through an upstream proxy."""

    def __init__(self, proxy_port: int) -> None:
        self.policy = DEFAULT_NETWORK_STREAM_POLICY
        self._proxy = TaskEgressUpstreamProxy(endpoint=f"http://127.0.0.1:{proxy_port}")

    def open_http(
        self, head: NetworkHttpRequestHead, body: AsyncIterator[bytes]
    ) -> AbstractAsyncContextManager[NetworkHttpExchange]:
        return stream_http(
            head,
            body,
            policy=self.policy,
            environment=host_process_egress_environment(),
            addresses=("127.0.0.1",),
            proxy=self._proxy,
        )


async def _proxied_service(
    cuts: int, monkeypatch: pytest.MonkeyPatch
) -> tuple[ClaudeCodeSubscriptionService, list[int], tuple[asyncio.Server, ...]]:
    origin, origin_port, served = await _serve_messages(cuts)
    proxy, proxy_port = await _serve_connect_proxy()
    monkeypatch.setattr(
        claude_code_module,
        "ANTHROPIC_MESSAGES_URL",
        f"http://127.0.0.1:{origin_port}/v1/messages",
    )
    egress = _ProxiedEgress(proxy_port)
    service = _claude_service(
        claude_code_module.HttpxClaudeCodeMessagesClient(lambda endpoint: egress)  # type: ignore[arg-type,return-value]
    )
    return service, served, (origin, proxy)


async def _close(*servers: asyncio.Server) -> None:
    for server in servers:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_a_stream_cut_on_the_proxy_route_is_a_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, served, servers = await _proxied_service(1, monkeypatch)
    try:
        result = await _complete(service, [{"role": "user", "content": "hello"}])
    finally:
        await _close(*servers)
    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.code is ProviderErrorCode.TRANSPORT_FAILED
    assert failure.context["cause_type"] == "httpx.RemoteProtocolError"
    assert failure.context["details"]
    assert served == [0]


@pytest.mark.asyncio
async def test_a_cut_stream_is_retried_to_its_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, served, servers = await _proxied_service(1, monkeypatch)
    retrying = RetryWrappedLLMService(
        service, RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0)
    )
    try:
        result = await _complete(retrying, [{"role": "user", "content": "hello"}])
    finally:
        await _close(*servers)
    assert isinstance(result, Success)
    assert result.unwrap().content == "complete"
    assert served == [0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [176000, None])
async def test_registered_discovery_carries_limit_to_inference(
    monkeypatch: pytest.MonkeyPatch,
    reported: int | None,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-subscription-token")
    payloads: list[dict[str, object]] = []
    discoveries: list[str] = []

    def discover(
        client: httpx.Client, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        discoveries.append(str(request.url))
        entry: dict[str, object] = {"id": "claude-discovered-model"}
        if reported is not None:
            entry["max_tokens"] = reported
        return httpx.Response(200, json={"data": [entry]}, request=request)

    async def infer(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            text="".join(
                "data: " + json.dumps(event) + "\n\n" for event in _sse_events("ok")
            ),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    monkeypatch.setattr(httpx.Client, "send", discover)
    monkeypatch.setattr(httpx.AsyncClient, "send", infer)
    spec = build_test_provider_registry().require(
        CLAUDE_CODE_PROVIDER, chain=INSTANCE_CONFIGURATION_CHAIN
    )
    lister = spec.capability_for(CLAUDE_CODE_PROVIDER).model_lister
    assert lister is not None
    discovered = await anyio.to_thread.run_sync(
        lister, ProviderModelListRequest(provider=CLAUDE_CODE_PROVIDER)
    )
    config = _config()
    model = config.models["claude-subscription"].model_copy(
        update={"model_name": discovered.models[0].model_name}
    )
    service = spec.factory(
        project_provider_config(
            config.model_copy(update={"models": {"claude-subscription": model}}), {}
        ),
        "claude-subscription",
    )
    for _ in range(2):
        result = await _complete(service, [{"role": "user", "content": "hi"}])
        assert isinstance(result, Success)
    assert len(discoveries) == 1
    assert [payload["max_tokens"] for payload in payloads] == [
        min(reported or 32_000, 32_000)
    ] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("reported", "expected"), [(192_000, 5_000), (3_000, 3_000)])
async def test_configured_reply_cap_is_lowered_to_a_smaller_model_maximum(
    reported: int, expected: int
) -> None:
    option = parse_models_payload(
        {"data": [{"id": "claude-new-model", "max_tokens": reported}]}
    )[0]
    base = _config()
    config = base.model_copy(
        update={
            "runtime": base.runtime.model_copy(
                update={
                    "execution": base.runtime.execution.model_copy(
                        update={"max_output_tokens": 5_000}
                    )
                }
            )
        }
    )
    model = config.models["claude-subscription"].model_copy(
        update={"model_name": option.model_name}
    )
    client = FakeClaudeCodeHttpClient(_sse_events("ok"))
    service = ClaudeCodeSubscriptionService(
        project_provider_config(
            config.model_copy(update={"models": {"claude-subscription": model}}), {}
        ),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=client,
        model_option=option,
    )
    result = await _complete(service, [{"role": "user", "content": "hi"}])
    assert isinstance(result, Success)
    assert client.payloads[0]["max_tokens"] == expected
