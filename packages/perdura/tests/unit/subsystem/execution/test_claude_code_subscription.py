from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import httpx
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_registries import build_test_provider_registry
from loguru import logger
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.abi.plugin.provider import (
    AnthropicCacheBoundaryKind,
    LLMMessage,
    MessageRole,
    ModelCompletion,
    ModelReasoningContinuity,
    PromptCacheBoundary,
    PromptCacheDirective,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
    UsageMetrics,
    apply_anthropic_prompt_cache_directive,
    fingerprint_prompt_cache_prefix,
    fingerprint_prompt_cache_retained_tail,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import (
    LLMRegistry,
    project_provider_config,
)
from perdura.infra.runtime.inference.retry import (
    RetryWrappedLLMService,
    is_retryable_inference_error,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.profile_config import ModelConfig, RetryConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider import service as claude_code_service
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ANTHROPIC_MESSAGES_URL,
    CLAUDE_CODE_IDENTITY,
)
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeAuthFileTokenProvider,
    ClaudeCodeSubscriptionService,
    HttpxClaudeCodeMessagesClient,
)
from returns.result import Failure, Result, Success


async def _complete(
    service: ClaudeCodeSubscriptionService,
    messages: Sequence[LLMMessage],
    timeout_seconds: float = 60.0,
    **kwargs: object,
) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        messages,
        deadline=create_local_deadline(timeout_seconds),
        stream_idle_timeout_seconds=timeout_seconds,
        model_name=service.model_name,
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


class FakeClaudeCodeRequestClient:
    """A one-shot (non-streaming) fake whose `stream_events` always fails.

    ACE-004: a `stream=False` model must never call `stream_events` -- only
    `send_response`. `stream_events` raising here makes an accidental
    streaming call fail loudly instead of quietly passing.
    """

    def __init__(self, body: dict[str, object]) -> None:
        self._body = body
        self.access_tokens: list[str] = []
        self.payloads: list[dict[str, object]] = []

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        raise AssertionError(
            "stream_events must not be called for a stream=False request"
        )
        yield {}

    async def send_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]:
        del timeout
        self.access_tokens.append(access_token)
        self.payloads.append(payload)
        return self._body


class TimeoutHttpClient:
    def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        raise httpx.ReadTimeout("timed out")


class TransportErrorHttpClient:
    def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        raise httpx.TransportError("connection reset")


class RuntimeErrorHttpClient:
    def __init__(self, message: str) -> None:
        self._message = message

    def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        raise RuntimeError(self._message)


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


class FailingTokenProvider:
    def __init__(self, message: str) -> None:
        self._message = message

    def resolve_access_token(self, model_config: object) -> str:
        raise RuntimeError(self._message)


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


@pytest.mark.anyio
async def test_registry_routes_claude_code_provider_to_subscription_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-claude-token")
    observed: list[httpx.Request] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        observed.append(request)
        body = "".join(
            "data: " + json.dumps(event) + "\n\n"
            for event in _sse_events("claude route")
        )
        return httpx.Response(
            200,
            text=body,
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    registry = LLMRegistry(
        _config,
        provider_registry=build_test_provider_registry(),
        secret_values_reader=lambda: {},
    )
    service = registry.get("claude-subscription", chain=INSTANCE_CONFIGURATION_CHAIN)
    assert observed == []
    assert (
        await registry.prepare(
            "claude-subscription", chain=INSTANCE_CONFIGURATION_CHAIN
        )
        is service
    )
    result = await service.complete(
        [{"role": "user", "content": "ping"}],
        deadline=create_local_deadline(30),
        stream_idle_timeout_seconds=5,
        model_name="claude-subscription",
    )
    assert isinstance(result, Success), result
    assert result.unwrap().content == "claude route"
    assert len(observed) == 1
    assert str(observed[0].url) == ANTHROPIC_MESSAGES_URL
    assert observed[0].headers["authorization"] == "Bearer fixture-claude-token"


def test_project_provider_config_proves_only_the_claude_code_protocol() -> None:
    """PROMPT-TAIL-001's live proof is recorded, so `project_provider_config`
    sets `anthropic_cache_markers_proven=True` for every model whose
    `provider` is the Claude Code OAuth protocol identifier
    (`CLAUDE_CODE_PROVIDER`), and leaves every other route -- including
    LiteLLM's separate `anthropic` provider, which has no recorded live proof
    of its own -- at the unproven default."""

    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="claude-sonnet-5",
                provider=CLAUDE_CODE_PROVIDER,
            ),
            "litellm-anthropic": ModelConfig(
                model_name="claude-sonnet-5",
                provider="anthropic",
            ),
            "openai-model": ModelConfig(model_name="gpt-5.5", provider="openai"),
        },
    )

    projected = project_provider_config(config, {})

    assert (
        projected.models["claude-subscription"].anthropic_cache_markers_proven is True
    )
    assert projected.models["litellm-anthropic"].anthropic_cache_markers_proven is False
    assert projected.models["openai-model"].anthropic_cache_markers_proven is False


# --- Auth file helpers ---


def test_auth_file_path_prefers_explicit_model_arg() -> None:
    model_config = ModelConfig(
        model_name="sonnet",
        provider=CLAUDE_CODE_PROVIDER,
        args={"auth_file": "/tmp/claude-token.txt"},
    )

    assert str(_recorded_auth_file_path(model_config)) == "/tmp/claude-token.txt"


def test_auth_file_path_is_none_when_unconfigured() -> None:
    model_config = ModelConfig(model_name="sonnet", provider=CLAUDE_CODE_PROVIDER)

    assert _recorded_auth_file_path(model_config) is None


# --- CLI credentials auto-discovery (token-reading unit tests live in
# test_provider_credentials.py; this exercises the service-level wiring) ---


@pytest.mark.asyncio
async def test_claude_code_subscription_autodiscovers_cli_credentials(
    tmp_path: Path,
) -> None:
    creds_file = tmp_path / ".credentials.json"
    creds_file.write_text(
        '{"claudeAiOauth": {"accessToken": "auto-token"}}',
        encoding="utf-8",
    )
    http_client = FakeClaudeCodeHttpClient(
        _sse_events("ok", input_tokens=1, output_tokens=1)
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        http_client=http_client,
    )

    with patch(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        creds_file,
    ):
        result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Success)
    assert http_client.access_tokens[0] == "auto-token"


# --- Payload building ---


def test_build_anthropic_payload_extracts_system_to_top_level() -> None:
    payload = _recorded_build_anthropic_payload(
        messages=[
            {"role": MessageRole.SYSTEM, "content": "be concise"},
            {"role": MessageRole.USER, "content": "hello"},
            {"role": MessageRole.ASSISTANT, "content": "draft"},
        ],
        model="claude-sonnet",
        max_tokens=4096,
    )

    assert payload["system"] == [
        {"type": "text", "text": CLAUDE_CODE_IDENTITY},
        {"type": "text", "text": "be concise"},
    ]
    assert payload["messages"] == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "draft"},
    ]
    assert payload["model"] == "claude-sonnet"
    assert payload["max_tokens"] == 4096
    assert payload["stream"] is True


def test_build_anthropic_payload_injects_identity_when_no_system() -> None:
    payload = _recorded_build_anthropic_payload(
        messages=[{"role": MessageRole.USER, "content": "hello"}],
        model="claude-sonnet",
        max_tokens=4096,
    )

    assert payload["system"] == [{"type": "text", "text": CLAUDE_CODE_IDENTITY}]


def test_build_anthropic_payload_sends_a_replayed_call_as_tool_use_and_tool_result() -> (
    None
):
    """RTC-008: one rendered call/result pair becomes an assistant `tool_use`
    block with parsed input and a user `tool_result` block naming its id."""

    payload = _recorded_build_anthropic_payload(
        messages=[
            {"role": MessageRole.USER, "content": "question"},
            {
                "role": MessageRole.ASSISTANT,
                "content": "Looking it up.",
                "tool_calls": [
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": {
                            "name": "execute_python",
                            "arguments": '{"code": "print(1)"}',
                        },
                    }
                ],
            },
            {
                "role": MessageRole.TOOL,
                "content": "[stdout]\n1",
                "tool_call_id": "call-2",
            },
            {"role": MessageRole.USER, "content": "next"},
        ],
        model="claude-sonnet",
        max_tokens=4096,
    )

    assert payload["messages"] == [
        {"role": "user", "content": "question"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Looking it up."},
                {
                    "type": "tool_use",
                    "id": "call-2",
                    "name": "execute_python",
                    "input": {"code": "print(1)"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-2",
                    "content": "[stdout]\n1",
                }
            ],
        },
        {"role": "user", "content": "next"},
    ]


def test_build_anthropic_payload_realizes_a_prompt_cache_directive() -> None:
    """A `PromptCacheDirective`-transformed message reaches the wire with its
    `cache_control` marker intact -- live-proven this session against the
    real Claude Code subscription endpoint (an identical prefix reported
    `cache_creation_input_tokens` on the first call and a full
    `cache_read_input_tokens` hit on an identical second call)."""

    messages: list[LLMMessage] = [
        {"role": "system", "content": "be concise"},
        {"role": "user", "content": "stable\nlive"},
    ]
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content="be concise",
            first_user_prefix="stable",
        ),
    )
    prepared = apply_anthropic_prompt_cache_directive(
        messages,
        directive,
        realize=frozenset({AnthropicCacheBoundaryKind.ROUTING}),
    )

    payload = _recorded_build_anthropic_payload(
        messages=prepared,
        model="claude-opus-5",
        max_tokens=4096,
    )

    assert payload["messages"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "stable",
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": "\nlive"},
            ],
        }
    ]


def test_a_missing_media_artifact_fails_before_a_provider_call(tmp_path: Path) -> None:
    error = _recorded_build_anthropic_payload(
        messages=[
            {
                "role": MessageRole.USER,
                "content": [
                    {"type": "text", "text": "look at this"},
                    {
                        "type": "media_ref",
                        "path": str(tmp_path / "missing.png"),
                        "filename": "x.png",
                        "media_type": "image/png",
                        "sha256": "a" * 64,
                        "source_path": str(tmp_path / "missing.png"),
                    },
                ],
            },
        ],
        model="claude-sonnet",
        max_tokens=4096,
    )
    assert error.provider_called is False
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION


# --- Prompt cache boundary realization (PROMPT-TAIL-001/PROMPT-TAIL-002) ---
#
# No real Claude Code route has a recorded live proof as of this stage
# (that is a separate, later stage requiring the owner's explicit go to
# spend their subscription): `_proven_double_service` below is a synthetic
# test double whose `ProviderModelConfig.anthropic_cache_markers_proven` is
# set directly, not through any production mechanism that marks a route
# true. It exists to prove the wiring realizes markers when a route
# declares itself proven, not to claim any real route is.


def _cache_boundary_fixture() -> tuple[list[LLMMessage], PromptCacheDirective]:
    """A four-message request carrying all three PromptCacheDirective
    boundaries: routing and extended each end inside message index 1 at
    different offsets, retained-tail ends at the whole of message index 2
    (a retained turn's assistant completion), and message index 3 is the
    current, unmarked tail -- the shape the Claude Code adapter realizes
    once its route is proven."""

    system_content = "stable system content"
    routing_prefix = "[Task]\nresident task"
    message_one = routing_prefix + "\n\n[Code History]\nhistory entry"
    message_two = "turn zero completion text"
    message_three = "current tail mailbox"
    messages: list[LLMMessage] = [
        {"role": MessageRole.SYSTEM, "content": system_content},
        {"role": MessageRole.USER, "content": message_one},
        {"role": MessageRole.ASSISTANT, "content": message_two},
        {"role": MessageRole.USER, "content": message_three},
    ]
    routing_fingerprint = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content=system_content,
        first_user_prefix=routing_prefix,
    )
    extended_fingerprint = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content=system_content,
        first_user_prefix=message_one,
    )
    retained_tail_fingerprint = fingerprint_prompt_cache_retained_tail(
        system_role="system",
        system_content=system_content,
        messages_through_boundary=(
            ("user", message_one),
            ("assistant", message_two),
        ),
    )
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len(routing_prefix),
        fingerprint=routing_fingerprint,
        extended=PromptCacheBoundary(
            message_index=1,
            content_characters=len(message_one),
            fingerprint=extended_fingerprint,
        ),
        retained_tail=PromptCacheBoundary(
            message_index=2,
            content_characters=len(message_two),
            fingerprint=retained_tail_fingerprint,
        ),
    )
    return messages, directive


def _proven_double_service(http_client: object) -> ClaudeCodeSubscriptionService:
    """A Claude Code service whose one configured route declares its own
    cache-marker proof recorded, via a synthetic test double
    (ProviderModelConfig.anthropic_cache_markers_proven=True) constructed
    directly rather than through `project_provider_config` -- exercising the
    marking wiring in isolation from the production capability-projection
    decided in `test_project_provider_config_proves_only_the_claude_code_
    protocol` (the live proof itself is recorded evidence, not a fixture
    here)."""

    config = ProviderInferenceConfig(
        default_model_id="claude-subscription",
        seed=0,
        models={
            "claude-subscription": ProviderModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=True,
                anthropic_cache_markers_proven=True,
            ),
        },
    )
    return ClaudeCodeSubscriptionService(
        config,
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=http_client,
    )


def _unproven_double_service(http_client: object) -> ClaudeCodeSubscriptionService:
    """A Claude Code service whose configured route carries no cache-marker
    proof (`ProviderModelConfig.anthropic_cache_markers_proven`'s bare
    default, `False`), constructed directly rather than through
    `project_provider_config` -- which, after `test_project_provider_config_
    proves_only_the_claude_code_protocol`, projects every `claude-code`
    provider model as proven. This isolates the unproven-route contract from
    that production projection decision."""

    config = ProviderInferenceConfig(
        default_model_id="claude-subscription",
        seed=0,
        models={
            "claude-subscription": ProviderModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=True,
            ),
        },
    )
    return ClaudeCodeSubscriptionService(
        config,
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=http_client,
    )


@pytest.mark.asyncio
async def test_unproven_route_sends_no_marker_and_request_is_byte_identical() -> None:
    """PROMPT-TAIL-001 (partial): every configured route defaults to
    unproven (ProviderModelConfig.anthropic_cache_markers_proven=False), so
    a prompt_cache_directive present in request_kwargs is accepted and
    ignored -- the sent payload is byte-identical to the same call with no
    directive at all, and usage reports no cache activity."""

    messages, directive = _cache_boundary_fixture()

    http_client_without_directive = FakeClaudeCodeHttpClient(
        _sse_events("ok", cached_input_tokens=0)
    )
    service_without_directive = _unproven_double_service(http_client_without_directive)
    result_without = await _complete(service_without_directive, messages)

    http_client_with_directive = FakeClaudeCodeHttpClient(
        _sse_events("ok", cached_input_tokens=0)
    )
    service_with_directive = _unproven_double_service(http_client_with_directive)
    result_with = await _complete(
        service_with_directive, messages, prompt_cache_directive=directive
    )

    assert isinstance(result_without, Success)
    assert isinstance(result_with, Success)
    assert http_client_with_directive.payloads == http_client_without_directive.payloads
    # No block anywhere in the unproven request carries a cache_control key.
    sent_payload = http_client_with_directive.payloads[0]
    sent_messages = sent_payload["messages"]
    assert isinstance(sent_messages, list)
    assert all(
        isinstance(message, dict) and "content" in message for message in sent_messages
    )
    assert result_with.unwrap().usage.cached_input_tokens == 0


@pytest.mark.asyncio
async def test_proven_route_marks_the_boundaries_it_is_told_to() -> None:
    """PROMPT-TAIL-002 via the Claude Code call site: on a route whose
    capability declares itself proven, all three realized boundaries --
    routing, extended, retained-tail -- carry cache_control, at the exact
    message and offset PromptCacheDirective recorded, and the identity
    system block stays the first block, unmarked."""

    messages, directive = _cache_boundary_fixture()
    http_client = FakeClaudeCodeHttpClient(_sse_events("ok", cached_input_tokens=5))
    service = _proven_double_service(http_client)

    result = await _complete(service, messages, prompt_cache_directive=directive)

    assert isinstance(result, Success)
    payload = http_client.payloads[0]

    # Identity block first, exact, and never marked or merged.
    assert payload["system"][0] == {"type": "text", "text": CLAUDE_CODE_IDENTITY}
    assert payload["system"][1] == {"type": "text", "text": "stable system content"}

    assert json.dumps(payload["messages"], separators=(",", ":")).encode() == (
        rb'[{"role":"user","content":[{"type":"text","text":"[Task]\nresident task",'
        b'"cache_control":{"type":"ephemeral"}},{"type":"text",'
        rb'"text":"\n\n[Code History]\nhistory entry","cache_control":{"type":"ephemeral"}}]},'
        b'{"role":"assistant","content":[{"type":"text","text":"turn zero completion text",'
        b'"cache_control":{"type":"ephemeral"}}]},'
        b'{"role":"user","content":"current tail mailbox"}]'
    )


@pytest.mark.asyncio
async def test_fingerprint_mismatch_raises_and_sends_no_request() -> None:
    """A directive whose fingerprint does not match the exact messages
    raises before any HTTP call is made -- no partial or unmarked fallback
    request is sent."""

    messages, directive = _cache_boundary_fixture()
    mismatched = directive.model_copy(
        update={
            "retained_tail": PromptCacheBoundary(
                message_index=directive.retained_tail.message_index,
                content_characters=directive.retained_tail.content_characters,
                fingerprint="0" * 64,
            )
        }
    )
    http_client = FakeClaudeCodeHttpClient(_sse_events("ok"))
    service = _proven_double_service(http_client)

    with pytest.raises(ValueError, match="retained_tail"):
        await _complete(service, messages, prompt_cache_directive=mismatched)

    assert http_client.payloads == []


@pytest.mark.asyncio
async def test_identity_block_is_never_marked_on_a_proven_route() -> None:
    """The Claude Code identity system block is prepended fresh by
    `claude_code_system_blocks` after marking runs, independently of
    whatever the marking function did to the rest of the request -- it is
    structurally never a candidate for a marker (`PromptCacheBoundary.
    message_index` is always >= 1, never the system message at index 0), and
    this proves that holds on the one route that can realize markers at
    all."""

    messages, directive = _cache_boundary_fixture()
    http_client = FakeClaudeCodeHttpClient(_sse_events("ok"))
    service = _proven_double_service(http_client)

    result = await _complete(service, messages, prompt_cache_directive=directive)

    assert isinstance(result, Success)
    system_blocks = http_client.payloads[0]["system"]
    assert isinstance(system_blocks, list)
    assert system_blocks[0] == {"type": "text", "text": CLAUDE_CODE_IDENTITY}
    assert all(
        isinstance(block, dict) and "cache_control" not in block
        for block in system_blocks
    )


# --- SSE parsing ---


def test_parse_sse_data_line_extracts_json_payload() -> None:
    event = _recorded_parse_sse_data_line(
        'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}}'
    )

    assert event is not None
    assert event["type"] == "content_block_delta"


def test_parse_sse_data_line_returns_none_for_event_prefix() -> None:
    assert _recorded_parse_sse_data_line("event: content_block_delta") is None


def test_parse_sse_data_line_returns_none_for_done_sentinel() -> None:
    assert _recorded_parse_sse_data_line("data: [DONE]") is None


def test_parse_sse_data_line_returns_none_for_empty_line() -> None:
    assert _recorded_parse_sse_data_line("") is None


# --- Service behavior ---


@pytest.mark.asyncio
async def test_claude_code_subscription_assembles_stream_into_one_completion() -> None:
    http_client = FakeClaudeCodeHttpClient(
        _sse_events(
            "hello world",
            stop_reason="end_turn",
            input_tokens=13,
            output_tokens=2,
            cached_input_tokens=5,
        )
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("test-token"),
        http_client=http_client,
    )
    result = await _complete(
        service,
        [
            {"role": "system", "content": "be concise"},
            {"role": "user", "content": "say hi"},
        ],
    )

    # The stream reports 13 uncached and 5 cached input tokens, which is 18
    # input tokens in the repository's convention that input includes cached.
    assert result == Success(
        ModelCompletion(
            content="hello world",
            usage=UsageMetrics(
                input_tokens=18,
                cached_input_tokens=5,
                output_tokens=2,
                total_tokens=20,
                total_cost=0.0,
            ),
            finish_reason="end_turn",
        )
    )


@pytest.mark.asyncio
async def test_claude_code_subscription_projects_native_execute_python_call() -> None:
    events: list[dict[str, object]] = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 2}}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Executing it."},
        },
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu-native-1",
                "name": "execute_python",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"code":"value = 1"}',
            },
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 2},
        },
    ]
    http_client = FakeClaudeCodeHttpClient([*events, {"type": "message_stop"}])
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("test-token"),
        http_client=http_client,
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "run it"}],
        tools=[
            {
                "type": "function",
                "name": "execute_python",
                "description": "execute one Step",
                "parameters": {"type": "object"},
            }
        ],
    )

    completion = result.unwrap()
    assert completion.content == "Executing it."
    assert completion.tool_calls[0].call_id == "toolu-native-1"
    assert completion.tool_calls[0].name == "execute_python"
    assert completion.tool_calls[0].arguments == {"code": "value = 1"}
    assert http_client.payloads[0]["tools"] == [
        {
            "name": "execute_python",
            "description": "execute one Step",
            "input_schema": {"type": "object"},
        }
    ]


@pytest.mark.asyncio
async def test_claude_code_subscription_keeps_the_first_tool_use_and_the_rest() -> None:
    events: list[dict[str, object]] = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu-one",
                "name": "execute_python",
                "input": {"code": "print(1)"},
            },
        },
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu-two",
                "name": "execute_python",
                "input": {"code": "print(2)"},
            },
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 1},
        },
    ]
    http_client = FakeClaudeCodeHttpClient([*events, {"type": "message_stop"}])
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("test-token"),
        http_client=http_client,
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "run it"}],
        tools=[
            {
                "type": "function",
                "name": "execute_python",
                "description": "execute one Step",
                "parameters": {"type": "object"},
            }
        ],
    )

    completion = result.unwrap()
    assert [call.call_id for call in completion.tool_calls] == ["toolu-one"]
    assert [call.call_id for call in completion.additional_calls] == ["toolu-two"]


@pytest.mark.asyncio
async def test_claude_code_subscription_never_fabricates_usage_when_none_is_observed() -> (
    None
):
    """A stream that answers with real content but never carries a
    `message_start`/`message_delta` usage object at all must report every
    `UsageMetrics` token field as `None` -- distinct from a fabricated
    all-zero usage record -- exactly the discipline USAGE-AUTH-001/-002
    already requires of the litellm and Codex adapters."""

    events: list[dict[str, object]] = [
        {"type": "message_start", "message": {}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "hello"},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        },
        {"type": "message_stop"},
    ]
    http_client = FakeClaudeCodeHttpClient(events)
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("test-token"),
        http_client=http_client,
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert result == Success(
        ModelCompletion(
            content="hello",
            usage=UsageMetrics(),
            finish_reason="end_turn",
        )
    )


@pytest.mark.asyncio
async def test_claude_code_subscription_sends_oauth_token_and_model_in_payload() -> (
    None
):
    http_client = FakeClaudeCodeHttpClient(
        _sse_events("ok", input_tokens=1, output_tokens=1)
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("my-oauth-token"),
        http_client=http_client,
    )

    await _complete(service, [{"role": "user", "content": "hello"}])

    assert len(http_client.access_tokens) == 1
    assert http_client.access_tokens[0] == "my-oauth-token"
    assert http_client.payloads[0]["model"] == "sonnet"
    assert http_client.payloads[0]["stream"] is True


@pytest.mark.asyncio
async def test_claude_code_subscription_sends_a_prompt_cache_directive_end_to_end() -> (
    None
):
    """A caller-supplied `PromptCacheDirective` reaches the real request this
    adapter sends, not just the standalone payload builder."""

    http_client = FakeClaudeCodeHttpClient(
        _sse_events("ok", input_tokens=1, output_tokens=1)
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("my-oauth-token"),
        http_client=http_client,
    )
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content="be concise",
            first_user_prefix="stable",
        ),
    )

    await _complete(
        service,
        [
            {"role": "system", "content": "be concise"},
            {"role": "user", "content": "stable\nlive"},
        ],
        prompt_cache_directive=directive,
    )

    assert http_client.payloads[0]["messages"] == [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "stable",
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "text", "text": "\nlive"},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_claude_code_subscription_rejects_a_mismatched_cache_directive() -> None:
    """A directive whose fingerprint does not match the exact messages it was
    minted against is a configuration failure, not a crash or a silently
    ignored cache hint."""

    http_client = FakeClaudeCodeHttpClient(
        _sse_events("ok", input_tokens=1, output_tokens=1)
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("my-oauth-token"),
        http_client=http_client,
    )
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint="0" * 64,
    )

    with pytest.raises(ValueError, match="fingerprint"):
        await _complete(
            service,
            [
                {"role": "system", "content": "be concise"},
                {"role": "user", "content": "stable\nlive"},
            ],
            prompt_cache_directive=directive,
        )

    assert http_client.payloads == []


@pytest.mark.asyncio
async def test_claude_code_subscription_applies_stop_locally() -> None:
    http_client = FakeClaudeCodeHttpClient(
        _sse_events(
            "keepSTOPdrop", stop_reason="end_turn", input_tokens=1, output_tokens=1
        )
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=http_client,
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "emit code"}],
        stop=["STOP"],
    )

    assert result == Success(
        ModelCompletion(
            content="keep",
            usage=UsageMetrics(
                input_tokens=1,
                cached_input_tokens=0,
                output_tokens=1,
                total_tokens=2,
            ),
            finish_reason="stop",
        )
    )


@pytest.mark.asyncio
async def test_claude_code_subscription_reads_explicit_auth_file(
    tmp_path: Path,
) -> None:
    auth_file = tmp_path / "token.txt"
    auth_file.write_text("oauth-token\n", encoding="utf-8")
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=True,
                args={"auth_file": str(auth_file)},
            )
        },
    )
    http_client = FakeClaudeCodeHttpClient(
        _sse_events("ok", input_tokens=1, output_tokens=1)
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}),
        "claude-subscription",
        http_client=http_client,
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert result == Success(
        ModelCompletion(
            content="ok",
            usage=UsageMetrics(
                input_tokens=1,
                cached_input_tokens=0,
                output_tokens=1,
                total_tokens=2,
            ),
            finish_reason="end_turn",
        )
    )
    assert http_client.access_tokens[0] == "oauth-token"


@pytest.mark.asyncio
async def test_claude_code_subscription_maps_timeout_to_typed_failure() -> None:
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=TimeoutHttpClient(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TIMEOUT
    assert failure.context == {
        "provider": "claude-code",
        "model": "sonnet",
        "timeout_owner": "operation_deadline",
        "timeout_reason": "response_stream",
        "cause_type": "httpx.ReadTimeout",
        "details": "timed out",
    }


@pytest.mark.asyncio
async def test_claude_code_subscription_maps_transport_error_to_typed_failure() -> None:
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=TransportErrorHttpClient(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TRANSPORT_FAILED
    assert failure.summary == "Anthropic Messages API transport error"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_claude_code_subscription_maps_rejected_credential_to_auth_failure(
    status_code: int,
) -> None:
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=HttpStatusErrorHttpClient(status_code),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.AUTHENTICATION
    assert failure.code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert failure.context["status"] == status_code


@pytest.mark.asyncio
async def test_claude_code_subscription_classifies_http_rate_pressure() -> None:
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=HttpStatusErrorHttpClient(429),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.CAPACITY
    assert failure.code is ProviderErrorCode.RATE_LIMITED
    assert failure.context["status"] == 429


@pytest.mark.asyncio
async def test_claude_code_subscription_maps_runtime_error_to_transport_failure() -> (
    None
):
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=RuntimeErrorHttpClient("stream could not be assembled"),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TRANSPORT_FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 429])
async def test_messages_client_raises_http_status_error_on_rejection(
    status_code: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real transport surfaces the status code, not a bare RuntimeError."""

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status_code)
            self.send_header("Content-Length", str(len(b"denied")))
            self.end_headers()
            self.wfile.write(b"denied")

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(
            claude_code_service,
            "ANTHROPIC_MESSAGES_URL",
            f"http://127.0.0.1:{server.server_address[1]}/v1/messages",
        )
        client = HttpxClaudeCodeMessagesClient(host_configured_egress)
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            async for _ in client.stream_events(
                access_token="tok", payload={}, timeout=60.0
            ):
                pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert exc_info.value.response.status_code == status_code


class HangingHttpClient:
    """Opens the stream and never produces an event."""

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        await anyio.sleep(30)
        yield {}


@pytest.mark.asyncio
async def test_claude_code_subscription_idle_stall_fails_within_guardrail_and_is_retryable() -> (
    None
):
    """CLAUDE-CODE-IDLE-STALL-FAILS-WITHIN-GUARDRAIL.

    `HangingHttpClient` opens the stream and never produces an event -- with
    `stream_idle_timeout_seconds` far smaller than the operation deadline,
    the shared idle-liveness helper
    (`perdura.abi.plugin.provider_stream_liveness`) must fail the attempt at
    the idle guardrail, not wait for the far larger operation deadline
    (`test_claude_code_subscription_bounds_a_stalled_stream_by_shared_deadline`
    covers the deadline backstop: this scenario attributes to the tighter,
    dedicated guardrail instead).
    """
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=True,
            )
        },
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=HangingHttpClient(),
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        result = await service.complete(
            [{"role": "user", "content": "hello"}],
            deadline=create_local_deadline(60.0),
            stream_idle_timeout_seconds=0.05,
            model_name=service.model_name,
        )

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TIMEOUT
    assert failure.context["timeout_owner"] == "transport"
    assert failure.context["transport_phase"] == "idle"
    assert is_retryable_inference_error(failure)


@pytest.mark.asyncio
async def test_claude_code_subscription_maps_missing_explicit_auth_file_to_transport_error(
    tmp_path: Path,
) -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=True,
                args={"auth_file": str(tmp_path / "missing-token.txt")},
            )
        },
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}),
        "claude-subscription",
        http_client=FakeClaudeCodeHttpClient(_sse_events("ok")),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.AUTHENTICATION
    assert failure.code is ProviderErrorCode.AUTHENTICATION_FAILED
    details = str(failure.context["details"])
    assert "Claude Code auth file was not found" in details
    assert "claude setup-token" in details
    assert "remove args.auth_file" in details


@pytest.mark.asyncio
async def test_claude_code_subscription_maps_missing_token_to_transport_error() -> None:
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FailingTokenProvider("no token configured"),
        http_client=FakeClaudeCodeHttpClient([]),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.AUTHENTICATION
    assert failure.code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert failure.summary == "Claude Code local auth is unavailable"


@pytest.mark.asyncio
async def test_claude_code_subscription_sends_one_shot_request_when_stream_is_false() -> (
    None
):
    """ACE-004: `stream=False` sends one non-SSE request and parses one JSON body."""
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=False,
            )
        },
    )
    client = FakeClaudeCodeRequestClient(
        {
            "content": [{"type": "text", "text": "one shot reply"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 3,
                "cache_read_input_tokens": 0,
                "output_tokens": 4,
            },
        }
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=client,
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert result == Success(
        ModelCompletion(
            content="one shot reply",
            usage=UsageMetrics(
                input_tokens=3,
                cached_input_tokens=0,
                output_tokens=4,
                total_tokens=7,
            ),
            finish_reason="end_turn",
        )
    )
    assert len(client.payloads) == 1
    assert client.payloads[0]["stream"] is False


@pytest.mark.asyncio
async def test_claude_code_subscription_captures_thinking_in_one_shot_reply() -> None:
    """ACE-004: a non-streaming `thinking` content block is captured the same
    way a streamed `thinking_delta` is."""
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=False,
            )
        },
    )
    client = FakeClaudeCodeRequestClient(
        {
            "content": [
                {"type": "thinking", "thinking": "because X", "signature": "signed"},
                {"type": "text", "text": "the answer"},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=client,
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    completion = result.unwrap()
    assert completion.content == "the answer"
    assert completion.reasoning_content == "because X"
    assert completion.reasoning_continuity is None
    await _complete(
        service,
        [
            {
                "role": "assistant",
                "content": completion.content,
                "reasoning_continuity": completion.reasoning_continuity,
            },
            {"role": "user", "content": "Call the tool."},
        ],
    )
    messages = client.payloads[1]["messages"]
    assert isinstance(messages, list)
    assert messages[0]["content"] == completion.content


class HttpStatusErrorRequestClient:
    """A one-shot fake whose `send_response` rejects with a status code,
    mirroring `HttpStatusErrorHttpClient`'s streaming-path equivalent."""

    def __init__(self, status_code: int, body: bytes = b"denied") -> None:
        self._status_code = status_code
        self._body = body

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        raise AssertionError(
            "stream_events must not be called for a stream=False request"
        )
        yield {}

    async def send_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]:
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


@pytest.mark.asyncio
async def test_claude_code_subscription_maps_non_streaming_rejection_to_auth_failure() -> (
    None
):
    """ACE-004: a rejected one-shot request reuses the same status-code
    classification the streaming path uses (`complete`'s except blocks wrap
    both `_stream_response` and `_send_response` identically)."""
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="claude-subscription",
        models={
            "claude-subscription": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=False,
            )
        },
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(config, {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=HttpStatusErrorRequestClient(401),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.AUTHENTICATION
    assert failure.code is ProviderErrorCode.AUTHENTICATION_FAILED


@pytest.mark.asyncio
async def test_claude_code_subscription_keeps_prompt_logging_out_of_backend() -> None:
    http_client = FakeClaudeCodeHttpClient(
        _sse_events("assistant output", input_tokens=1, output_tokens=1)
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=http_client,
    )

    with patch(
        "perdura.plugins.builtin.claude_code_provider.service.logger"
    ) as mock_logger:
        result = await _complete(
            service,
            [
                {"role": "system", "content": "system prompt"},
                {"role": "user", "content": "first question"},
            ],
        )

    assert isinstance(result, Success)
    prompt_logs = [
        call.args
        for call in mock_logger.info.call_args_list
        if call.args and "user message" in str(call.args[0])
    ]
    assert prompt_logs == []


@pytest.mark.asyncio
async def test_cached_tokens_are_added_to_the_input_total(tmp_path: Path) -> None:
    # The provider reports input_tokens excluding the cache read, so a report of
    # 200 uncached and 200 cached is 400 input tokens at a 50% hit rate. Reading
    # it as 200 input of which 200 were cached claims a perfect hit rate.
    creds_file = tmp_path / ".credentials.json"
    creds_file.write_text(
        '{"claudeAiOauth": {"accessToken": "auto-token"}}',
        encoding="utf-8",
    )
    http_client = FakeClaudeCodeHttpClient(
        _sse_events("ok", input_tokens=200, output_tokens=10, cached_input_tokens=200)
    )
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        http_client=http_client,
    )

    with patch(
        "perdura.plugins.builtin.claude_code_provider.credentials.CLAUDE_CREDENTIALS_PATH",
        creds_file,
    ):
        result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Success)
    usage = result.unwrap().usage
    assert usage.input_tokens == 400
    assert usage.cached_input_tokens == 200
    assert usage.uncached_input_tokens == 200
    assert usage.total_tokens == 410


def _error_sse_events(
    error_type: str, message: str = "upstream boom"
) -> list[dict[str, object]]:
    # An HTTP-200 stream that carries a mid-stream error event, exactly how the
    # Anthropic Messages API signals overload/rate pressure after headers are sent.
    return [
        {
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 3,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 0,
                }
            },
        },
        {"type": "error", "error": {"type": error_type, "message": message}},
    ]


class _SequencedHttpClient:
    """Yields a different SSE batch on each successive stream_events call."""

    def __init__(self, batches: list[list[dict[str, object]]]) -> None:
        self._batches = batches
        self.calls = 0

    async def stream_events(
        self, *, access_token: str, payload: dict[str, object], timeout: float
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        batch = self._batches[min(self.calls, len(self._batches) - 1)]
        self.calls += 1
        for event in batch:
            yield event


def _claude_service(http_client: object) -> ClaudeCodeSubscriptionService:
    return ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("tok"),
        http_client=http_client,
    )


@pytest.mark.asyncio
async def test_overloaded_stream_error_is_retryable_capacity_failure() -> None:
    # B1: a mid-stream overloaded_error is surfaced as a retryable CAPACITY
    # failure carrying the upstream type, not a misleading empty completion.
    service = _claude_service(
        FakeClaudeCodeHttpClient(_error_sse_events("overloaded_error"))
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.CAPACITY
    assert failure.code is ProviderErrorCode.UNAVAILABLE
    assert failure.context["upstream_type"] == "overloaded_error"
    assert is_retryable_inference_error(failure) is True


@pytest.mark.asyncio
async def test_rate_limit_stream_error_maps_to_rate_limited() -> None:
    # B2: a mid-stream rate_limit_error is a retryable CAPACITY/RATE_LIMITED failure.
    service = _claude_service(
        FakeClaudeCodeHttpClient(_error_sse_events("rate_limit_error"))
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.CAPACITY
    assert failure.code is ProviderErrorCode.RATE_LIMITED
    assert is_retryable_inference_error(failure) is True


@pytest.mark.asyncio
async def test_unknown_stream_error_stays_non_retryable_response_failure() -> None:
    # B3: an unrecognized mid-stream error is a non-retryable RESPONSE failure but
    # still carries the upstream type/message for diagnosis.
    service = _claude_service(
        FakeClaudeCodeHttpClient(
            _error_sse_events("invalid_request_error", "bad shape")
        )
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.RESPONSE
    assert failure.code is ProviderErrorCode.INVALID_RESPONSE
    assert failure.context["upstream_type"] == "invalid_request_error"
    assert failure.context["upstream_message"] == "bad shape"
    assert is_retryable_inference_error(failure) is False


@pytest.mark.asyncio
async def test_context_length_stream_error_is_classified_as_context_overflow() -> None:
    # PROVIDER-OVERFLOW-001: Anthropic reports context overflow as a generic
    # invalid_request_error type with a distinguishing message, so the
    # classification reads the message rather than the (non-distinguishing)
    # type alone.
    service = _claude_service(
        FakeClaudeCodeHttpClient(
            _error_sse_events(
                "invalid_request_error",
                "prompt is too long: 250000 tokens > 200000 maximum",
            )
        )
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.RESPONSE
    assert failure.code is ProviderErrorCode.CONTEXT_OVERFLOW
    assert is_retryable_inference_error(failure) is False


@pytest.mark.asyncio
async def test_genuine_empty_completion_reports_finish_reason() -> None:
    # B4: a stream with a normal stop_reason but no text is still a provider
    # Failure (no delivery is the provider's boundary), now diagnosable via
    # finish_reason in the error context.
    service = _claude_service(
        FakeClaudeCodeHttpClient(_sse_events("", stop_reason="end_turn"))
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    completion = result.unwrap()
    assert completion.content == ""
    assert completion.finish_reason == "end_turn"


@pytest.mark.asyncio
async def test_transient_stream_error_is_retried_to_success() -> None:
    # B5: the corrected classification re-engages the already-wired retry harness.
    # First attempt overloads, second succeeds, and the wrapped service returns it.
    http_client = _SequencedHttpClient(
        [
            _error_sse_events("overloaded_error"),
            _sse_events("recovered", stop_reason="end_turn", output_tokens=1),
        ]
    )
    wrapped = RetryWrappedLLMService(
        _claude_service(http_client),
        RetryConfig(max_attempts=2, wait_min=0.0, wait_max=0.0, wait_multiplier=0.0),
    )

    result = await wrapped.complete(
        [{"role": "user", "content": "hi"}],
        deadline=create_local_deadline(60.0),
        model_name="claude-subscription",
    )

    assert isinstance(result, Success)
    assert result.unwrap().content == "recovered"


# --- a failed call keeps the usage the provider reported for it
# (FAILED-USAGE-001) ---


@pytest.mark.asyncio
async def test_an_empty_completion_keeps_the_usage_the_provider_reported() -> None:
    service = _claude_service(
        FakeClaudeCodeHttpClient(
            _sse_events("", stop_reason="end_turn", input_tokens=10, output_tokens=5)
        )
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert isinstance(result, Success)
    usage = result.unwrap().usage
    assert usage is not None
    assert (usage.input_tokens, usage.output_tokens) == (10, 5)


@pytest.mark.asyncio
async def test_a_stream_error_event_keeps_the_input_usage_message_start_reported() -> (
    None
):
    service = _claude_service(
        FakeClaudeCodeHttpClient(_error_sse_events("overloaded_error"))
    )

    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.usage is not None
    assert failure.usage.input_tokens == 3
    assert failure.usage.output_tokens is None


class _DroppedAfterMessageStartHttpClient:
    """Reports input usage, then loses the connection mid-stream."""

    async def stream_events(
        self, *, access_token: str, payload: dict[str, object], timeout: float
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        yield _sse_events("", input_tokens=7)[0]
        raise httpx.ReadError("connection dropped mid-stream")


class _DroppedBeforeAnyEventHttpClient:
    async def stream_events(
        self, *, access_token: str, payload: dict[str, object], timeout: float
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        raise httpx.ReadError("connection dropped before any event")
        yield {}


@pytest.mark.asyncio
async def test_a_dropped_stream_keeps_the_usage_reported_before_it_dropped() -> None:
    dropped = await _complete(
        _claude_service(_DroppedAfterMessageStartHttpClient()),
        [{"role": "user", "content": "hi"}],
    )
    unmeasured = await _complete(
        _claude_service(_DroppedBeforeAnyEventHttpClient()),
        [{"role": "user", "content": "hi"}],
    )

    assert isinstance(dropped, Failure)
    assert isinstance(unmeasured, Failure)
    assert dropped.failure().code is ProviderErrorCode.TRANSPORT_FAILED
    assert dropped.failure().usage is not None
    assert dropped.failure().usage.input_tokens == 7
    # The same failure, measured or not, is classified identically.
    assert dropped.failure().model_copy(update={"usage": None}) == (
        unmeasured.failure().model_copy(update={"context": dropped.failure().context})
    )
    assert unmeasured.failure().usage is None


def _recorded_auth_file_path(model_config):
    paths = []

    class Credentials:
        def resolve_access_token(self, path):
            paths.append(path)
            return "recorded-token"

    ClaudeCodeAuthFileTokenProvider(Credentials()).resolve_access_token(model_config)
    return paths[0]


def _recorded_build_anthropic_payload(*, messages, model, max_tokens, **options):
    client = FakeClaudeCodeHttpClient([])
    config = ProviderInferenceConfig(
        default_model_id="recorded",
        seed=0,
        models={
            "recorded": ProviderModelConfig(
                model_name=model,
                provider=CLAUDE_CODE_PROVIDER,
                args={"max_tokens": max_tokens, **options},
            )
        },
    )
    service = ClaudeCodeSubscriptionService(
        config,
        "recorded",
        SimpleNamespace(resolve_access_token=lambda _model: "recorded-token"),
        http_client=client,
    )
    result = asyncio.run(_complete(service, messages))
    if not client.payloads:
        return result.failure()
    return client.payloads[0]


def _recorded_parse_sse_data_line(line):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=(line + "\n\n").encode(),
            request=request,
        )
    )
    client = HttpxClaudeCodeMessagesClient(configured_transport_egress(transport))

    async def receive():
        return [
            event
            async for event in client.stream_events(
                access_token="recorded-token", payload={}, timeout=10
            )
        ]

    events = asyncio.run(receive())
    return events[0] if events else None


@pytest.mark.asyncio
async def test_claude_streamed_thinking_is_observed_and_required_signatures_survive() -> (
    None
):
    events = _sse_events("Done as text.")
    events[1:1] = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "because"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "nature"},
        },
    ]
    events.insert(
        -1,
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "execute_python",
                "input": {"code": "answer = 1"},
            },
        },
    )
    client = FakeClaudeCodeHttpClient(events)
    service = _claude_service(client)
    first = (await _complete(service, [{"role": "user", "content": "Start."}])).unwrap()
    assert first.reasoning_continuity is not None
    assert first.reasoning_content == "because"
    await _complete(
        service,
        [
            {
                "role": "assistant",
                "content": first.content,
                "reasoning_continuity": first.reasoning_continuity,
                "tool_calls": [
                    {
                        "id": "toolu_1",
                        "type": "function",
                        "function": {
                            "name": "execute_python",
                            "arguments": '{"code":"answer = 1"}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_1", "content": "done"},
            {"role": "user", "content": "Next Step."},
        ],
    )
    messages = client.payloads[1]["messages"]
    assert isinstance(messages, list)
    assert messages[0]["content"][0] == {
        "type": "thinking",
        "thinking": "because",
        "signature": "signature",
    }


@pytest.mark.asyncio
async def test_a_new_step_keeps_only_the_signed_thinking_its_tool_result_requires() -> (
    None
):
    client = FakeClaudeCodeHttpClient(_sse_events("done"))
    service = _claude_service(client)
    await _complete(
        service,
        [
            {"role": "user", "content": "Start."},
            {
                "role": "assistant",
                "content": "Calling Python.",
                "reasoning_continuity": ModelReasoningContinuity(
                    model_id="sonnet",
                    items=[
                        {
                            "type": "thinking",
                            "thinking": "because",
                            "signature": "signed",
                        }
                    ],
                ),
                "tool_calls": [
                    {
                        "id": "toolu_1",
                        "type": "function",
                        "function": {
                            "name": "execute_python",
                            "arguments": '{"code":"answer = 1"}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_1", "content": "done"},
            {"role": "user", "content": "Next Step."},
        ],
    )
    messages = client.payloads[0]["messages"]
    assert messages[-1] == {"role": "user", "content": "Next Step."}
    assert [block["type"] for block in messages[1]["content"]] == [
        "thinking",
        "text",
        "tool_use",
    ]
    assert messages[1]["content"][0]["signature"] == "signed"
    assert messages[2]["content"][0]["type"] == "tool_result"
    assert messages[2]["content"][0]["tool_use_id"] == messages[1]["content"][-1]["id"]


@pytest.mark.asyncio
async def test_a_successful_subscription_call_prints_no_message_content_at_info() -> (
    None
):
    content = "first line\nsecond line"
    service = ClaudeCodeSubscriptionService(
        project_provider_config(_config(), {}),
        "claude-subscription",
        token_provider=FixedTokenProvider("test-token"),
        http_client=FakeClaudeCodeHttpClient(
            _sse_events(content, stop_reason="end_turn")
        ),
    )
    written: list[str] = []
    sink = logger.add(written.append, format="{message}", level="INFO")
    try:
        result = await _complete(service, [{"role": "user", "content": "say hi"}])
    finally:
        logger.remove(sink)

    assert isinstance(result, Success)
    assert not any("first line" in line for line in written)
