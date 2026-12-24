"""Claude Code subscription inference through the Anthropic Messages API (OAuth)."""

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Protocol, runtime_checkable

import anyio
import httpx
from anyio.to_thread import run_sync
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    is_string_object_dict,
    validate_json_object_projection,
)
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.media import MediaBoundaryError
from perdura.abi.plugin.media_capabilities import MediaCapabilityRegistry
from perdura.abi.plugin.media_models import MediaPlanningContext
from perdura.abi.plugin.media_planner import MediaPresentationPlanner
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
    AnthropicCacheBoundaryKind,
    LLMMessage,
    ModelCompletion,
    ModelReasoningContinuity,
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
from perdura.plugins.builtin.claude_code_provider.metadata import METADATA
from perdura.plugins.media_renderer import (
    media_input_ref,
    prepare_media_bytes,
    render_presentation_artifacts,
    selects_the_whole_pdf,
)
from perdura.plugins.network_httpx import host_configured_client
from perdura.plugins.provider_http import (
    read_replacement_credentials,
    retry_after_seconds,
)
from perdura.plugins.provider_inference import (
    PROVIDER_ERROR_CATEGORY,
    cause_type,
    close_stream,
    provider_error,
    read_function_tool,
    read_stream_event,
    refused_request_text,
    refused_status_code,
    reported_count,
    require_bound_model,
    reread_login,
    stop_sequence_list,
    stream_timeout_context,
    sum_reported,
    take_prompt_cache_directive,
    take_tool_choice_policy,
    truncate_at_first_stop,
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


# The one mapping of the provider's stream-error types onto failure codes. The
# capacity codes are retried by RetryWrappedLLMService; an unrecognized type is
# a non-retryable INVALID_RESPONSE.
_ANTHROPIC_STREAM_ERROR_CODES: dict[str, ProviderErrorCode] = {
    "overloaded_error": ProviderErrorCode.UNAVAILABLE,
    "rate_limit_error": ProviderErrorCode.RATE_LIMITED,
    "api_error": ProviderErrorCode.UNAVAILABLE,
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
        upstream_map = upstream if is_string_object_dict(upstream) else {}
        accumulator.stream_error = _classify_anthropic_stream_error(
            model_config,
            upstream_type=_string_field(upstream_map, "type"),
            upstream_message=_string_field(upstream_map, "message"),
        )
        return

    if event_type == "message_start":
        message = event.get("message")
        if is_string_object_dict(message):
            usage = message.get("usage")
            if is_string_object_dict(usage):
                accumulator.input_tokens = reported_count(usage, "input_tokens")
                accumulator.cached_input_tokens = reported_count(
                    usage, "cache_read_input_tokens"
                )
                accumulator.cache_write_input_tokens = reported_count(
                    usage, "cache_creation_input_tokens"
                )
        return

    if event_type == "content_block_delta":
        delta = event.get("delta")
        if is_string_object_dict(delta):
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
        if (
            isinstance(raw_index, int)
            and raw_index >= 0
            and is_string_object_dict(block)
        ):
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
        if is_string_object_dict(delta):
            stop_reason = _string_field(delta, "stop_reason")
            if stop_reason:
                accumulator.finish_reason = stop_reason
        usage = event.get("usage")
        if is_string_object_dict(usage):
            accumulator.output_tokens = reported_count(usage, "output_tokens")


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
            if not is_string_object_dict(block):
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
    events.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": body.get("stop_reason") or ""},
            "usage": {"output_tokens": reported_count(usage, "output_tokens")},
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

    def _client(
        self, access_token: str, accept: str, timeout: float | None
    ) -> AbstractAsyncContextManager[httpx.AsyncClient]:
        return host_configured_client(
            self._egress,
            ANTHROPIC_MESSAGES_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "anthropic-version": ANTHROPIC_API_VERSION,
                "anthropic-beta": ANTHROPIC_OAUTH_BETA,
                "Content-Type": "application/json",
                "Accept": accept,
                **claude_code_fingerprint_headers(),
            },
            timeout_seconds=timeout,
        )

    @staticmethod
    async def _raise_refusal(response: httpx.Response) -> None:
        if response.status_code >= 400:
            body = await response.aread()
            raise httpx.HTTPStatusError(
                "Anthropic Messages API request failed: "
                f"status={response.status_code} body={body[:2000]!r}",
                request=response.request,
                response=response,
            )

    async def stream_events(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> AsyncIterator[dict[str, object]]:
        async with self._client(access_token, "text/event-stream", timeout) as client:
            async with client.stream(
                "POST", ANTHROPIC_MESSAGES_URL, json=payload
            ) as response:
                await self._raise_refusal(response)
                async for line in response.aiter_lines():
                    event = read_stream_event(line)
                    if event is not None:
                        yield event

    async def send_response(
        self,
        *,
        access_token: str,
        payload: dict[str, object],
        timeout: float | None,
    ) -> dict[str, object]:
        async with self._client(access_token, "application/json", timeout) as client:
            response = await client.post(
                ANTHROPIC_MESSAGES_URL, json=payload, timeout=timeout
            )
            await self._raise_refusal(response)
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
        require_bound_model(
            "ClaudeCodeSubscriptionService.complete",
            bound=self.model_name,
            requested=model_name,
        )
        kwargs = dict(request_kwargs or {})
        tool_choice_policy = take_tool_choice_policy(kwargs, provider="Claude Code")
        cache_directive = take_prompt_cache_directive(kwargs, provider="Claude Code")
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
            cache_directive is not None
            and self.model_config.anthropic_cache_markers_proven
        ):
            # A verifiable fingerprint mismatch is a caller contract defect.
            messages = apply_anthropic_prompt_cache_directive(
                messages,
                cache_directive,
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
        stop_value = kwargs.get("stop")
        try:
            stop_sequences = stop_sequence_list(stop_value, provider="Claude Code")
        except ValueError:
            return Failure(
                _claude_code_error(
                    self.model_config,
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
                    tool_choice=anthropic_messages_tool_choice(tool_choice_policy),
                )
            )
        except Exception as exc:
            return Failure(
                _claude_code_error(
                    self.model_config,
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
                renewed = await reread_login(
                    partial(self._resolve_replacement_token, access_token), deadline
                )
                if renewed is None:
                    return Failure(error)
                prior_attempts = error.calls()
                access_token = renewed
                carried = (*carried, *claude_code_request_credentials(renewed))
            else:
                break

        content, matched_stop = truncate_at_first_stop(response.content, stop_sequences)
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
            return _claude_code_error(
                self.model_config,
                code=ProviderErrorCode.TIMEOUT,
                summary="Anthropic Messages API request timed out",
                context=stream_timeout_context(exc, details=str(exc)),
            )
        if isinstance(exc, httpx.TransportError):
            return _claude_code_error(
                self.model_config,
                code=ProviderErrorCode.TRANSPORT_FAILED,
                summary="Anthropic Messages API transport error",
                context={
                    "cause_type": cause_type(exc),
                    "details": str(exc),
                },
            )
        if isinstance(exc, httpx.HTTPStatusError):
            status_code = exc.response.status_code
            if status_code in CREDENTIAL_REJECTED_STATUS_CODES:
                return _claude_code_error(
                    self.model_config,
                    code=ProviderErrorCode.AUTHENTICATION_FAILED,
                    summary=(
                        "Claude Code subscription login was rejected and is "
                        "no longer usable"
                    ),
                    context={"status": status_code, "details": str(exc)},
                )
            response_text = _response_text(exc.response)
            if _is_context_overflow_message(response_text):
                code = ProviderErrorCode.CONTEXT_OVERFLOW
            elif _is_outdated_client_refusal(response_text):
                code = ProviderErrorCode.CLIENT_OUTDATED
            else:
                code = refused_status_code(status_code)
            context: dict[str, JsonValue] = {"status": status_code}
            if PROVIDER_ERROR_CATEGORY[code] is ProviderErrorCategory.CAPACITY:
                retry_delay = retry_after_seconds(
                    exc.response.headers.get("retry-after")
                )
                if retry_delay is not None:
                    context["retry_after_seconds"] = retry_delay
            return _claude_code_error(
                self.model_config,
                code=code,
                summary="Anthropic Messages API request failed",
                context=context,
            )
        if isinstance(exc, RuntimeError):
            return _claude_code_error(
                self.model_config,
                code=ProviderErrorCode.TRANSPORT_FAILED,
                summary="Anthropic Messages API request failed",
                context={"details": str(exc)},
            )
        return _claude_code_error(
            self.model_config,
            code=ProviderErrorCode.INVALID_RESPONSE,
            summary="Anthropic Messages API stream could not be assembled",
            context={
                "cause_type": cause_type(exc),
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
        timeout = _request_timeout(deadline)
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
            await close_stream(stream)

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
        timeout = _request_timeout(deadline)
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
        total_input_tokens = sum_reported(
            accumulator.input_tokens,
            accumulator.cached_input_tokens,
            accumulator.cache_write_input_tokens,
        )
        total_tokens = sum_reported(total_input_tokens, accumulator.output_tokens)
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


def _request_timeout(deadline: LocalDeadline) -> float | None:
    timeout = deadline.transport_timeout_seconds(anyio.current_time())
    if timeout is not None and timeout <= 0.0:
        raise _ClaudeCodeRequestNotSent(
            TimeoutError("Claude Code operation deadline expired")
        )
    return timeout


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
    if not is_string_object_dict(function) or not isinstance(call_id, str):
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
    if not is_string_object_dict(parsed):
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
        name, description, parameters = read_function_tool(
            raw_tool, location=f"Anthropic request tools[{index}]"
        )
        tools.append(
            {
                "name": name,
                "description": description,
                "input_schema": parameters,
            }
        )
    return tools


def _auth_file_path(model_config: ProviderModelConfig) -> Path | None:
    configured = _optional_string_arg(model_config, "auth_file")
    if configured is None:
        return None
    return Path(configured).expanduser()


_MEDIA_REGISTRY = MediaCapabilityRegistry.from_capabilities(
    CLAUDE_CODE_PROVIDER, METADATA.capabilities[0].media_capabilities
)


def _base64_block(kind: str, media_type: object, path: str) -> dict[str, object]:
    return {
        "type": kind,
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": prepare_media_bytes(path).base64,
        },
    }


def _anthropic_document(block: dict[str, object]) -> dict[str, object]:
    """The planned pages of one PDF as a single Messages ``document`` block.

    The planner selects the shown page alone, so a long file does not use up
    the pages one request may hold.
    """
    plan = MediaPresentationPlanner(_MEDIA_REGISTRY).plan(
        media_input_ref(block),
        MediaPlanningContext(provider=CLAUDE_CODE_PROVIDER, model=""),
    )
    path = (
        plan.source.path
        if selects_the_whole_pdf(plan)
        else render_presentation_artifacts(plan)[0].path
    )
    return _base64_block("document", "application/pdf", path)


def _anthropic_media_ref(block: dict[str, object]) -> dict[str, object]:
    media_type = block.get("media_type")
    path = block.get("path")
    if media_type in (
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    ) and isinstance(path, str):
        return _base64_block("image", media_type, path)
    if media_type == "application/pdf":
        try:
            return _anthropic_document(block)
        except (MediaBoundaryError, OSError) as exc:
            # The model is told below, so a PDF that cannot be prepared does
            # not end every later request of a conversation that shows it.
            logger.warning("[LLM/ClaudeCode] PDF not attached: {}", exc)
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
        elif role != "assistant" and block_type == AgentContentBlockKind.MEDIA_REF:
            blocks.append(_anthropic_media_ref(block))
        elif role != "assistant" and block_type in ("image", "document"):
            blocks.append(block)
        else:
            # Leaving it out would have the model answer a conversation it was
            # not shown. The Kernel writes no such block.
            raise ValueError(
                f"Anthropic {role} content cannot carry this {block_type!r} block"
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


def _claude_code_error(
    model_config: ProviderModelConfig,
    *,
    code: ProviderErrorCode,
    summary: str,
    context: Mapping[str, JsonValue],
    provider_called: bool = True,
) -> ProviderError:
    return provider_error(
        code,
        summary,
        provider=CLAUDE_CODE_PROVIDER,
        model=model_config.model_name,
        location=_COMPLETE_LOCATION,
        context=context,
        provider_called=provider_called,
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
        upstream = refused_request_text(
            _response_text(exc.response),
            error_type=type(exc).__name__,
            credentials=carried,
            status=exc.response.status_code,
        )
    else:
        return error
    return error.model_copy(
        update={"context": {**error.context, UPSTREAM_ERROR_KEY: upstream.as_details()}}
    )


def _response_text(response: httpx.Response) -> str:
    try:
        return response.text
    except httpx.ResponseNotRead:
        return ""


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
        code = ProviderErrorCode.CONTEXT_OVERFLOW
    else:
        code = _ANTHROPIC_STREAM_ERROR_CODES.get(
            upstream_type, ProviderErrorCode.INVALID_RESPONSE
        )
    return _claude_code_error(
        model_config,
        code=code,
        summary=f"Anthropic Messages API streamed a terminal error: {upstream_type}",
        context={
            "upstream_type": upstream_type,
            "upstream_message": upstream_message,
        },
    )


def _string_field(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if isinstance(value, str):
        return value
    return ""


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
    "ClaudeCodeMessagesClient",
    "ClaudeCodeMessagesRequestClient",
    "ClaudeCodeResponse",
    "ClaudeCodeSubscriptionService",
    "ClaudeCodeTokenProvider",
    "HttpxClaudeCodeMessagesClient",
]
