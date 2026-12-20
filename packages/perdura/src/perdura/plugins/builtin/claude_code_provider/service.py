"""Claude Code subscription inference through the Anthropic Messages API (OAuth)."""

import json
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Protocol, TypeGuard, runtime_checkable

import anyio
import httpx
from anyio.to_thread import run_sync
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.native_calls import (
    NO_NATIVE_CALLS,
    NativeCallPart,
    NativeCalls,
    NativeCallShapeError,
    native_calls,
    output_limit_calls,
)
from perdura.abi.plugin.output_cap import resolve_reply_output_tokens
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    AnthropicCacheBoundaryKind,
    LLMMessage,
    ModelCompletion,
    ModelReasoningContinuity,
    NativeToolChoicePolicy,
    PromptCacheDirective,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
    ProviderModelOption,
    UsageMetrics,
    anthropic_messages_tool_choice,
    apply_anthropic_prompt_cache_directive,
    required_thinking_replay,
)
from perdura.abi.plugin.provider_finish_reason import normalize_finish_reason
from perdura.abi.plugin.provider_pricing import estimate_usage_cost
from perdura.abi.plugin.provider_stream_liveness import iterate_with_idle_guard
from perdura.abi.plugin.upstream_error import (
    UPSTREAM_ERROR_KEY,
    error_body,
    upstream_error_text,
)
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MESSAGES_URL,
    ANTHROPIC_OAUTH_BETA,
    CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR,
    ClaudeCodeCredentialResolver,
    claude_code_fingerprint_headers,
    claude_code_request_credentials,
    claude_code_system_blocks,
)
from perdura.plugins.builtin.claude_code_provider.identity import CLAUDE_CODE_PROVIDER
from perdura.plugins.media_renderer import prepare_media_bytes
from perdura.plugins.network_httpx import host_configured_client
from perdura.plugins.provider_http import (
    read_replacement_credentials,
    retry_after_seconds,
)
from perdura.primitive.identities import ContextId, RunId, StepId
from returns.result import Failure, Result, Success

ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
_TOOL_CALLS_LOCATION = "ClaudeCodeService._anthropic_tool_calls"
_COMPLETE_LOCATION = (
    "perdura.plugins.builtin.claude_code_provider.service."
    "ClaudeCodeSubscriptionService.complete"
)


@dataclass(frozen=True)
class ClaudeCodeResponse:
    """Parsed Anthropic Messages API streaming response."""

    content: str
    finish_reason: str
    usage: UsageMetrics
    reasoning_content: str | None
    tool_calls: NativeCalls = NO_NATIVE_CALLS
    reasoning_items: tuple[JsonObject, ...] = ()


class _ClaudeCodeStreamError(Exception):
    """A mid-stream SSE error event, surfaced as a typed provider failure.

    The Anthropic Messages API can emit an error event on an already-open
    HTTP-200 stream (overload, rate pressure). Carrying a classified
    ``ProviderError`` lets ``complete`` surface the real transient cause instead
    of reporting the resulting empty content as a non-retryable invalid response.
    """

    def __init__(self, error: ProviderError) -> None:
        super().__init__(error.summary)
        self.error = error


class _ClaudeCodeStartedStreamFailure(Exception):
    """A failure with measured usage or a refusal after streaming began.

    ``message_start`` reports the input usage and ``message_delta`` the
    output so far; the provider bills them whether or not the stream
    completes, so the failure keeps them.
    """

    def __init__(self, cause: Exception, usage: UsageMetrics | None) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.usage = usage


class _ClaudeCodeRequestNotSent(Exception):
    """A request rejected locally before invoking the transport."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


# Anthropic stream-error type -> (category, code). Capacity failures are retried
# by RetryWrappedLLMService (is_retryable_inference_error); unrecognized types
# stay a non-retryable RESPONSE failure. This is the single authority mapping the
# provider vocabulary onto the domain error taxonomy.
_ANTHROPIC_STREAM_ERROR_CLASSIFICATION: dict[
    str, tuple[ProviderErrorCategory, ProviderErrorCode]
] = {
    "overloaded_error": (
        ProviderErrorCategory.CAPACITY,
        ProviderErrorCode.UNAVAILABLE,
    ),
    "rate_limit_error": (
        ProviderErrorCategory.CAPACITY,
        ProviderErrorCode.RATE_LIMITED,
    ),
    "api_error": (
        ProviderErrorCategory.CAPACITY,
        ProviderErrorCode.UNAVAILABLE,
    ),
}


@dataclass
class _AnthropicMessageAccumulator:
    """Mutable state built from either a live SSE stream or one synthetic
    event sequence derived from a single non-streaming JSON body -- the one
    place both `_stream_response` and `_send_response` converge on the same
    `ClaudeCodeResponse` shape."""

    content_parts: list[str] = field(default_factory=list)
    thinking_parts: list[str] = field(default_factory=list)
    thinking_blocks: dict[int, JsonObject] = field(default_factory=dict)
    finish_reason: str = "stop"
    # None until a real usage value is observed: distinct from a
    # provider-reported 0, and never fabricated when no usage ever arrives
    # (USAGE-AUTH-001/-002).
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    terminal: bool = False
    stream_error: ProviderError | None = None
    tool_call_parts: dict[int, dict[str, object]] = field(default_factory=dict)
    tool_argument_parts: dict[int, list[str]] = field(default_factory=dict)


def _apply_anthropic_event(
    accumulator: _AnthropicMessageAccumulator,
    event: dict[str, object],
    model_config: ProviderModelConfig,
) -> None:
    """Fold one Anthropic Messages API event (real SSE or synthetic) into
    `accumulator`. The single authority both the streaming and non-streaming
    paths use to reach `ClaudeCodeResponse`."""
    event_type = _string_field(event, "type")

    if event_type == "message_stop":
        accumulator.terminal = True
        return

    if event_type == "error":
        upstream = event.get("error")
        upstream_map = upstream if _is_object_map(upstream) else {}
        accumulator.stream_error = _classify_anthropic_stream_error(
            model_config,
            upstream_type=_string_field(upstream_map, "type"),
            upstream_message=_string_field(upstream_map, "message"),
        )
        return

    if event_type == "message_start":
        message = event.get("message")
        if _is_object_map(message):
            usage = message.get("usage")
            if _is_object_map(usage):
                accumulator.input_tokens = _optional_int_field(usage, "input_tokens")
                accumulator.cached_input_tokens = _optional_int_field(
                    usage, "cache_read_input_tokens"
                )
                accumulator.cache_write_input_tokens = _optional_int_field(
                    usage, "cache_creation_input_tokens"
                )
        return

    if event_type == "content_block_delta":
        delta = event.get("delta")
        if _is_object_map(delta):
            delta_type = _string_field(delta, "type")
            if delta_type == "text_delta":
                text = _string_field(delta, "text")
                if text:
                    accumulator.content_parts.append(text)
            elif delta_type == "thinking_delta":
                # Extended-thinking content, present only when
                # `output_config.effort` enabled it upstream (Anthropic
                # Messages API streaming events).
                thinking = _string_field(delta, "thinking")
                if thinking:
                    accumulator.thinking_parts.append(thinking)
                raw_index = event.get("index")
                if (
                    isinstance(raw_index, int)
                    and raw_index in accumulator.thinking_blocks
                ):
                    block = accumulator.thinking_blocks[raw_index]
                    previous = block.get("thinking", "")
                    if isinstance(previous, str):
                        block["thinking"] = previous + thinking
            elif delta_type == "signature_delta":
                raw_index = event.get("index")
                if (
                    isinstance(raw_index, int)
                    and raw_index in accumulator.thinking_blocks
                ):
                    block = accumulator.thinking_blocks[raw_index]
                    previous = block.get("signature", "")
                    if isinstance(previous, str):
                        block["signature"] = previous + _string_field(
                            delta, "signature"
                        )
            elif delta_type == "input_json_delta":
                raw_index = event.get("index")
                if isinstance(raw_index, int) and raw_index >= 0:
                    partial_json = _string_field(delta, "partial_json")
                    if partial_json:
                        accumulator.tool_argument_parts.setdefault(
                            raw_index, []
                        ).append(partial_json)
        return

    if event_type == "content_block_start":
        raw_index = event.get("index")
        block = event.get("content_block")
        if isinstance(raw_index, int) and raw_index >= 0 and _is_object_map(block):
            if block.get("type") in {"thinking", "redacted_thinking"}:
                accumulator.thinking_blocks[raw_index] = (
                    validate_json_object_projection(
                        block, location="ClaudeCodeSubscriptionService.thinking"
                    )
                )
                initial = block.get("thinking")
                if isinstance(initial, str) and initial:
                    accumulator.thinking_parts.append(initial)
            elif block.get("type") == "tool_use":
                accumulator.tool_call_parts[raw_index] = {
                    "call_id": _string_field(block, "id"),
                    "name": _string_field(block, "name"),
                    "input": block.get("input", {}),
                }
        return

    if event_type == "message_delta":
        delta = event.get("delta")
        if _is_object_map(delta):
            stop_reason = _string_field(delta, "stop_reason")
            if stop_reason:
                accumulator.finish_reason = stop_reason
        usage = event.get("usage")
        if _is_object_map(usage):
            accumulator.output_tokens = _optional_int_field(usage, "output_tokens")


def _events_from_message_body(body: dict[str, object]) -> list[dict[str, object]]:
    """Wrap one non-streaming Messages reply as the small synthetic event
    sequence `_apply_anthropic_event` already knows how to fold: a
    `message_start` carrying the reported input/cached-input usage, one
    `content_block_delta` per text/thinking content block, and a
    `message_delta` carrying `stop_reason` and output usage -- the same
    fields the streaming path reads off the real SSE events, sourced from the
    one JSON body instead of an accumulated stream."""
    usage = body.get("usage")
    events: list[dict[str, object]] = [
        {"type": "message_start", "message": {"usage": usage if usage else {}}},
    ]
    content = body.get("content")
    if isinstance(content, list):
        for block in content:
            if not _is_object_map(block):
                continue
            block_type = block.get("type")
            if block_type == "text":
                events.append(
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": block.get("text", "")},
                    }
                )
            elif block_type in {"thinking", "redacted_thinking"}:
                events.append(
                    {
                        "type": "content_block_start",
                        "index": len(events),
                        "content_block": block,
                    }
                )
            elif block_type == "tool_use":
                events.append(
                    {
                        "type": "content_block_start",
                        "index": len(events),
                        "content_block": {
                            "type": "tool_use",
                            "id": block.get("id", ""),
                            "name": block.get("name", ""),
                            "input": block.get("input", {}),
                        },
                    }
                )
    output_tokens = (
        _optional_int_field(usage, "output_tokens") if _is_object_map(usage) else None
    )
    events.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": body.get("stop_reason") or ""},
            "usage": {"output_tokens": output_tokens},
        }
    )
    return events


class ClaudeCodeTokenProvider(Protocol):
    """Resolves the Claude Code OAuth bearer token."""

    def resolve_access_token(self, model_config: ProviderModelConfig) -> str: ...


class ClaudeCodeMessagesClient(Protocol):
    """Transport boundary for Anthropic Messages API requests."""

    def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> AsyncIterator[dict[str, object]]: ...


@runtime_checkable
class ClaudeCodeMessagesRequestClient(Protocol):
    """One-shot (non-streaming) transport boundary for Anthropic Messages API
    requests. A separate, narrower Protocol from
    :class:`ClaudeCodeMessagesClient`; :class:`HttpxClaudeCodeMessagesClient`
    implements both structurally. ``@runtime_checkable`` lets `_send_response`
    narrow the constructor's ``ClaudeCodeMessagesClient``-typed HTTP client
    onto this Protocol with an ordinary `isinstance` check rather than a
    `cast`.
    """

    async def send_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> dict[str, object]: ...


class ClaudeCodeAuthFileTokenProvider:
    """Reads the Claude Code OAuth token from env var, local auth file, or Claude CLI credentials."""

    def __init__(self, credentials: ClaudeCodeCredentialResolver) -> None:
        self._credentials = credentials

    def resolve_access_token(self, model_config: ProviderModelConfig) -> str:
        token = self._credentials.resolve_access_token(_auth_file_path(model_config))
        if token is not None:
            return token
        raise RuntimeError(
            "Claude Code OAuth token is not available: "
            f"set {CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR}, configure args.auth_file, "
            f"or log in via the Claude CLI (`claude login`)."
        )


class HttpxClaudeCodeMessagesClient:
    """HTTP/SSE client for the Anthropic Messages API (OAuth bearer token)."""

    def __init__(self, egress: HostConfiguredEgressFactory) -> None:
        self._egress = egress

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> AsyncIterator[dict[str, object]]:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "anthropic-version": ANTHROPIC_API_VERSION,
            "anthropic-beta": ANTHROPIC_OAUTH_BETA,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **claude_code_fingerprint_headers(),
        }
        async with host_configured_client(
            self._egress,
            ANTHROPIC_MESSAGES_URL,
            headers=headers,
            timeout_seconds=timeout,
        ) as client:
            async with client.stream(
                "POST", ANTHROPIC_MESSAGES_URL, json=payload
            ) as response:
                if response.status_code >= 400:
                    body = await response.aread()
                    raise httpx.HTTPStatusError(
                        "Anthropic Messages API request failed: "
                        f"status={response.status_code} body={body[:2000]!r}",
                        request=response.request,
                        response=response,
                    )
                async for line in response.aiter_lines():
                    event = _parse_sse_data_line(line)
                    if event is not None:
                        yield event

    async def send_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> dict[str, object]:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "anthropic-version": ANTHROPIC_API_VERSION,
            "anthropic-beta": ANTHROPIC_OAUTH_BETA,
            "Content-Type": "application/json",
            "Accept": "application/json",
            **claude_code_fingerprint_headers(),
        }
        async with host_configured_client(
            self._egress,
            ANTHROPIC_MESSAGES_URL,
            headers=headers,
            timeout_seconds=timeout,
        ) as client:
            response = await client.post(
                ANTHROPIC_MESSAGES_URL, json=payload, timeout=timeout
            )
            if response.status_code >= 400:
                body = await response.aread()
                raise httpx.HTTPStatusError(
                    "Anthropic Messages API request failed: "
                    f"status={response.status_code} body={body[:2000]!r}",
                    request=response.request,
                    response=response,
                )
            data = response.json()
            if not isinstance(data, dict):
                raise RuntimeError(
                    "Anthropic Messages API non-streaming reply was not a JSON object"
                )
            return {str(key): value for key, value in data.items()}


class ClaudeCodeSubscriptionService:
    """ILLMService using the Anthropic Messages API under Claude Code OAuth."""

    def __init__(
        self,
        config: ProviderInferenceConfig,
        model_name: str,
        token_provider: ClaudeCodeTokenProvider | None = None,
        *,
        http_client: ClaudeCodeMessagesClient,
        credentials: ClaudeCodeCredentialResolver | None = None,
        model_option: ProviderModelOption | None = None,
    ) -> None:
        self.config = config
        self.model_name = model_name
        model_config = config.models.get(model_name)
        if model_config is None:
            raise ValueError(f"Unknown Claude Code subscription model: {model_name!r}")
        self.model_config = model_config
        # Frozen here: no request performs another discovery lookup.
        self._model_limit = (
            model_option.max_output_tokens if model_option is not None else None
        )
        self._credentials = (
            credentials if credentials is not None else ClaudeCodeCredentialResolver()
        )
        self._token_provider = (
            token_provider
            if token_provider is not None
            else ClaudeCodeAuthFileTokenProvider(self._credentials)
        )
        self._http_client = http_client

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        temperature: float = 0.0,
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
    ) -> Result[ModelCompletion, ProviderError]:
        # ILLMService.complete's identity parameters exist for
        # RetryWrappedLLMService's retry diagnostics; this raw adapter has no
        # use for them and is never called with them directly (retry.py never
        # forwards them to the wrapped service it decorates).
        del temperature, context_id, run_id, step_id
        if model_name and model_name != self.model_name:
            raise ValueError(
                "ClaudeCodeSubscriptionService.complete: model_name does not match "
                f"the service's bound model; bound={self.model_name!r} "
                f"requested={model_name!r}"
            )
        kwargs = dict(request_kwargs or {})
        raw_tool_choice_policy = kwargs.pop(NATIVE_TOOL_CHOICE_POLICY_KEY, None)
        if raw_tool_choice_policy is not None and not isinstance(
            raw_tool_choice_policy, NativeToolChoicePolicy
        ):
            raise ValueError(
                "Claude Code native tool-choice policy must be a "
                "NativeToolChoicePolicy; "
                f"actual={type(raw_tool_choice_policy).__name__}"
            )
        if "prompt_cache_key" in kwargs:
            raise ValueError(
                "Claude Code prompt_cache_key is provider-owned and cannot be "
                "supplied by the caller; pass PromptCacheDirective instead."
            )
        raw_cache_directive = kwargs.get("prompt_cache_directive")
        if raw_cache_directive is not None and not isinstance(
            raw_cache_directive, PromptCacheDirective
        ):
            raise ValueError(
                "Claude Code prompt_cache_directive must be PromptCacheDirective; "
                f"actual={type(raw_cache_directive).__name__}"
            )
        # The direct Claude Code OAuth route uses the Anthropic Messages
        # protocol. Realizing any cache_control marker requires this exact
        # configured route's own recorded live proof
        # (PROMPT-TAIL-001) --
        # `self.model_config.anthropic_cache_markers_proven`, a declared
        # capability of the route rather than a guess from its model or
        # provider name. `project_provider_config` now sets this true for
        # every claude-code-protocol model, closing the loop of a live
        # proof recorded against the real subscription endpoint: three
        # sequential real requests reported a real `cache_creation_input_tokens`
        # write, a real `cache_read_input_tokens` hit on the routing prefix,
        # and a real hit reaching the retained-tail boundary. An unproven route -- any
        # other Anthropic Messages route this adapter is ever pointed at -- keeps
        # ordinary inference available and omits cache wire metadata, exactly as before
        # this capability existed.
        if (
            raw_cache_directive is not None
            and self.model_config.anthropic_cache_markers_proven
        ):
            # A verifiable fingerprint mismatch is a caller contract defect.
            messages = apply_anthropic_prompt_cache_directive(
                messages,
                raw_cache_directive,
                routing_one_hour=self.model_config.args.get("routing_cache_ttl")
                == "1h",
                realize=frozenset(
                    {
                        AnthropicCacheBoundaryKind.ROUTING,
                        AnthropicCacheBoundaryKind.EXTENDED,
                        AnthropicCacheBoundaryKind.RETAINED_TAIL,
                        AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT,
                    }
                ),
            )
        del raw_cache_directive
        stop_value = kwargs.get("stop")
        try:
            stop_sequences = _string_list_value(stop_value)
        except ValueError:
            return Failure(
                _claude_code_error(
                    self.model_config,
                    category=ProviderErrorCategory.CONFIGURATION,
                    code=ProviderErrorCode.INVALID_CONFIGURATION,
                    summary="Invalid Claude Code stop configuration",
                    context={"stop_type": type(stop_value).__name__},
                    provider_called=False,
                )
            )
        try:
            access_token = await run_sync(
                self._token_provider.resolve_access_token,
                self.model_config,
                abandon_on_cancel=True,
            )
        except RuntimeError as exc:
            return Failure(
                _claude_code_error(
                    self.model_config,
                    category=ProviderErrorCategory.AUTHENTICATION,
                    code=ProviderErrorCode.AUTHENTICATION_FAILED,
                    summary="Claude Code local auth is unavailable",
                    context={"details": str(exc)},
                    provider_called=False,
                )
            )
        try:
            payload = await run_sync(
                partial(
                    _build_anthropic_payload,
                    messages=messages,
                    model=self.model_config.model_name,
                    max_tokens=resolve_reply_output_tokens(
                        request_cap=kwargs.get("max_tokens"),
                        operator_cap=self.model_config.args.get("max_tokens"),
                        configured=self.config.max_output_tokens,
                        model_limit=self._model_limit,
                    ),
                    effort=self.model_config.reasoning_effort,
                    stream=self.model_config.stream,
                    tools=_anthropic_tools(kwargs.get("tools")),
                    tool_choice=anthropic_messages_tool_choice(raw_tool_choice_policy),
                )
            )
        except Exception as exc:
            return Failure(
                _claude_code_error(
                    self.model_config,
                    category=ProviderErrorCategory.CONFIGURATION,
                    code=ProviderErrorCode.INVALID_CONFIGURATION,
                    summary="Invalid Claude Code request payload",
                    context={"details": str(exc)},
                    provider_called=False,
                )
            )
        prior_attempts: tuple[ProviderAttempt, ...] = ()
        carried = claude_code_request_credentials(access_token)
        while True:
            try:
                response = (
                    await self._stream_response(
                        access_token=access_token,
                        payload=payload,
                        deadline=deadline,
                        stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    )
                    if self.model_config.stream
                    else await self._send_response(
                        access_token=access_token,
                        payload=payload,
                        deadline=deadline,
                    )
                )
            except _ClaudeCodeStartedStreamFailure as failure:
                return Failure(
                    _stating_the_upstream_answer(
                        self._stream_failure_error(failure.cause),
                        failure.cause,
                        carried,
                    ).model_copy(
                        update={
                            "usage": failure.usage,
                            "prior_attempts": prior_attempts,
                        }
                    )
                )
            except Exception as exc:
                error = _stating_the_upstream_answer(
                    self._stream_failure_error(exc), exc, carried
                ).model_copy(update={"prior_attempts": prior_attempts})
                if not (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code in CREDENTIAL_REJECTED_STATUS_CODES
                ):
                    return Failure(error)
                await run_sync(self._credentials.invalidate, access_token)
                if prior_attempts:
                    return Failure(error)
                renewed = None
                with anyio.move_on_after(
                    deadline.transport_timeout_seconds(anyio.current_time())
                ):
                    renewed = await run_sync(
                        self._resolve_replacement_token,
                        access_token,
                        abandon_on_cancel=True,
                    )
                if renewed is None:
                    return Failure(error)
                prior_attempts = error.calls()
                access_token = renewed
                carried = (*carried, *claude_code_request_credentials(renewed))
            else:
                break

        content, matched_stop = _truncate_at_first_stop(
            response.content, stop_sequences
        )
        finish_reason = "stop" if matched_stop else response.finish_reason

        logger.debug(
            "[LLM/ClaudeCodeSubscription] Completion received; chars={} finish_reason={}",
            len(content),
            finish_reason,
        )
        return Success(
            ModelCompletion(
                content=content,
                usage=response.usage,
                prior_attempts=prior_attempts,
                finish_reason=finish_reason,
                reasoning_content=response.reasoning_content,
                reasoning_continuity=ModelReasoningContinuity(
                    model_id=self.model_config.model_name,
                    items=list(response.reasoning_items),
                )
                if response.tool_calls.tool_calls and response.reasoning_items
                else None,
                tool_calls=response.tool_calls.tool_calls,
                additional_calls=response.tool_calls.additional_calls,
                malformed_call=response.tool_calls.malformed_call,
            )
        )

    def _resolve_replacement_token(self, rejected_token: str) -> str | None:
        return read_replacement_credentials(
            partial(self._token_provider.resolve_access_token, self.model_config),
            rejected_token,
            access_token=lambda token: token,
        )

    def _stream_failure_error(self, exc: Exception) -> ProviderError:
        """The typed failure one exception from a Messages request stands for."""
        if isinstance(exc, _ClaudeCodeRequestNotSent):
            return self._stream_failure_error(exc.cause).model_copy(
                update={"provider_called": False}
            )
        if isinstance(exc, _ClaudeCodeStreamError):
            return exc.error
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            # `exc.context` is present exactly when `exc` is a
            # `ProviderStreamIdleTimeout` the shared idle-liveness helper
            # raised (`provider_stream_liveness.py`); it carries the
            # guardrail's own `timeout_owner="transport"`/
            # `transport_phase="idle"`/`timeout_seconds`, which take
            # precedence over this branch's own defaults below. A plain
            # `TimeoutError`/`httpx.TimeoutException` from the outer
            # absolute-deadline backstop carries no `.context`, so
            # `timeout_owner` falls back to `"operation_deadline"`.
            timeout_context: dict[str, str | float] = {
                "timeout_reason": "response_stream",
                "cause_type": f"{type(exc).__module__}.{type(exc).__name__}",
                "details": str(exc),
            }
            timeout_context.update(getattr(exc, "context", {}))
            timeout_context.setdefault("timeout_owner", "operation_deadline")
            return _claude_code_error(
                self.model_config,
                category=ProviderErrorCategory.TRANSPORT,
                code=ProviderErrorCode.TIMEOUT,
                summary="Anthropic Messages API request timed out",
                context=timeout_context,
            )
        if isinstance(exc, httpx.TransportError):
            return _claude_code_error(
                self.model_config,
                category=ProviderErrorCategory.TRANSPORT,
                code=ProviderErrorCode.TRANSPORT_FAILED,
                summary="Anthropic Messages API transport error",
                context={
                    "cause_type": f"{type(exc).__module__}.{type(exc).__name__}",
                    "details": str(exc),
                },
            )
        if isinstance(exc, httpx.HTTPStatusError):
            status_code = exc.response.status_code
            if status_code in CREDENTIAL_REJECTED_STATUS_CODES:
                return _claude_code_error(
                    self.model_config,
                    category=ProviderErrorCategory.AUTHENTICATION,
                    code=ProviderErrorCode.AUTHENTICATION_FAILED,
                    summary=(
                        "Claude Code subscription login was rejected and is "
                        "no longer usable"
                    ),
                    context={"status": status_code, "details": str(exc)},
                )
            try:
                response_text = exc.response.text
            except httpx.ResponseNotRead:
                response_text = ""
            if _is_context_overflow_message(response_text):
                category, code = (
                    ProviderErrorCategory.RESPONSE,
                    ProviderErrorCode.CONTEXT_OVERFLOW,
                )
            elif _is_outdated_client_refusal(response_text):
                category, code = (
                    ProviderErrorCategory.CONFIGURATION,
                    ProviderErrorCode.CLIENT_OUTDATED,
                )
            elif status_code == 429:
                category, code = (
                    ProviderErrorCategory.CAPACITY,
                    ProviderErrorCode.RATE_LIMITED,
                )
            elif status_code == 408 or status_code >= 500:
                category, code = (
                    ProviderErrorCategory.CAPACITY,
                    ProviderErrorCode.UNAVAILABLE,
                )
            else:
                category, code = (
                    ProviderErrorCategory.CONFIGURATION,
                    ProviderErrorCode.INVALID_CONFIGURATION,
                )
            context: dict[str, str | float] = {"status": status_code}
            if category is ProviderErrorCategory.CAPACITY:
                retry_delay = retry_after_seconds(
                    exc.response.headers.get("retry-after")
                )
                if retry_delay is not None:
                    context["retry_after_seconds"] = retry_delay
            return _claude_code_error(
                self.model_config,
                category=category,
                code=code,
                summary="Anthropic Messages API request failed",
                context=context,
            )
        if isinstance(exc, RuntimeError):
            return _claude_code_error(
                self.model_config,
                category=ProviderErrorCategory.TRANSPORT,
                code=ProviderErrorCode.TRANSPORT_FAILED,
                summary="Anthropic Messages API request failed",
                context={"details": str(exc)},
            )
        return _claude_code_error(
            self.model_config,
            category=ProviderErrorCategory.RESPONSE,
            code=ProviderErrorCode.INVALID_RESPONSE,
            summary="Anthropic Messages API stream could not be assembled",
            context={
                "cause_type": f"{type(exc).__module__}.{type(exc).__name__}",
                "details": str(exc),
                **(
                    {"response_shape": exc.shape.value}
                    if isinstance(exc, NativeCallShapeError)
                    else {}
                ),
            },
        )

    async def _stream_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
    ) -> ClaudeCodeResponse:
        accumulator = _AnthropicMessageAccumulator()
        timeout = deadline.transport_timeout_seconds(anyio.current_time())
        if timeout is not None and timeout <= 0.0:
            raise _ClaudeCodeRequestNotSent(
                TimeoutError("Claude Code operation deadline expired")
            )
        stream = self._http_client.stream_events(
            access_token=access_token,
            payload=payload,
            timeout=timeout,
        )
        received_event = False
        try:
            with anyio.fail_after(timeout):
                async for event in iterate_with_idle_guard(
                    stream,
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    model_name=self.model_config.model_name,
                    provider=CLAUDE_CODE_PROVIDER,
                ):
                    received_event = True
                    _apply_anthropic_event(accumulator, event, self.model_config)
                    if accumulator.stream_error is not None or accumulator.terminal:
                        break
                if not accumulator.terminal and accumulator.stream_error is None:
                    raise RuntimeError(
                        "Anthropic Messages stream ended before message_stop"
                    )
            return self._finalize_message_accumulator(accumulator)
        except _ClaudeCodeStartedStreamFailure:
            raise
        except Exception as exc:
            measured = self._accumulated_usage(accumulator).measured
            # Only a refusal before any SSE event can authorize a resend.
            if measured is None and not (
                received_event and isinstance(exc, httpx.HTTPStatusError)
            ):
                raise
            raise _ClaudeCodeStartedStreamFailure(exc, measured) from exc
        finally:
            await _close_claude_code_stream(stream)

    async def _send_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        deadline: LocalDeadline,
    ) -> ClaudeCodeResponse:
        """One-shot (``stream: false``) Anthropic Messages request and reply.

        The reply is converted into the same shape `_stream_response`
        produces by feeding the shared per-event accumulator
        (`_apply_anthropic_event`) a handful of synthetic events built from
        the single JSON body, rather than from an accumulated SSE stream.
        """
        timeout = deadline.transport_timeout_seconds(anyio.current_time())
        if timeout is not None and timeout <= 0.0:
            raise _ClaudeCodeRequestNotSent(
                TimeoutError("Claude Code operation deadline expired")
            )
        if not isinstance(self._http_client, ClaudeCodeMessagesRequestClient):
            raise _ClaudeCodeRequestNotSent(
                ValueError(
                    "Claude Code HTTP client does not implement the one-shot "
                    "ClaudeCodeMessagesRequestClient.send_response route required "
                    "for stream=False"
                )
            )
        with anyio.fail_after(timeout):
            body = await self._http_client.send_response(
                access_token=access_token,
                payload=payload,
                timeout=timeout,
            )
        accumulator = _AnthropicMessageAccumulator()
        for event in _events_from_message_body(body):
            _apply_anthropic_event(accumulator, event, self.model_config)
            if accumulator.stream_error is not None:
                break
        return self._finalize_message_accumulator(accumulator)

    def _finalize_message_accumulator(
        self, accumulator: _AnthropicMessageAccumulator
    ) -> ClaudeCodeResponse:
        usage_metrics = self._accumulated_usage(accumulator)
        if accumulator.stream_error is not None:
            # An error event on an open stream still follows a message_start
            # that reported what the provider billed.
            raise _ClaudeCodeStreamError(
                accumulator.stream_error.model_copy(
                    update={"usage": usage_metrics.measured}
                )
            )
        content = "".join(accumulator.content_parts)
        parts = _anthropic_call_parts(accumulator)
        if normalize_finish_reason(accumulator.finish_reason) == "length":
            content, tool_calls = output_limit_calls(
                parts, content, location=_TOOL_CALLS_LOCATION
            )
        else:
            try:
                tool_calls = native_calls(parts, location=_TOOL_CALLS_LOCATION)
            except Exception as exc:
                measured = usage_metrics.measured
                if measured is None:
                    raise
                raise _ClaudeCodeStartedStreamFailure(exc, measured) from exc
        return ClaudeCodeResponse(
            content=content,
            finish_reason=accumulator.finish_reason,
            usage=usage_metrics,
            reasoning_content="".join(accumulator.thinking_parts) or None,
            reasoning_items=tuple(
                accumulator.thinking_blocks[index]
                for index in sorted(accumulator.thinking_blocks)
            ),
            tool_calls=tool_calls,
        )

    def _accumulated_usage(
        self, accumulator: _AnthropicMessageAccumulator
    ) -> UsageMetrics:
        # Anthropic reports ordinary input, cache reads and cache creation
        # separately. Only observed components contribute to the input total;
        # a call with no measurements retains None.
        total_input_tokens = _sum_optional(
            accumulator.input_tokens,
            accumulator.cached_input_tokens,
            accumulator.cache_write_input_tokens,
        )
        total_tokens = _sum_optional(total_input_tokens, accumulator.output_tokens)
        # A subscription call is not itemised by the provider, so the cost is
        # what these tokens would have cost at the configured prices.
        return estimate_usage_cost(
            UsageMetrics(
                input_tokens=total_input_tokens,
                cached_input_tokens=accumulator.cached_input_tokens,
                cache_write_input_tokens=accumulator.cache_write_input_tokens,
                output_tokens=accumulator.output_tokens,
                total_tokens=total_tokens,
            ),
            self.model_config,
        )


class ClaudeCodeAuthResolutionError(RuntimeError):
    """Raised when local Claude Code auth cannot be resolved."""


def _build_anthropic_payload(
    *,
    messages: Sequence[LLMMessage],
    model: str,
    max_tokens: int,
    effort: str | None = None,
    stream: bool = True,
    tools: list[dict[str, object]] | None = None,
    tool_choice: dict[str, object] | None = None,
) -> dict[str, object]:
    system_parts: list[str] = []
    anthropic_messages: list[dict[str, object]] = []

    thinking_replay = required_thinking_replay(messages, target_model_id=model)
    for index, message in enumerate(messages):
        role = str(message["role"])
        # apply_anthropic_prompt_cache_directive never marks message index 0
        # (PromptCacheBoundary.message_index is always >= 1), so a system
        # message's content stays plain text on a proven route exactly as on
        # an unproven one; every other message's content may already carry a
        # realized `cache_control` marker, which _format_message_content
        # preserves rather than collapsing into an opaque joined string.
        content = _format_message_content(message["content"], role=role)
        if role == "system":
            if not isinstance(content, str):
                raise ValueError(
                    "ClaudeCodeSubscriptionService._build_anthropic_payload: a "
                    "system message must be text content, not content blocks"
                )
            system_parts.append(content)
            continue
        if role == "tool":
            anthropic_messages.append(
                {"role": "user", "content": [_anthropic_tool_result(message, content)]}
            )
            continue
        raw_calls = message.get("tool_calls")
        thinking = (
            thinking_replay.blocks
            if thinking_replay is not None and thinking_replay.message_index == index
            else ()
        )
        if role == "assistant" and raw_calls:
            anthropic_messages.append(
                {
                    "role": "assistant",
                    "content": [
                        *thinking,
                        *_anthropic_text_blocks(content),
                        *(_anthropic_tool_use(call) for call in (raw_calls or [])),
                    ],
                }
            )
            continue
        api_role = "assistant" if role == "assistant" else "user"
        anthropic_messages.append({"role": api_role, "content": content})

    payload: dict[str, object] = {
        "model": model,
        "max_tokens": max_tokens,
        "stream": stream,
        "messages": anthropic_messages,
    }
    system_text = "\n\n".join(system_parts).strip()
    payload["system"] = claude_code_system_blocks(system_text)
    if effort is not None:
        payload["output_config"] = {"effort": effort}
    if tools:
        payload["tools"] = tools
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    return payload


def _anthropic_text_blocks(
    content: str | list[dict[str, object]],
) -> list[dict[str, object]]:
    """An assistant message's text as the blocks that precede its tool_use."""

    if isinstance(content, list):
        return content
    return [{"type": "text", "text": content}] if content else []


def _anthropic_tool_use(call: dict[str, object]) -> dict[str, object]:
    """One replayed OpenAI-chat call as an Anthropic tool_use block."""

    function = call.get("function")
    call_id = call.get("id")
    if not _is_object_map(function) or not isinstance(call_id, str):
        raise ValueError(
            "ClaudeCodeSubscriptionService._build_anthropic_payload: a replayed "
            f"call needs an id and a function object; call={call!r}"
        )
    name = function.get("name")
    arguments = function.get("arguments")
    if not isinstance(name, str) or not isinstance(arguments, str):
        raise ValueError(
            "ClaudeCodeSubscriptionService._build_anthropic_payload: a replayed "
            f"call needs a name and JSON arguments; call={call!r}"
        )
    parsed = json.loads(arguments)
    if not _is_object_map(parsed):
        raise ValueError(
            "ClaudeCodeSubscriptionService._build_anthropic_payload: a replayed "
            f"call's arguments must be a JSON object; call={call!r}"
        )
    return {"type": "tool_use", "id": call_id, "name": name, "input": parsed}


def _anthropic_tool_result(
    message: LLMMessage,
    content: str | list[dict[str, object]],
) -> dict[str, object]:
    """One call result as an Anthropic tool_result block, paired by id."""

    call_id = message.get("tool_call_id")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError(
            "ClaudeCodeSubscriptionService._build_anthropic_payload: a tool "
            "message must name the call it answers"
        )
    result: dict[str, object] = {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": content,
    }
    if "cache_control" in message:
        result["cache_control"] = message["cache_control"]
    return result


def _anthropic_tools(raw_tools: object) -> list[dict[str, object]] | None:
    if raw_tools is None:
        return None
    if not isinstance(raw_tools, list):
        raise ValueError("Anthropic request tools must be a list")
    tools: list[dict[str, object]] = []
    for index, raw_tool in enumerate(raw_tools):
        if not isinstance(raw_tool, dict):
            raise ValueError(f"Anthropic request tools[{index}] must be an object")
        if raw_tool.get("type") != "function":
            raise ValueError(
                f"Anthropic request tools[{index}] must have type='function'"
            )
        name = raw_tool.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Anthropic request tools[{index}] needs a name")
        parameters = raw_tool.get("parameters")
        if not isinstance(parameters, dict):
            raise ValueError(
                f"Anthropic request tools[{index}] needs object parameters"
            )
        tools.append(
            {
                "name": name.strip(),
                "description": str(raw_tool.get("description") or ""),
                "input_schema": parameters,
            }
        )
    return tools


def _parse_sse_data_line(line: str) -> dict[str, object] | None:
    if not line.startswith("data:"):
        return None
    data_str = line[5:].strip()
    if not data_str or data_str == "[DONE]":
        return None
    try:
        parsed = json.loads(data_str)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(k): v for k, v in parsed.items()}


def _auth_file_path(model_config: ProviderModelConfig) -> Path | None:
    configured = _optional_string_arg(model_config, "auth_file")
    if configured is None:
        return None
    return Path(configured).expanduser()


def _anthropic_media_ref(block: dict[str, object]) -> dict[str, object]:
    media_type = block.get("media_type")
    path = block.get("path")
    if media_type in (
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    ) and isinstance(path, str):
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": prepare_media_bytes(path).base64,
            },
        }
    filename = block.get("filename", "Attachment")
    return {"type": "text", "text": f"[{filename}: media unavailable for this request]"}


def _format_message_content(
    content: str | list[dict[str, object]], *, role: str
) -> str | list[dict[str, object]]:
    if isinstance(content, str):
        return content
    if role == "system":
        return content

    blocks: list[dict[str, object]] = []
    for block in content:
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            blocks.append(block)
        elif block_type in ("image", "document", AgentContentBlockKind.MEDIA_REF):
            # Images and documents belong to user turns (including tool results).
            if role == "assistant":
                continue
            blocks.append(
                _anthropic_media_ref(block)
                if block_type == AgentContentBlockKind.MEDIA_REF
                else block
            )
        else:
            blocks.append(
                {
                    "type": "text",
                    "text": json.dumps(block, ensure_ascii=False, default=str),
                }
            )
    return blocks


def _anthropic_call_parts(
    accumulator: _AnthropicMessageAccumulator,
) -> list[NativeCallPart]:
    """The message's tool_use blocks, in content-block order."""

    return [
        NativeCallPart(
            call_id=accumulator.tool_call_parts[index].get("call_id"),
            name=accumulator.tool_call_parts[index].get("name"),
            arguments=(
                "".join(accumulator.tool_argument_parts.get(index, ()))
                or accumulator.tool_call_parts[index].get("input", {})
            ),
        )
        for index in sorted(accumulator.tool_call_parts)
    ]


def _truncate_at_first_stop(
    content: str, stop_sequences: Sequence[str]
) -> tuple[str, bool]:
    first_index: int | None = None
    for stop in stop_sequences:
        if not stop:
            continue
        index = content.find(stop)
        if index == -1:
            continue
        if first_index is None or index < first_index:
            first_index = index
    if first_index is None:
        return content, False
    return content[:first_index], True


def _string_list_value(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return [item for item in value if isinstance(item, str)]
    raise ValueError("Invalid Claude Code stop value: expected string or list[str]")


def _claude_code_error(
    model_config: ProviderModelConfig,
    *,
    category: ProviderErrorCategory,
    code: ProviderErrorCode,
    summary: str,
    context: dict[str, str | float],
    provider_called: bool = True,
) -> ProviderError:
    return ProviderError(
        category=category,
        code=code,
        summary=summary,
        location=_COMPLETE_LOCATION,
        provider_called=provider_called,
        context={
            "provider": CLAUDE_CODE_PROVIDER,
            "model": model_config.model_name,
            **context,
        },
    )


def _stating_the_upstream_answer(
    error: ProviderError, exc: BaseException, carried: tuple[str, ...]
) -> ProviderError:
    """Add what the Anthropic API itself answered, with the request's
    credentials masked: a streamed error event, or a refused request's body.

    A failure the upstream never answered -- a timeout, a transport error --
    keeps its exception's own statement, under the same mask.
    """

    details = error.context.get("details")
    if isinstance(details, str):
        error = error.model_copy(
            update={
                "context": {
                    **error.context,
                    "details": upstream_error_text(
                        body=None,
                        text=details,
                        error_type=type(exc).__name__,
                        credentials=carried,
                    ).message,
                }
            }
        )
    if isinstance(exc, _ClaudeCodeStreamError):
        upstream = upstream_error_text(
            body={
                "message": error.context.get("upstream_message"),
                "type": error.context.get("upstream_type"),
            },
            text="",
            error_type=error.summary,
            credentials=carried,
        )
    elif isinstance(exc, httpx.HTTPStatusError):
        try:
            response_text = exc.response.text
        except httpx.ResponseNotRead:
            response_text = ""
        try:
            body = error_body(json.loads(response_text))
        except ValueError:
            body = None
        upstream = upstream_error_text(
            body=body,
            text=response_text,
            error_type=type(exc).__name__,
            credentials=carried,
            status=exc.response.status_code,
        )
    else:
        return error
    return error.model_copy(
        update={"context": {**error.context, UPSTREAM_ERROR_KEY: upstream.as_details()}}
    )


_CONTEXT_OVERFLOW_MESSAGE_MARKERS = (
    "prompt is too long",
    "maximum context length",
    "context length exceeded",
    "context_length_exceeded",
)


def _is_context_overflow_message(upstream_message: str) -> bool:
    """Anthropic reports context overflow as a generic ``invalid_request_error``
    type with a distinguishing message, not a distinct type string, so the
    classification reads the message the same way the LiteLLM adapter reads an
    exception class name (PROVIDER-OVERFLOW-001)."""
    normalized = upstream_message.casefold()
    return any(marker in normalized for marker in _CONTEXT_OVERFLOW_MESSAGE_MARKERS)


# Anthropic's stated reason for refusing a model to a Claude Code release
# older than it accepts, carried in the error object's `details`.
_OUTDATED_CLIENT_ERROR_CODE = "claude_code_version_too_old"


def _is_outdated_client_refusal(response_text: str) -> bool:
    """Whether the refusal states that the presented Claude Code is too old.

    Anthropic answers this as a generic ``invalid_request_error``; only the
    error object's ``details.error_code`` distinguishes it from a request the
    operator's model settings made invalid.
    """
    try:
        body = error_body(json.loads(response_text))
    except ValueError:
        return False
    details = None if body is None else body.get("details")
    return (
        isinstance(details, dict)
        and details.get("error_code") == _OUTDATED_CLIENT_ERROR_CODE
    )


def _classify_anthropic_stream_error(
    model_config: ProviderModelConfig,
    *,
    upstream_type: str,
    upstream_message: str,
) -> ProviderError:
    """Map a mid-stream Anthropic error event onto the domain error taxonomy."""
    if upstream_type == "invalid_request_error" and _is_context_overflow_message(
        upstream_message
    ):
        category, code = (
            ProviderErrorCategory.RESPONSE,
            ProviderErrorCode.CONTEXT_OVERFLOW,
        )
    else:
        category, code = _ANTHROPIC_STREAM_ERROR_CLASSIFICATION.get(
            upstream_type,
            (ProviderErrorCategory.RESPONSE, ProviderErrorCode.INVALID_RESPONSE),
        )
    return _claude_code_error(
        model_config,
        category=category,
        code=code,
        summary=f"Anthropic Messages API streamed a terminal error: {upstream_type}",
        context={
            "upstream_type": upstream_type,
            "upstream_message": upstream_message,
        },
    )


async def _close_claude_code_stream(
    stream: AsyncIterator[dict[str, object]],
) -> None:
    """Close the SSE stream on early exit so the httpx connection is released.

    Breaking out of the consumer loop leaves the async generator suspended at its
    yield, holding the httpx client open until finalization. Closing it here,
    shielded from cancellation, releases the connection deterministically.
    """
    if isinstance(stream, AsyncGenerator):
        with anyio.CancelScope(shield=True):
            await stream.aclose()


def _string_field(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if isinstance(value, str):
        return value
    return ""


def _optional_int_field(value: dict[str, object], key: str) -> int | None:
    """A count the provider actually reported, or None when it did not.

    A missing, non-numeric, or boolean field stays None rather than reading
    as zero: this backs every `UsageMetrics` token field the Anthropic
    Messages API reports, which must never fabricate a count the provider
    never sent (USAGE-AUTH-002), mirroring
    `perdura.plugins.builtin.litellm.service._usage_value`.
    """
    raw_value = value.get(key)
    if isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, int):
        return raw_value
    if isinstance(raw_value, float) and raw_value.is_integer():
        return int(raw_value)
    return None


def _sum_optional(*values: int | None) -> int | None:
    """Sum the components that were reported, or None when none of them were.

    Mirrors `perdura.kernel.execution.usage._sum_optional`: a missing component
    contributes nothing to a real total, but a total assembled from zero
    observed components is None -- distinct from a real zero
    (USAGE-AUTH-005).
    """
    present = tuple(value for value in values if value is not None)
    return sum(present) if present else None


def _is_object_map(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def _optional_string_arg(model_config: ProviderModelConfig, key: str) -> str | None:
    raw_value = model_config.args.get(key)
    if raw_value is None or raw_value == "":
        return None
    if isinstance(raw_value, str):
        return raw_value
    raise ValueError(f"Invalid Claude Code model config: args.{key} must be a string")


__all__ = [
    "ANTHROPIC_API_VERSION",
    "ANTHROPIC_MESSAGES_URL",
    "ANTHROPIC_MODELS_URL",
    "ANTHROPIC_OAUTH_BETA",
    "CLAUDE_CODE_PROVIDER",
    "ClaudeCodeAuthFileTokenProvider",
    "ClaudeCodeAuthResolutionError",
    "ClaudeCodeMessagesClient",
    "ClaudeCodeMessagesRequestClient",
    "ClaudeCodeResponse",
    "ClaudeCodeSubscriptionService",
    "ClaudeCodeTokenProvider",
    "HttpxClaudeCodeMessagesClient",
    "_auth_file_path",
    "_build_anthropic_payload",
    "_parse_sse_data_line",
]
