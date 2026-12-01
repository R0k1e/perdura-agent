from __future__ import annotations

import string
from collections.abc import AsyncGenerator, AsyncIterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ChatSdkStream
from perdura.abi.plugin.media_delivery import MEDIA_HISTORY_KEY
from perdura.abi.plugin.provider import (
    PROMPT_SESSION_ID_KEY,
    AnthropicCacheBoundaryKind,
    LLMMessage,
    ModelCompletion,
    PromptCacheDirective,
    ProviderModelConfig,
    apply_anthropic_prompt_cache_directive,
    derive_prompt_cache_key,
    fingerprint_prompt_cache_prefix,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
)
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import (
    OPENAI_CODEX_PROVIDER,
)
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesEvent,
    CodexSubscriptionService,
)

_MESSAGES: tuple[LLMMessage, ...] = (
    {"role": "system", "content": "Keep the answer exact."},
    {"role": "user", "content": "Return the completion."},
)
_CONTENT = "complete output"


class _TokenProvider:
    def resolve_access_token(self, model_config: ProviderModelConfig) -> str:
        del model_config
        return "test-token"

    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token="test-token")


class _CodexTransport:
    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del url, access_token, account_id, timeout, session_id
        self.payloads.append(payload)
        yield CodexResponsesEvent(
            event="response.output_text.delta",
            data={"delta": "complete "},
        )
        yield CodexResponsesEvent(
            event="response.output_text.delta",
            data={"delta": "output"},
        )
        yield CodexResponsesEvent(
            event="response.completed",
            data={
                "response": {
                    "usage": {
                        "input_tokens": 5,
                        "output_tokens": 2,
                        "total_tokens": 7,
                    }
                }
            },
        )


class _RecordingCodexTransport:
    """Captures the exact URL each Codex request reached, and nothing else.

    ACE-001: a configured `ProviderModelConfig.api_base` is the address Codex
    requests reach, not the hardcoded `OPENAI_CODEX_RESPONSES_BASE_URL`
    default that `args.get("base_url", ...)` used to fall through to.
    """

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del access_token, account_id, payload, timeout, session_id
        self.urls.append(url)
        yield CodexResponsesEvent(
            event="response.completed",
            data={
                "response": {
                    "output_text": _CONTENT,
                    "usage": {
                        "input_tokens": 5,
                        "output_tokens": 2,
                        "total_tokens": 7,
                    },
                }
            },
        )


@pytest.mark.asyncio
async def test_codex_service_requests_the_configured_api_base_not_the_hardcoded_default() -> (
    None
):
    """ACE-001: `_responses_url` reads `ProviderModelConfig.api_base`.

    Before the fix, this reached `args.get("base_url", OPENAI_CODEX_RESPONSES_BASE_URL)`
    -- an untyped shadow key no CLI flag ever populates -- so a configured
    `api_base` was silently ignored and every request fell back to the
    hardcoded default, which is exactly the live incident this regression
    test reproduces through the service's real public boundary (`complete`).
    """
    configured_base = "https://api.example-relay.test/v1"
    config = project_provider_config(
        ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="codex",
            models={
                "codex": ModelConfig(
                    model_name="gpt-5.5",
                    provider=OPENAI_CODEX_PROVIDER,
                    api_base=configured_base,
                    stream=True,
                ),
            },
        ),
        {},
    )
    transport = _RecordingCodexTransport()
    service = CodexSubscriptionService(
        config,
        "codex",
        client=transport,
        credentials_provider=_TokenProvider(),
    )

    result = await service.complete(
        _MESSAGES,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name="codex",
    )

    result.unwrap()
    assert transport.urls == [f"{configured_base}/responses"]


class _ClaudeTransport:
    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, timeout
        self.payloads.append(payload)
        yield {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 5, "output_tokens": 0}},
        }
        yield {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "complete "},
        }
        yield {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "output"},
        }
        yield {
            "type": "message_delta",
            "delta": {"stop_reason": "stop", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        }
        yield {"type": "message_stop"}


class _LiteLLMStream:
    def __init__(self) -> None:
        self._chunks = ("complete ", "output")
        self._index = 0

    def __aiter__(self) -> _LiteLLMStream:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        content = self._chunks[self._index]
        self._index += 1
        finish_reason = "stop" if self._index == len(self._chunks) else None
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=content),
                    finish_reason=finish_reason,
                )
            ],
            usage=None,
        )


class _LiteLLMUsageStream:
    def __init__(self) -> None:
        self._chunks = (
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="complete "),
                        finish_reason=None,
                    )
                ],
                usage=None,
            ),
            SimpleNamespace(choices=[], usage=None),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="output"),
                        finish_reason="stop",
                    )
                ],
                usage=None,
            ),
            SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(
                    input_tokens=5,
                    output_tokens=2,
                    total_tokens=7,
                ),
            ),
        )
        self._index = 0

    def __aiter__(self) -> _LiteLLMUsageStream:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


def _config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="litellm",
        models={
            "litellm": ModelConfig(
                model_name="test-model",
                provider="openai",
                stream=True,
            ),
            "codex": ModelConfig(
                model_name="gpt-5.5",
                provider=OPENAI_CODEX_PROVIDER,
                # This fixture backs the streaming (SSE) fakes below
                # (`_CodexTransport`/`_ClaudeTransport`); the Codex
                # subscription gateway has no non-streaming reply mode, so
                # `stream=False` is a construction-time configuration error
                # for this provider rather than a scenario exercised here.
                stream=True,
            ),
            "claude": ModelConfig(
                model_name="sonnet",
                provider=CLAUDE_CODE_PROVIDER,
                stream=True,
            ),
        },
    )


@pytest.mark.asyncio
async def test_the_claude_code_route_sends_the_same_request_either_way() -> None:
    """SESSION-004: only the Codex and Responses routes were measured, so the
    Claude Code route sends exactly what it sent before whether or not the
    caller named a conversation -- the neutral key reaches neither its payload
    nor, through it, the wire."""

    config = project_provider_config(_config(), {})
    transport = _ClaudeTransport()
    service = ClaudeCodeSubscriptionService(
        config,
        "claude",
        token_provider=_TokenProvider(),
        http_client=transport,
    )

    for request_kwargs in (
        {PROMPT_SESSION_ID_KEY: "perdura:v1:conversation"},
        {},
    ):
        (
            await service.complete(
                _MESSAGES,
                deadline=create_local_deadline(60.0),
                stream_idle_timeout_seconds=60.0,
                model_name="claude",
                request_kwargs=request_kwargs,
            )
        ).unwrap()

    named_payload, unnamed_payload = transport.payloads
    assert named_payload == unnamed_payload


@pytest.mark.asyncio
async def test_provider_adapters_return_one_nonduplicated_completion_for_same_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = project_provider_config(_config(), {})
    codex_transport = _CodexTransport()
    claude_transport = _ClaudeTransport()
    litellm_calls: list[dict[str, object]] = []

    async def _litellm_completion(**kwargs: object) -> ChatSdkStream[SimpleNamespace]:
        litellm_calls.append(kwargs)
        return ChatSdkStream(_LiteLLMStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _litellm_completion,
    )
    services = (
        LiteLLMService(config, "litellm"),
        CodexSubscriptionService(
            config,
            "codex",
            client=codex_transport,
            credentials_provider=_TokenProvider(),
        ),
        ClaudeCodeSubscriptionService(
            config,
            "claude",
            token_provider=_TokenProvider(),
            http_client=claude_transport,
        ),
    )

    completions = [
        (
            await service.complete(
                _MESSAGES,
                deadline=create_local_deadline(60.0),
                stream_idle_timeout_seconds=60.0,
                model_name=service.model_name,
            )
        ).unwrap()
        for service in services
    ]

    assert all(isinstance(completion, ModelCompletion) for completion in completions)
    assert [completion.content for completion in completions] == [_CONTENT] * 3
    assert all(completion.content.count(_CONTENT) == 1 for completion in completions)
    assert len(litellm_calls) == 1
    assert litellm_calls[0]["messages"] == list(_MESSAGES)
    assert len(codex_transport.payloads) == 1
    assert codex_transport.payloads[0]["instructions"] == _MESSAGES[0]["content"]
    assert codex_transport.payloads[0]["input"] == [_MESSAGES[1]]
    assert len(claude_transport.payloads) == 1
    assert claude_transport.payloads[0]["system"] == [
        {
            "type": "text",
            "text": "You are Claude Code, Anthropic's official CLI for Claude.",
        },
        {"type": "text", "text": _MESSAGES[0]["content"]},
    ]
    assert claude_transport.payloads[0]["messages"] == [_MESSAGES[1]]


@pytest.mark.asyncio
async def test_litellm_stream_accepts_usage_only_terminal_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = project_provider_config(_config(), {})
    service = LiteLLMService(config, "litellm")
    calls: list[dict[str, object]] = []

    async def _litellm_completion(**kwargs: object) -> ChatSdkStream[SimpleNamespace]:
        calls.append(kwargs)
        return ChatSdkStream(_LiteLLMUsageStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _litellm_completion,
    )

    result = await service.complete(
        _MESSAGES,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=service.model_name,
    )

    completion = result.unwrap()
    assert completion.content == _CONTENT
    assert completion.finish_reason == "stop"
    assert completion.usage.input_tokens == 5
    assert completion.usage.output_tokens == 2
    assert completion.usage.total_tokens == 7
    assert len(calls) == 1
    assert calls[0]["stream_options"] == {"include_usage": True}


# ── USAGE-SCENARIO-003: reasoning content is captured, never fabricated ────


class _LiteLLMReasoningStream:
    """One non-streaming-shaped chunk carrying `reasoning_content` and a
    `completion_tokens_details.reasoning_tokens` usage breakdown, matching
    litellm's `Message`/`Usage` normalization for OpenAI o-series and
    reasoning-model providers."""

    def __init__(self) -> None:
        self._sent = False

    def __aiter__(self) -> _LiteLLMReasoningStream:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self._sent:
            raise StopAsyncIteration
        self._sent = True
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=_CONTENT,
                        reasoning_content="because the answer follows from X",
                    ),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                input_tokens=5,
                output_tokens=2,
                total_tokens=7,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=3),
            ),
        )


@pytest.mark.asyncio
async def test_provider_adapters_capture_reasoning_content_when_the_response_carries_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """USAGE-SCENARIO-003: a reasoning/thinking block in the raw response
    populates `ModelCompletion.reasoning_content` (and, where the provider
    reports one, `UsageMetrics.reasoning_tokens`) through the real adapters."""

    config = project_provider_config(_config(), {})

    async def _litellm_completion(**kwargs: object) -> ChatSdkStream[SimpleNamespace]:
        del kwargs
        return ChatSdkStream(_LiteLLMReasoningStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _litellm_completion,
    )

    class _ReasoningCodexTransport:
        async def stream_events(
            self,
            *,
            url: str,
            access_token: str,
            account_id: str | None,
            payload: dict[str, object],
            timeout: float,
            session_id: str | None,
        ) -> AsyncGenerator[CodexResponsesEvent]:
            del url, access_token, account_id, payload, timeout, session_id
            yield CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": _CONTENT},
            )
            yield CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "output": [
                            {
                                "type": "reasoning",
                                "summary": [
                                    {
                                        "type": "summary_text",
                                        "text": "codex reasoning summary",
                                    }
                                ],
                            }
                        ],
                        "usage": {
                            "input_tokens": 5,
                            "output_tokens": 2,
                            "total_tokens": 7,
                            "output_tokens_details": {"reasoning_tokens": 4},
                        },
                    }
                },
            )

    class _ReasoningClaudeTransport:
        async def stream_events(
            self,
            *,
            access_token: str,
            payload: dict[str, object],
            timeout: float,
        ) -> AsyncIterator[dict[str, object]]:
            del access_token, payload, timeout
            yield {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 5, "output_tokens": 0}},
            }
            yield {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "thinking_delta",
                    "thinking": "claude extended thinking",
                },
            }
            yield {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": _CONTENT},
            }
            yield {
                "type": "message_delta",
                "delta": {"stop_reason": "stop", "stop_sequence": None},
                "usage": {"output_tokens": 2},
            }
            yield {"type": "message_stop"}

    services = (
        LiteLLMService(config, "litellm"),
        CodexSubscriptionService(
            config,
            "codex",
            client=_ReasoningCodexTransport(),
            credentials_provider=_TokenProvider(),
        ),
        ClaudeCodeSubscriptionService(
            config,
            "claude",
            token_provider=_TokenProvider(),
            http_client=_ReasoningClaudeTransport(),
        ),
    )

    completions = [
        (
            await service.complete(
                _MESSAGES,
                deadline=create_local_deadline(60.0),
                stream_idle_timeout_seconds=60.0,
                model_name=service.model_name,
            )
        ).unwrap()
        for service in services
    ]

    litellm_completion, codex_completion, claude_completion = completions

    assert litellm_completion.reasoning_content == "because the answer follows from X"
    assert litellm_completion.usage.reasoning_tokens == 3

    assert codex_completion.reasoning_content == "codex reasoning summary"
    assert codex_completion.usage.reasoning_tokens == 4

    # Anthropic's Messages API usage payload carries no reasoning-token
    # breakdown, so the content is captured and the count honestly stays
    # None -- never derived from `content` or synthesized as zero.
    assert claude_completion.reasoning_content == "claude extended thinking"
    assert claude_completion.usage.reasoning_tokens is None


@pytest.mark.asyncio
async def test_provider_adapters_leave_reasoning_none_when_the_response_carries_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The negative half of USAGE-SCENARIO-003: no reasoning block anywhere
    in the raw response leaves both `reasoning_content` and
    `usage.reasoning_tokens` None, for every adapter."""

    config = project_provider_config(_config(), {})
    codex_transport = _CodexTransport()
    claude_transport = _ClaudeTransport()

    async def _litellm_completion(**kwargs: object) -> ChatSdkStream[SimpleNamespace]:
        del kwargs
        return ChatSdkStream(_LiteLLMStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _litellm_completion,
    )
    services = (
        LiteLLMService(config, "litellm"),
        CodexSubscriptionService(
            config,
            "codex",
            client=codex_transport,
            credentials_provider=_TokenProvider(),
        ),
        ClaudeCodeSubscriptionService(
            config,
            "claude",
            token_provider=_TokenProvider(),
            http_client=claude_transport,
        ),
    )

    completions = [
        (
            await service.complete(
                _MESSAGES,
                deadline=create_local_deadline(60.0),
                stream_idle_timeout_seconds=60.0,
                model_name=service.model_name,
            )
        ).unwrap()
        for service in services
    ]

    assert all(completion.reasoning_content is None for completion in completions)
    assert all(completion.usage.reasoning_tokens is None for completion in completions)


# ── ACE-008: cross-provider behavioral parity for api_base and stream=False ──


class _ClaudeOneShotTransport:
    """A non-streaming-only fake Claude Code transport, same shape."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> AsyncIterator[dict[str, object]]:
        del access_token, payload, timeout
        raise AssertionError("stream_events must not be called for stream=False")
        yield {}

    async def send_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]:
        del access_token, timeout
        self.payloads.append(payload)
        return {
            "content": [{"type": "text", "text": _CONTENT}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }


@pytest.mark.asyncio
async def test_provider_adapters_request_the_configured_api_base_for_every_supporting_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACE-008: every protocol whose `ProviderCapability.supports_custom_base_url`
    is True (litellm-backed protocols and openai-codex) sends the real
    outbound request to a distinct configured `api_base`. claude-code declares
    `supports_custom_base_url=False` and has no `api_base` consumption at all,
    so it is intentionally not exercised here."""
    litellm_base = "https://litellm-relay.example.test/v1"
    codex_base = "https://codex-relay.example.test/v1"
    config = project_provider_config(
        ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="litellm",
            models={
                "litellm": ModelConfig(
                    model_name="test-model",
                    provider="openai",
                    api_base=litellm_base,
                    stream=True,
                ),
                "codex": ModelConfig(
                    model_name="gpt-5.5",
                    provider=OPENAI_CODEX_PROVIDER,
                    api_base=codex_base,
                    stream=True,
                ),
            },
        ),
        {},
    )
    litellm_calls: list[dict[str, object]] = []

    async def _litellm_completion(**kwargs: object) -> ChatSdkStream[SimpleNamespace]:
        litellm_calls.append(kwargs)
        return ChatSdkStream(_LiteLLMStream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _litellm_completion,
    )
    codex_transport = _RecordingCodexTransport()
    litellm_service = LiteLLMService(config, "litellm")
    codex_service = CodexSubscriptionService(
        config,
        "codex",
        client=codex_transport,
        credentials_provider=_TokenProvider(),
    )

    litellm_result = await litellm_service.complete(
        _MESSAGES,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name="litellm",
    )
    codex_result = await codex_service.complete(
        _MESSAGES,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name="codex",
    )

    litellm_result.unwrap()
    codex_result.unwrap()
    assert litellm_calls[0]["api_base"] == litellm_base
    assert codex_transport.urls == [f"{codex_base}/responses"]


@pytest.mark.asyncio
async def test_provider_adapters_send_one_non_streaming_request_when_stream_is_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACE-008: `stream=False` produces one non-SSE request/response cycle for
    every protocol whose capability declares `supports_non_streaming=True`
    (litellm-backed and claude-code). `stream=True`/default going through the
    streaming path unchanged is already covered by the parity tests above.

    openai-codex is intentionally not exercised here: its gateway
    (chatgpt.com/backend-api/codex/responses) has no non-streaming reply mode
    at all, so `stream=False` is a construction-time configuration error for
    that provider rather than a one-shot request
    (`test_codex_subscription_rejects_stream_false_at_construction`)."""
    config = project_provider_config(
        ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="litellm",
            models={
                "litellm": ModelConfig(
                    model_name="test-model", provider="openai", stream=False
                ),
                "claude": ModelConfig(
                    model_name="sonnet", provider=CLAUDE_CODE_PROVIDER, stream=False
                ),
            },
        ),
        {},
    )

    async def _litellm_non_streaming_completion(**kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=_CONTENT, reasoning_content=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(input_tokens=5, output_tokens=2, total_tokens=7),
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _litellm_non_streaming_completion,
    )
    claude_transport = _ClaudeOneShotTransport()
    services = (
        LiteLLMService(config, "litellm"),
        ClaudeCodeSubscriptionService(
            config,
            "claude",
            token_provider=_TokenProvider(),
            http_client=claude_transport,
        ),
    )

    completions = [
        (
            await service.complete(
                _MESSAGES,
                deadline=create_local_deadline(60.0),
                stream_idle_timeout_seconds=60.0,
                model_name=service.model_name,
            )
        ).unwrap()
        for service in services
    ]

    # A single one-shot JSON body, not an accumulated stream: each service
    # returns exactly one non-duplicated copy of the content.
    assert [completion.content for completion in completions] == [_CONTENT] * 2
    assert all(completion.content.count(_CONTENT) == 1 for completion in completions)
    assert len(claude_transport.payloads) == 1
    assert claude_transport.payloads[0]["stream"] is False


@pytest.mark.asyncio
async def test_anthropic_litellm_route_uses_cache_control_blocks_without_openai_key() -> (
    None
):
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content="system",
            first_user_prefix="stable",
        ),
    )
    config = project_provider_config(
        ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="anthropic-model",
            models={
                "anthropic-model": ModelConfig(
                    model_name="claude-sonnet-4.6",
                    provider="anthropic",
                    stream=True,
                ),
            },
        ),
        {},
    )
    service = LiteLLMService(config, "anthropic-model")

    kwargs = await _sent_request(
        service,
        [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "stable request"},
        ],
        temperature=0.0,
        request_kwargs={"prompt_cache_directive": directive},
        timeout=60.0,
    )

    assert kwargs["messages"][1]["content"] == [
        {
            "type": "text",
            "text": "stable",
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": " request"},
    ]


def test_anthropic_cache_helper_rejects_a_stale_boundary() -> None:
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=6,
        fingerprint="0" * 64,
    )

    with pytest.raises(ValueError, match="fingerprint"):
        apply_anthropic_prompt_cache_directive(
            [
                {"role": "system", "content": "system"},
                {"role": "user", "content": "stable request"},
            ],
            directive,
            realize=frozenset({AnthropicCacheBoundaryKind.ROUTING}),
        )


_ROUTING_FINGERPRINT = fingerprint_prompt_cache_prefix(
    system_role="system",
    system_content="system",
    first_user_prefix="stable",
)


def _routing_directive(
    *, fingerprint: str = _ROUTING_FINGERPRINT
) -> PromptCacheDirective:
    return PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint=fingerprint,
    )


def test_derive_prompt_cache_key_returns_an_opaque_perdura_v1_key() -> None:
    key = derive_prompt_cache_key(
        api_model="gpt-5.6-sol", directive=_routing_directive()
    )

    assert key.startswith("perdura:v1:")
    opaque = key.removeprefix("perdura:v1:")
    assert opaque
    assert all(
        character in string.ascii_letters + string.digits + "-_" for character in opaque
    )


def test_derive_prompt_cache_key_varies_with_model_and_fingerprint() -> None:
    baseline = derive_prompt_cache_key(
        api_model="gpt-5.6-sol", directive=_routing_directive()
    )
    other_model = derive_prompt_cache_key(
        api_model="gpt-5.5", directive=_routing_directive()
    )
    other_fingerprint = derive_prompt_cache_key(
        api_model="gpt-5.6-sol",
        directive=_routing_directive(
            fingerprint=fingerprint_prompt_cache_prefix(
                system_role="system",
                system_content="system",
                first_user_prefix="different",
            )
        ),
    )

    assert baseline != other_model
    assert baseline != other_fingerprint


async def _sent_request(
    service,
    messages,
    *,
    temperature,
    request_kwargs=None,
    kwargs=None,
    timeout,
    media_history=None,
):
    """Observe the request dispatched by the public completion boundary."""

    captured = []

    async def receive(**arguments):
        captured.append(arguments)
        raise RuntimeError("Recording SDK stops after receiving the request")

    options = dict(request_kwargs if request_kwargs is not None else kwargs or {})
    if media_history is not None:
        options[MEDIA_HISTORY_KEY] = media_history
    with (
        patch("perdura.plugins.builtin.litellm.service.litellm.acompletion", receive),
        patch("perdura.plugins.builtin.litellm.service.litellm.aresponses", receive),
    ):
        result = await service.complete(
            messages,
            temperature=temperature,
            deadline=create_local_deadline(timeout),
            stream_idle_timeout_seconds=timeout,
            model_name=service.model_name,
            request_kwargs=options,
        )
    assert captured, result
    sent = captured[0]
    # The public deadline decreases while request preparation runs.
    assert 0 < sent.pop("timeout") <= timeout
    return sent
