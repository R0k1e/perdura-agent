"""OpenAI Codex subscription inference through the ChatGPT Codex Responses route."""

import json
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Protocol, TypeGuard

import anyio
import httpx
from anyio.to_thread import run_sync
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonValue
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.native_calls import (
    NO_NATIVE_CALLS,
    NativeCallPart,
    NativeCalls,
    NativeCallShapeError,
    native_calls,
    output_limit_calls,
)
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    ILLMService,
    LLMMessage,
    ModelCompletion,
    NativeToolChoicePolicy,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
    UsageMetrics,
    take_prompt_session_id,
)
from perdura.abi.plugin.provider_pricing import estimate_usage_cost
from perdura.abi.plugin.provider_stream_liveness import iterate_with_idle_guard
from perdura.abi.plugin.responses_output import (
    assemble_responses_output_items,
    record_streamed_function_call,
)
from perdura.abi.plugin.upstream_error import (
    UPSTREAM_ERROR_KEY,
    error_body,
    upstream_error_text,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    OPENAI_CODEX_AUTH_ENV_VAR,
    OPENAI_CODEX_RESPONSES_BASE_URL,
    CodexCredentials,
    codex_request_credentials,
    default_codex_auth_file,
    read_replacement_codex_credentials,
    resolve_codex_api_base,
    resolve_codex_credentials,
)
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.builtin.openai_codex_provider.input_protocol import (
    chat_messages_to_responses_input,
    preflight_codex_api_kwargs,
)
from perdura.plugins.network_httpx import host_configured_client
from perdura.plugins.provider_http import retry_after_seconds
from perdura.primitive.identities import ContextId, RunId, StepId
from returns.result import Failure, Result, Success

_TOOL_CALLS_LOCATION = "CodexService._tool_calls_from_output_items"


@dataclass(frozen=True)
class CodexResponsesEvent:
    """One parsed streaming Responses event."""

    event: str
    data: dict[str, object]


@dataclass
class _CodexRequestState:
    provider_called: bool = False


class _CodexResponseFailure(Exception):
    def __init__(
        self, error: ProviderError, *, refused_before_stream: bool = False
    ) -> None:
        super().__init__(error.summary)
        self.error = error
        self.refused_before_stream = refused_before_stream


class CodexResponsesRequestRefused(RuntimeError):
    """The Codex endpoint answered a request with an error status."""

    def __init__(
        self,
        *,
        status: int,
        url: str,
        body: bytes,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(
            "Codex Responses request failed: "
            f"status={status} url={url} body={body[:2000]!r}"
        )
        self.status = status
        self.body = body
        self.retry_after = retry_after


def _stating_the_upstream_answer(
    error: ProviderError, exc: BaseException, carried: tuple[str, ...]
) -> ProviderError:
    """Add what the Codex endpoint itself answered, with the request's
    credentials masked: a terminal error event, or a refused request's body.

    A failure the upstream never answered -- a timeout, a transport error --
    is returned as it is.
    """

    if isinstance(exc, _CodexResponseFailure):
        message = error.context.get("upstream_message")
        if not isinstance(message, str) or not message:
            return error
        upstream = upstream_error_text(
            body={"message": message, "code": error.context.get("upstream_code")},
            text="",
            error_type=error.summary,
            credentials=carried,
        )
    elif isinstance(exc, CodexResponsesRequestRefused):
        response_text = exc.body.decode("utf-8", errors="replace")
        try:
            body = error_body(json.loads(response_text))
        except ValueError:
            body = None
        upstream = upstream_error_text(
            body=body,
            text=response_text,
            error_type=type(exc).__name__,
            credentials=carried,
            status=exc.status,
        )
    else:
        return error
    context = {**error.context, UPSTREAM_ERROR_KEY: upstream.as_details()}
    if "upstream_message" in context:
        context["upstream_message"] = upstream.message
    if "upstream_code" in context:
        context["upstream_code"] = upstream.code or ""
    return error.model_copy(update={"context": context})


class _CodexAuthenticationFailure(RuntimeError):
    """Codex local-subscription credentials could not be resolved."""


class CodexResponsesTransport(StrEnum):
    """Transport for ChatGPT Codex Responses calls.

    HTTP/SSE is the sole transport. A WebSocket transport (`"websocket"`/
    `"auto"`) existed here and was removed: live-tested against the real
    Codex subscription backend, it crashed 4/4 real invocations with an
    unhandled `RuntimeError` from an anyio cancel-scope violation in
    `WebSocketCodexResponsesClient`'s stream cleanup, never once completing
    a real request. HTTP is the default and the only working path.
    """

    HTTP = "http"


class CodexResponsesTerminalEvent(StrEnum):
    """Terminal events that end one Codex Responses operation."""

    COMPLETED = "response.completed"
    INCOMPLETE = "response.incomplete"
    FAILED = "response.failed"
    ERROR = "error"


class CodexCredentialProvider(Protocol):
    """Provides one ChatGPT/Codex credential snapshot."""

    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials: ...


class CodexResponsesClient(Protocol):
    """Transport boundary for Codex Responses requests.

    `payload` is the JSON body and `session_id` is a request header, so the
    conversation a request belongs to crosses this boundary as its own
    argument rather than as a field the body could ever carry.
    """

    def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float | None,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]: ...


class CodexCliAuthFileCredentialProvider:
    """Reads the local Codex CLI ChatGPT token without invoking Codex agent mode."""

    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        credentials = resolve_codex_credentials(_auth_file_path(model_config))
        if credentials.access_token is not None:
            return credentials
        raise RuntimeError(
            "Codex subscription token is not available: "
            f"set {OPENAI_CODEX_AUTH_ENV_VAR}, configure args.auth_file, "
            "or run `codex login`."
        )


class HttpxCodexResponsesClient:
    """HTTP/SSE client for ChatGPT Codex Responses."""

    def __init__(self, egress: HostConfiguredEgressFactory) -> None:
        self._egress = egress

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float | None,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        headers = _codex_request_headers(
            access_token, account_id, session_id=session_id
        )
        async with host_configured_client(
            self._egress,
            url,
            headers=headers,
            timeout_seconds=timeout,
        ) as client:
            async with client.stream("POST", url, json=payload) as response:
                if response.status_code >= 400:
                    raise CodexResponsesRequestRefused(
                        status=response.status_code,
                        url=url,
                        body=await response.aread(),
                        retry_after=retry_after_seconds(
                            response.headers.get("retry-after")
                        ),
                    )
                async for line in response.aiter_lines():
                    event = _parse_sse_line(line)
                    if event is not None:
                        yield event
                        if _terminal_event_type(event) is not None:
                            return


class CodexSubscriptionService:
    """ILLMService using the same non-agent Codex Responses route as OpenClaw PI."""

    def __init__(
        self,
        config: ProviderInferenceConfig,
        model_name: str,
        client: CodexResponsesClient,
        credentials_provider: CodexCredentialProvider | None = None,
    ) -> None:
        self.config = config
        self.model_name = model_name
        model_config = config.models.get(model_name)
        if model_config is None:
            raise ValueError(f"Unknown Codex subscription model: {model_name!r}")
        if model_config.stream is False:
            # The Codex subscription gateway
            # (chatgpt.com/backend-api/codex/responses) has no non-streaming
            # reply mode: it rejects a request whose "stream" field is absent
            # or false with a 400, so a Codex subscription request always
            # streams. Fail here, once and by name, instead of silently
            # overriding the configured value or leaving it to surface as a
            # retried transport failure on every request.
            raise ValueError(
                "CodexSubscriptionService: Codex subscription always streams; "
                f"model {model_name!r} is configured stream=false, which this "
                "provider cannot honor -- set stream=true or omit the field."
            )
        self.model_config = model_config
        self._http_client = client
        self._credentials_provider = (
            credentials_provider
            if credentials_provider is not None
            else CodexCliAuthFileCredentialProvider()
        )

    async def _collect_stream_output(
        self,
        *,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        session_id: str | None,
        request_state: _CodexRequestState,
    ) -> tuple[
        str,
        str | None,
        str,
        UsageMetrics,
        NativeCalls,
    ]:
        chunks: list[str] = []
        terminal_content: str | None = None
        reasoning_chunks: list[str] = []
        terminal_reasoning_content: str | None = None
        finish_reason = ""
        usage = UsageMetrics()
        tool_calls = NO_NATIVE_CALLS
        output_limit_content: str | None = None
        streamed_output_items: dict[int, dict[str, object]] = {}
        terminal_event: CodexResponsesTerminalEvent | None = None
        received_event = False
        stream = self._stream_events(
            access_token,
            account_id,
            payload,
            deadline=deadline,
            session_id=session_id,
            request_state=request_state,
        )
        started_at = perf_counter()
        logger.debug(
            "[LLM/CodexSubscription] stage=stream_open model={!r}",
            self.model_config.model_name,
        )
        try:
            with anyio.fail_after(_remaining_transport_timeout(deadline)):
                async for event in iterate_with_idle_guard(
                    stream,
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    model_name=self.model_config.model_name,
                    provider=OPENAI_CODEX_PROVIDER,
                ):
                    received_event = True
                    terminal_event = _terminal_event_type(event)
                    if terminal_event is not None:
                        logger.debug(
                            "[LLM/CodexSubscription] stage=terminal_receive "
                            "model={!r} terminal={!r} elapsed_ms={:.1f}",
                            self.model_config.model_name,
                            terminal_event.value,
                            (perf_counter() - started_at) * 1000,
                        )
                    if terminal_event in {
                        CodexResponsesTerminalEvent.FAILED,
                        CodexResponsesTerminalEvent.ERROR,
                    }:
                        # A failed response may still report what it billed,
                        # on itself or on an earlier event.
                        failed_usage = _extract_usage(event, self.model_config)
                        raise _CodexResponseFailure(
                            _codex_response_error(self.model_config, event).model_copy(
                                update={
                                    "usage": (
                                        failed_usage
                                        if failed_usage is not None
                                        else usage
                                    ).measured
                                }
                            )
                        )
                    delta = _extract_text_delta(event)
                    if delta:
                        chunks.append(delta)
                    reasoning_delta = _extract_reasoning_delta(event)
                    if reasoning_delta:
                        reasoning_chunks.append(reasoning_delta)
                    event_terminal_content = _extract_terminal_output_text(event)
                    if event_terminal_content:
                        terminal_content = event_terminal_content
                    event_terminal_reasoning = _extract_terminal_reasoning_content(
                        event
                    )
                    if event_terminal_reasoning:
                        terminal_reasoning_content = event_terminal_reasoning
                    event_finish = _extract_finish_reason(event)
                    if event_finish:
                        finish_reason = event_finish
                    event_usage = _extract_usage(event, self.model_config)
                    if event_usage is not None:
                        usage = event_usage
                    _record_streamed_output_item(event, streamed_output_items)
                    record_streamed_function_call(
                        streamed_output_items, event.event, event.data
                    )
                    try:
                        event_content, event_tool_calls = _extract_terminal_tool_calls(
                            event,
                            streamed_output_items,
                            terminal_content
                            if terminal_content is not None
                            else "".join(chunks),
                        )
                    except NativeCallShapeError as exc:
                        raise _CodexResponseFailure(
                            _codex_malformed_call_error(self.model_config, exc, usage)
                        ) from exc
                    if event_content is not None:
                        output_limit_content = event_content
                    if (
                        event_tool_calls.tool_calls
                        or event_tool_calls.malformed_call is not None
                    ):
                        tool_calls = event_tool_calls
                    if terminal_event is not None:
                        break
                    await anyio.sleep(0)
        except _CodexResponseFailure:
            raise
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise _CodexResponseFailure(
                _codex_timeout_error(
                    self.model_config,
                    exc,
                    timeout=deadline.transport_timeout_seconds(anyio.current_time()),
                ).model_copy(update={"usage": usage.measured})
            ) from exc
        except Exception as exc:
            if isinstance(exc, CodexResponsesRequestRefused):
                error = _codex_http_refusal_error(self.model_config, exc)
            elif isinstance(exc, ValueError) and not request_state.provider_called:
                error = _codex_configuration_error(self.model_config, exc)
            else:
                error = _codex_transport_error(
                    self.model_config,
                    exc,
                    codex_request_credentials(access_token, account_id),
                )
            raise _CodexResponseFailure(
                _stating_the_upstream_answer(
                    error, exc, codex_request_credentials(access_token, account_id)
                ).model_copy(update={"usage": usage.measured}),
                refused_before_stream=(
                    not received_event
                    and isinstance(exc, CodexResponsesRequestRefused)
                    and exc.status in CREDENTIAL_REJECTED_STATUS_CODES
                ),
            ) from exc
        finally:
            await _close_codex_stream(stream)
            logger.debug(
                "[LLM/CodexSubscription] stage=stream_cleanup "
                "model={!r} terminal={!r} elapsed_ms={:.1f}",
                self.model_config.model_name,
                terminal_event.value if terminal_event is not None else None,
                (perf_counter() - started_at) * 1000,
            )
        if terminal_event is None:
            raise _CodexResponseFailure(
                _codex_stream_truncated_error(self.model_config).model_copy(
                    update={"usage": usage.measured}
                )
            )
        if output_limit_content is not None:
            content = output_limit_content
        elif terminal_content is not None:
            content = terminal_content
        else:
            content = "".join(chunks)
        reasoning_content = (
            terminal_reasoning_content
            if terminal_reasoning_content is not None
            else ("".join(reasoning_chunks) or None)
        )
        return (
            content,
            reasoning_content,
            finish_reason,
            usage,
            tool_calls,
        )

    @staticmethod
    def _finalize_generation_content(
        *,
        content: str,
        stop_sequences: list[str],
        finish_reason: str,
        model_name: str,
        provider: str,
    ) -> tuple[str, str]:
        truncated_content, matched_stop = _truncate_at_first_stop(
            content,
            stop_sequences,
        )
        if matched_stop:
            finish_reason = "stop"
        return truncated_content, finish_reason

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
                "CodexSubscriptionService.complete: model_name does not match the "
                f"service's bound model; bound={self.model_name!r} "
                f"requested={model_name!r}"
            )
        # Copied so that taking the conversation identity out of it below
        # leaves the caller's own mapping untouched.
        kwargs = dict(request_kwargs or {})
        # Empty until the request is authenticated: a failure before that
        # carried nothing an upstream could echo.
        carried: tuple[str, ...] = ()
        request_state = _CodexRequestState()
        prior_attempts: tuple[ProviderAttempt, ...] = ()
        try:
            # Taken before anything builds a body from these kwargs: the
            # identity is a header, and removing it here is what makes reaching
            # the payload impossible rather than merely unintended.
            session_id = take_prompt_session_id(kwargs)
            # The Kernel attaches a PromptCacheDirective to every route's
            # request_kwargs (kernel/execution/agent_prompt_cache.py), but this
            # adapter reads none of it: measurement found the message-boundary
            # split and the derived prompt_cache_key both inert on the real
            # Codex subscription endpoint. The message list is sent exactly as the
            # Kernel projected it.
            payload = await run_sync(
                partial(
                    _build_codex_responses_payload,
                    self.model_config,
                    messages,
                    request_kwargs=kwargs,
                )
            )
            stop_sequences = _string_list_value(kwargs.get("stop"))
            credentials = await run_sync(self._resolve_credentials)
            while True:
                token = credentials.access_token
                if not token:
                    raise _CodexAuthenticationFailure(
                        "Codex subscription token is unavailable"
                    )
                account_id = credentials.account_id
                carried = codex_request_credentials(token, account_id)
                _remaining_transport_timeout(deadline)
                try:
                    (
                        raw_content,
                        reasoning_content,
                        finish_reason,
                        usage,
                        tool_calls,
                    ) = await self._collect_stream_output(
                        access_token=token,
                        account_id=account_id,
                        payload=payload,
                        deadline=deadline,
                        stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                        session_id=session_id,
                        request_state=request_state,
                    )
                except _CodexResponseFailure as exc:
                    if not exc.refused_before_stream or prior_attempts:
                        raise
                    renewed = None
                    with anyio.move_on_after(
                        deadline.transport_timeout_seconds(anyio.current_time())
                    ):
                        renewed = await run_sync(
                            read_replacement_codex_credentials,
                            self._resolve_credentials,
                            token,
                            abandon_on_cancel=True,
                        )
                    if renewed is None:
                        raise
                    prior_attempts = exc.error.calls()
                    credentials = renewed
                    request_state = _CodexRequestState()
                else:
                    break
            try:
                content, finish_reason = self._finalize_generation_content(
                    content=raw_content,
                    stop_sequences=stop_sequences,
                    finish_reason=finish_reason,
                    model_name=self.model_config.model_name,
                    provider=OPENAI_CODEX_PROVIDER,
                )
            except _CodexResponseFailure as exc:
                # An empty completion is still a call the provider billed.
                return Failure(
                    exc.error.model_copy(
                        update={
                            "usage": usage.measured,
                            "prior_attempts": prior_attempts,
                        }
                    )
                )
        except _CodexResponseFailure as exc:
            return Failure(
                _stating_the_upstream_answer(exc.error, exc, carried).model_copy(
                    update={
                        "provider_called": request_state.provider_called,
                        "prior_attempts": prior_attempts,
                    }
                )
            )
        except _CodexAuthenticationFailure as exc:
            return Failure(
                _codex_authentication_error(self.model_config, exc).model_copy(
                    update={"provider_called": False}
                )
            )
        except (TimeoutError, httpx.TimeoutException) as exc:
            return Failure(
                _codex_timeout_error(
                    self.model_config,
                    exc,
                    timeout=deadline.transport_timeout_seconds(anyio.current_time()),
                ).model_copy(
                    update={
                        "provider_called": request_state.provider_called,
                        "prior_attempts": prior_attempts,
                    }
                )
            )
        except httpx.HTTPError as exc:
            return Failure(
                _codex_transport_error(self.model_config, exc, carried).model_copy(
                    update={"provider_called": request_state.provider_called}
                )
            )
        except ValueError as exc:
            return Failure(
                _codex_configuration_error(self.model_config, exc).model_copy(
                    update={"provider_called": request_state.provider_called}
                )
            )
        except Exception as exc:
            return Failure(
                _stating_the_upstream_answer(
                    _codex_transport_error(self.model_config, exc, carried),
                    exc,
                    carried,
                ).model_copy(update={"provider_called": request_state.provider_called})
            )

        logger.debug(
            "[LLM/CodexSubscription] Completion received; chars={} finish_reason={}",
            len(content or ""),
            finish_reason or "stop",
        )
        return Success(
            ModelCompletion(
                content=content,
                usage=usage,
                prior_attempts=prior_attempts,
                finish_reason=finish_reason or "stop",
                reasoning_content=reasoning_content,
                tool_calls=tool_calls.tool_calls,
                additional_calls=tool_calls.additional_calls,
                malformed_call=tool_calls.malformed_call,
            )
        )

    def _resolve_credentials(self) -> CodexCredentials:
        try:
            return self._credentials_provider.resolve_credentials(self.model_config)
        except (RuntimeError, OSError) as exc:
            raise _CodexAuthenticationFailure(str(exc)) from exc

    async def _stream_events(
        self,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        *,
        deadline: LocalDeadline,
        session_id: str | None,
        request_state: _CodexRequestState,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        # Validates `args.transport`: HTTP is the sole remaining member, so a
        # misconfigured value (e.g. a lingering "websocket"/"auto") fails
        # here as a configuration error rather than being silently accepted.
        _codex_responses_transport(self.model_config)
        responses_url = _responses_url(self.model_config)
        timeout = _remaining_transport_timeout(deadline)
        stream = self._http_client.stream_events(
            url=responses_url,
            access_token=access_token,
            account_id=account_id,
            payload=payload,
            timeout=timeout,
            session_id=session_id,
        )
        request_state.provider_called = True
        try:
            async for event in stream:
                yield event
        finally:
            await _close_codex_stream(stream)


def _build_codex_responses_payload(
    model_config: ProviderModelConfig,
    messages: Sequence[LLMMessage],
    *,
    request_kwargs: Mapping[str, object] | None = None,
) -> dict[str, object]:
    # The Codex adapter sends the message list exactly as the Kernel
    # projected it: no message-boundary split and no derived
    # `prompt_cache_key`. Measurement found both realizations inert on the
    # real Codex subscription endpoint -- identical at a median of 99.3%
    # cached with or without them, and the derived key partitions nothing.
    request_options = dict(request_kwargs or {})
    raw_tool_choice_policy = request_options.pop(NATIVE_TOOL_CHOICE_POLICY_KEY, None)
    if raw_tool_choice_policy is not None and not isinstance(
        raw_tool_choice_policy, NativeToolChoicePolicy
    ):
        raise ValueError(
            "Codex native tool-choice policy must be a NativeToolChoicePolicy; "
            f"actual={type(raw_tool_choice_policy).__name__}"
        )
    instructions, _ = _split_responses_messages(messages)
    payload: dict[str, object] = {
        "model": model_config.model_name,
        "input": chat_messages_to_responses_input(
            messages,
            model=model_config.model_name,
        ),
        "store": False,
        # The Codex subscription gateway has no non-streaming reply mode; it
        # always receives stream=true, regardless of ModelConfig.stream.
        "stream": True,
    }
    payload.update(_codex_payload_options(model_config))
    if request_options.get("tools") is not None:
        payload["tools"] = _codex_request_tools(request_options["tools"])
    if raw_tool_choice_policy is NativeToolChoicePolicy.REQUIRED_SINGLE:
        payload["tool_choice"] = "required"
        payload["parallel_tool_calls"] = False
    elif raw_tool_choice_policy is NativeToolChoicePolicy.SINGLE:
        payload["parallel_tool_calls"] = False
    effort = model_config.reasoning_effort
    if effort is not None:
        existing_reasoning = payload.get("reasoning")
        reasoning = (
            dict(existing_reasoning) if isinstance(existing_reasoning, dict) else {}
        )
        reasoning["effort"] = effort
        payload["reasoning"] = reasoning
    if instructions:
        payload["instructions"] = instructions
    return preflight_codex_api_kwargs(payload)


def _codex_request_tools(raw_tools: object) -> list[dict[str, object]]:
    if not isinstance(raw_tools, list):
        raise ValueError("Codex request tools must be a list")
    tools: list[dict[str, object]] = []
    for index, raw_tool in enumerate(raw_tools):
        if not isinstance(raw_tool, Mapping):
            raise ValueError(f"Codex request tools[{index}] must be an object")
        tool = {str(key): value for key, value in raw_tool.items()}
        if tool.get("type") != "function":
            raise ValueError(f"Codex request tools[{index}] must have type='function'")
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Codex request tools[{index}] needs a non-empty name")
        tools.append(tool)
    return tools


def _codex_payload_options(model_config: ProviderModelConfig) -> dict[str, object]:
    allowed_keys = (
        "reasoning",
        "include",
        "parallel_tool_calls",
        "tool_choice",
    )
    options: dict[str, object] = {}
    for key in allowed_keys:
        value = model_config.args.get(key)
        if value is not None:
            options[key] = value
    reasoning_value = options.get("reasoning")
    reasoning = dict(reasoning_value) if isinstance(reasoning_value, Mapping) else {}
    reasoning["context"] = "current_turn"
    options["reasoning"] = reasoning
    return options


def _codex_responses_transport(
    model_config: ProviderModelConfig,
) -> CodexResponsesTransport:
    raw_transport = model_config.args.get("transport", CodexResponsesTransport.HTTP)
    if isinstance(raw_transport, CodexResponsesTransport):
        return raw_transport
    if isinstance(raw_transport, str):
        try:
            return CodexResponsesTransport(raw_transport)
        except ValueError as exc:
            expected = ", ".join(item.value for item in CodexResponsesTransport)
            raise ValueError(
                "Invalid Codex model config: args.transport must be one of "
                f"{expected}; got {raw_transport!r}"
            ) from exc
    raise ValueError(
        "Invalid Codex model config: args.transport must be a string; "
        f"got {type(raw_transport).__name__}"
    )


def _codex_request_headers(
    access_token: str,
    account_id: str | None,
    *,
    session_id: str | None,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": "Perdura",
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "originator": "codex_cli_rs",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    if session_id is not None:
        headers["session_id"] = session_id
    return headers


def _codex_timeout_error(
    model_config: ProviderModelConfig,
    exc: BaseException,
    *,
    timeout: float | None,
) -> ProviderError:
    # `exc.context` is present exactly when `exc` is a
    # `ProviderStreamIdleTimeout` the shared idle-liveness helper raised
    # (`provider_stream_liveness.py`); it carries the guardrail's own
    # `timeout_owner="transport"`/`transport_phase="idle"`/`timeout_seconds`,
    # which take precedence over this function's own deadline-derived
    # defaults below. A plain `TimeoutError`/`httpx.TimeoutException` from
    # the outer absolute-deadline backstop carries no `.context`, so
    # `timeout_owner` falls back to `"operation_deadline"`.
    context: dict[str, JsonValue] = {
        "provider": OPENAI_CODEX_PROVIDER,
        "model": model_config.model_name,
        "timeout_reason": "response_stream",
        "timeout_seconds": timeout,
        "cause_type": f"{type(exc).__module__}.{type(exc).__name__}",
    }
    context.update(getattr(exc, "context", {}))
    context.setdefault("timeout_owner", "operation_deadline")
    return ProviderError(
        category=ProviderErrorCategory.TRANSPORT,
        code=ProviderErrorCode.TIMEOUT,
        summary="Codex Responses request timed out",
        location="openai_codex_provider.complete",
        context=context,
    )


def _codex_transport_error(
    model_config: ProviderModelConfig,
    exc: BaseException,
    carried: tuple[str, ...],
) -> ProviderError:
    message = upstream_error_text(
        body=None,
        text=str(exc),
        error_type=type(exc).__name__,
        credentials=carried,
    ).message
    return ProviderError(
        category=ProviderErrorCategory.TRANSPORT,
        code=ProviderErrorCode.TRANSPORT_FAILED,
        summary=f"Codex Responses transport failed: {message}",
        location="openai_codex_provider.complete",
        context={
            "provider": OPENAI_CODEX_PROVIDER,
            "model": model_config.model_name,
            "cause_type": f"{type(exc).__module__}.{type(exc).__name__}",
        },
    )


def _codex_http_refusal_error(
    model_config: ProviderModelConfig,
    exc: CodexResponsesRequestRefused,
) -> ProviderError:
    try:
        body = json.loads(exc.body)
    except ValueError:
        body = {}
    error = body.get("error", {}) if isinstance(body, dict) else {}
    upstream_code = str(error.get("code", "")) if isinstance(error, dict) else ""
    if exc.status in CREDENTIAL_REJECTED_STATUS_CODES:
        category, code = (
            ProviderErrorCategory.AUTHENTICATION,
            ProviderErrorCode.AUTHENTICATION_FAILED,
        )
    elif upstream_code == "context_length_exceeded":
        category, code = (
            ProviderErrorCategory.RESPONSE,
            ProviderErrorCode.CONTEXT_OVERFLOW,
        )
    elif exc.status == 429:
        category, code = ProviderErrorCategory.CAPACITY, ProviderErrorCode.RATE_LIMITED
    elif exc.status == 408 or exc.status >= 500:
        category, code = ProviderErrorCategory.CAPACITY, ProviderErrorCode.UNAVAILABLE
    else:
        category, code = (
            ProviderErrorCategory.CONFIGURATION,
            ProviderErrorCode.INVALID_CONFIGURATION,
        )
    context: dict[str, JsonValue] = {
        "provider": OPENAI_CODEX_PROVIDER,
        "model": model_config.model_name,
        "status_code": exc.status,
        "upstream_code": upstream_code,
    }
    if exc.retry_after is not None and category is ProviderErrorCategory.CAPACITY:
        context["retry_after_seconds"] = exc.retry_after
    return ProviderError(
        category=category,
        code=code,
        summary=f"Codex Responses request refused (HTTP {exc.status})",
        location="openai_codex_provider.complete",
        context=context,
    )


def _codex_authentication_error(
    model_config: ProviderModelConfig,
    exc: _CodexAuthenticationFailure,
) -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.AUTHENTICATION,
        code=ProviderErrorCode.AUTHENTICATION_FAILED,
        summary=f"Codex subscription auth is unavailable: {exc}",
        location="openai_codex_provider.complete",
        context={
            "provider": OPENAI_CODEX_PROVIDER,
            "model": model_config.model_name,
        },
    )


def _codex_malformed_call_error(
    model_config: ProviderModelConfig,
    exc: NativeCallShapeError,
    usage: UsageMetrics,
) -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.RESPONSE,
        code=ProviderErrorCode.INVALID_RESPONSE,
        summary=f"Codex Responses function_call was malformed: {exc}",
        location="openai_codex_provider.complete",
        context={
            "provider": OPENAI_CODEX_PROVIDER,
            "model": model_config.model_name,
            **exc.context,
        },
        usage=usage.measured,
    )


def _codex_configuration_error(
    model_config: ProviderModelConfig,
    exc: ValueError,
) -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.CONFIGURATION,
        code=ProviderErrorCode.INVALID_CONFIGURATION,
        summary=f"Invalid Codex Provider configuration: {exc}",
        location="openai_codex_provider.complete",
        context={
            "provider": OPENAI_CODEX_PROVIDER,
            "model": model_config.model_name,
        },
    )


def _codex_stream_truncated_error(
    model_config: ProviderModelConfig,
) -> ProviderError:
    """Classify an upstream stream close before a terminal event as transport.

    The stream boundary has already received the provider's bytes, but no
    terminal Responses event arrived. That is distinct from a deterministic
    response-shape error: an upstream gateway can close a chunked stream after
    partial output, and the HTTP/SSE adapter may expose that close as ordinary
    iterator EOF rather than an ``httpx.HTTPError``. The reliability layer owns
    retry control, so this helper only supplies its existing transport signal.
    """
    return ProviderError(
        category=ProviderErrorCategory.TRANSPORT,
        code=ProviderErrorCode.TRANSPORT_FAILED,
        summary="Codex Responses stream ended before a terminal event",
        location="openai_codex_provider.stream",
        context={
            "provider": OPENAI_CODEX_PROVIDER,
            "model": model_config.model_name,
            "transport_phase": "response_stream",
        },
    )


def _codex_response_error(
    model_config: ProviderModelConfig,
    event: CodexResponsesEvent,
) -> ProviderError:
    upstream_error = event.data.get("error")
    response = event.data.get("response")
    if not _is_object_map(upstream_error) and _is_object_map(response):
        upstream_error = response.get("error")
    upstream_code = ""
    upstream_message = ""
    if _is_object_map(upstream_error):
        upstream_code = _string_field(upstream_error, "code")
        upstream_message = _string_field(upstream_error, "message")
    context: dict[str, JsonValue] = {
        "provider": OPENAI_CODEX_PROVIDER,
        "model": model_config.model_name,
        "event_type": event.event,
        "upstream_code": upstream_code,
        "upstream_message": upstream_message,
    }
    category, code = _codex_upstream_error_classification(upstream_code)
    return ProviderError(
        category=category,
        code=code,
        summary=f"Codex Responses reported terminal failure: {event.event}",
        location="openai_codex_provider.complete",
        context=context,
    )


def _codex_upstream_error_classification(
    upstream_code: str,
) -> tuple[ProviderErrorCategory, ProviderErrorCode]:
    if upstream_code in {
        "server_error",
        "service_unavailable",
        "overloaded_error",
        "server_is_overloaded",
    }:
        return ProviderErrorCategory.CAPACITY, ProviderErrorCode.UNAVAILABLE
    if upstream_code in {"rate_limit_error", "rate_limit_exceeded"}:
        return ProviderErrorCategory.CAPACITY, ProviderErrorCode.RATE_LIMITED
    if upstream_code == "context_length_exceeded":
        return ProviderErrorCategory.RESPONSE, ProviderErrorCode.CONTEXT_OVERFLOW
    return ProviderErrorCategory.RESPONSE, ProviderErrorCode.INVALID_RESPONSE


def _split_responses_messages(
    messages: Sequence[LLMMessage],
) -> tuple[str, list[dict[str, str]]]:
    instructions: list[str] = []
    input_messages: list[dict[str, str]] = []
    for message in messages:
        role = message["role"]
        content = _format_message_content(message["content"])
        if role == "system":
            instructions.append(content)
            continue
        input_messages.append({"role": _responses_role(role), "content": content})
    return "\n\n".join(instructions), input_messages


def _responses_role(role: str) -> str:
    if role in {"user", "assistant"}:
        return role
    return "user"


def _format_message_content(content: str | list[dict[str, object]]) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for item in content:
        block_type = item.get("type")
        if block_type == "text":
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
                continue
        parts.append(json.dumps(item, ensure_ascii=False, default=str))
    return "\n".join(parts)


def _responses_url(model_config: ProviderModelConfig) -> str:
    base_url = _resolve_api_base(model_config)
    return f"{base_url.rstrip('/')}/responses"


def _resolve_api_base(model_config: ProviderModelConfig) -> str:
    return resolve_codex_api_base(model_config.api_base)


def _auth_file_path(model_config: ProviderModelConfig) -> Path:
    configured = _optional_string_arg(model_config, "auth_file")
    if configured:
        return Path(configured).expanduser()
    return default_codex_auth_file()


def _terminal_event_type(
    event: CodexResponsesEvent,
) -> CodexResponsesTerminalEvent | None:
    for terminal_event in CodexResponsesTerminalEvent:
        if event.event == terminal_event.value:
            return terminal_event
    return None


async def _close_codex_stream(stream: AsyncGenerator[CodexResponsesEvent]) -> None:
    with anyio.CancelScope(shield=True):
        await stream.aclose()


def _remaining_transport_timeout(deadline: LocalDeadline) -> float | None:
    remaining = deadline.transport_timeout_seconds(anyio.current_time())
    if remaining is not None and remaining <= 0.0:
        raise TimeoutError("Codex transport reached the operation deadline")
    return remaining


def _parse_sse_line(line: str) -> CodexResponsesEvent | None:
    if not line.startswith("data:"):
        return None
    raw_data = line.removeprefix("data:").strip()
    if not raw_data or raw_data == "[DONE]":
        return None
    parsed = json.loads(raw_data)
    if not isinstance(parsed, dict):
        return None
    event = parsed.get("type") or parsed.get("event") or ""
    return CodexResponsesEvent(event=str(event), data=parsed)


def _extract_text_delta(event: CodexResponsesEvent) -> str:
    if event.event != "response.output_text.delta":
        return ""
    delta = event.data.get("delta")
    if isinstance(delta, str):
        return delta
    return ""


def _extract_reasoning_delta(event: CodexResponsesEvent) -> str:
    """One reasoning-summary text delta, present only when Codex streamed one.

    `response.reasoning_summary_text.delta` is the Responses API streaming
    counterpart of a terminal `type: "reasoning"` output item's `summary`
    text (OpenAI Responses API event taxonomy).
    """
    if event.event != "response.reasoning_summary_text.delta":
        return ""
    delta = event.data.get("delta")
    return delta if isinstance(delta, str) else ""


def _extract_terminal_output_text(event: CodexResponsesEvent) -> str:
    if event.event == "response.output_text.done":
        return _string_field(event.data, "text")
    terminal_event = _terminal_event_type(event)
    if terminal_event not in {
        CodexResponsesTerminalEvent.COMPLETED,
        CodexResponsesTerminalEvent.INCOMPLETE,
    }:
        return ""
    response = event.data.get("response")
    if not _is_object_map(response):
        return ""
    direct_output_text = _string_field(response, "output_text")
    if direct_output_text:
        return direct_output_text
    output = response.get("output")
    if not isinstance(output, list):
        return ""
    output_text_parts: list[str] = []
    for output_item in output:
        if not _is_object_map(output_item):
            continue
        content = output_item.get("content")
        if not isinstance(content, list):
            continue
        for content_item in content:
            if not _is_object_map(content_item):
                continue
            if _string_field(content_item, "type") != "output_text":
                continue
            text = _string_field(content_item, "text")
            if text:
                output_text_parts.append(text)
    return "".join(output_text_parts)


def _extract_terminal_reasoning_content(event: CodexResponsesEvent) -> str:
    """Reasoning-summary text from a terminal event's `response.output` list.

    A `type: "reasoning"` output item carries its text as `summary`, a list of
    `{"type": "summary_text", "text": ...}` blocks (OpenAI Responses API).
    """
    terminal_event = _terminal_event_type(event)
    if terminal_event not in {
        CodexResponsesTerminalEvent.COMPLETED,
        CodexResponsesTerminalEvent.INCOMPLETE,
    }:
        return ""
    response = event.data.get("response")
    if not _is_object_map(response):
        return ""
    output = response.get("output")
    if not isinstance(output, list):
        return ""
    reasoning_parts: list[str] = []
    for output_item in output:
        if not _is_object_map(output_item) or output_item.get("type") != "reasoning":
            continue
        summary = output_item.get("summary")
        if not isinstance(summary, list):
            continue
        for summary_item in summary:
            if not _is_object_map(summary_item):
                continue
            text = _string_field(summary_item, "text")
            if text:
                reasoning_parts.append(text)
    return "".join(reasoning_parts)


def _call_parts_from_output_items(items: Sequence[object]) -> list[NativeCallPart]:
    """The ``function_call`` items of a Responses ``output``, in order."""

    return [
        NativeCallPart(
            call_id=_string_field(item, "call_id") or _string_field(item, "id"),
            name=_string_field(item, "name"),
            arguments=item.get("arguments"),
        )
        for item in items
        if _is_object_map(item) and item.get("type") == "function_call"
    ]


def _tool_calls_from_output_items(items: Sequence[object]) -> NativeCalls:
    """The native calls of a sequence of Responses ``output`` items, in order.

    Fed the items `assemble_responses_output_items` read from the stream and
    the terminal snapshot. Only a malformed first call refuses the response.
    """
    return native_calls(
        _call_parts_from_output_items(items),
        location=_TOOL_CALLS_LOCATION,
    )


def _extract_terminal_tool_calls(
    event: CodexResponsesEvent,
    streamed_output_items: Mapping[int, dict[str, object]],
    assistant_text: str,
) -> tuple[str | None, NativeCalls]:
    """Project a terminal event's ``function_call`` items into the ABI shape.

    The items are the stream's own items with the terminal snapshot's other
    identities appended: a backend's terminal snapshot is not always
    backfilled with every item already observed during the stream (confirmed
    by live reproduction against the real Codex subscription backend). An
    incomplete reply is read as an output-limit reply, whose replacement
    content is returned beside its calls; every other reply returns None.
    """

    terminal_event = _terminal_event_type(event)
    if terminal_event not in {
        CodexResponsesTerminalEvent.COMPLETED,
        CodexResponsesTerminalEvent.INCOMPLETE,
    }:
        return None, NO_NATIVE_CALLS
    response = event.data.get("response")
    terminal_output: Sequence[object] = ()
    if _is_object_map(response):
        raw_output = response.get("output")
        if isinstance(raw_output, list):
            terminal_output = raw_output
    items = assemble_responses_output_items(streamed_output_items, terminal_output)
    if terminal_event is CodexResponsesTerminalEvent.INCOMPLETE:
        return output_limit_calls(
            _call_parts_from_output_items(items),
            assistant_text,
            location=_TOOL_CALLS_LOCATION,
        )
    return None, _tool_calls_from_output_items(items)


def _record_streamed_output_item(
    event: CodexResponsesEvent,
    streamed_output_items: dict[int, dict[str, object]],
) -> None:
    if event.event != "response.output_item.done":
        return
    item = event.data.get("item")
    if not _is_object_map(item):
        return
    raw_index = event.data.get("output_index")
    index = raw_index if isinstance(raw_index, int) else len(streamed_output_items)
    streamed_output_items[index] = item


def _extract_finish_reason(event: CodexResponsesEvent) -> str:
    terminal_event = _terminal_event_type(event)
    if (
        terminal_event is CodexResponsesTerminalEvent.COMPLETED
        or event.event == "response.output_text.done"
    ):
        return "stop"
    if terminal_event is CodexResponsesTerminalEvent.INCOMPLETE:
        return "length"
    return ""


def _extract_usage(
    event: CodexResponsesEvent, model_config: ProviderModelConfig
) -> UsageMetrics | None:
    response = event.data.get("response")
    if _is_object_map(response):
        usage = response.get("usage")
    else:
        usage = event.data.get("usage")
    if not _is_object_map(usage):
        return None
    input_tokens = _combine_optional_max(
        _optional_int_field(usage, "input_tokens"),
        _optional_int_field(usage, "prompt_tokens"),
    )
    output_tokens = _combine_optional_max(
        _optional_int_field(usage, "output_tokens"),
        _optional_int_field(usage, "completion_tokens"),
    )
    # A field the provider did not send stays None all the way through: no
    # count here is ever estimated from another one (USAGE-AUTH-002),
    # mirroring `perdura.plugins.builtin.litellm.service._usage_metrics_from_raw`.
    total_tokens = _optional_int_field(usage, "total_tokens")
    input_details = usage.get("input_tokens_details")
    prompt_details = usage.get("prompt_tokens_details")
    cached_tokens = _combine_optional_max(
        _optional_int_field(input_details, "cached_tokens")
        if _is_object_map(input_details)
        else None,
        _optional_int_field(prompt_details, "cached_tokens")
        if _is_object_map(prompt_details)
        else None,
    )
    cache_write_tokens = _combine_optional_max(
        _optional_int_field(input_details, "cache_write_tokens")
        if _is_object_map(input_details)
        else None,
        _optional_int_field(prompt_details, "cache_write_tokens")
        if _is_object_map(prompt_details)
        else None,
    )
    if (
        cached_tokens is not None
        and input_tokens is not None
        and cached_tokens > input_tokens
    ):
        # cached_tokens is a breakdown of input_tokens, never an addition to it.
        # Clamping here would hide a provider whose accounting disagrees.
        raise ValueError(
            "Codex usage reports more cached input than input; "
            f"model={model_config.model_name!r} input={input_tokens} "
            f"cached={cached_tokens} output={output_tokens}"
        )
    if (
        cache_write_tokens is not None
        and input_tokens is not None
        and cache_write_tokens > input_tokens - (cached_tokens or 0)
    ):
        raise ValueError(
            "Codex usage reports more cache writes than uncached input; "
            f"model={model_config.model_name!r} input={input_tokens} "
            f"cached={cached_tokens} writes={cache_write_tokens} "
            f"output={output_tokens}"
        )
    output_details = usage.get("output_tokens_details")
    reasoning_tokens = (
        _optional_int_field(output_details, "reasoning_tokens")
        if _is_object_map(output_details)
        else None
    )
    # A subscription call is not itemised by the provider, so the cost is what
    # these tokens would have cost at the configured prices.
    usage_metrics = UsageMetrics(
        input_tokens=input_tokens,
        cached_input_tokens=cached_tokens,
        cache_write_input_tokens=cache_write_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        reasoning_tokens=reasoning_tokens,
    )
    return estimate_usage_cost(usage_metrics, model_config)


def _optional_int_field(value: Mapping[str, object], key: str) -> int | None:
    """A count the provider actually reported, or None when it did not.

    A missing, non-numeric, or boolean field stays None rather than reading
    as zero: every `UsageMetrics` token field this backs must never fabricate
    a count a provider never sent (USAGE-AUTH-002),
    mirroring `perdura.plugins.builtin.litellm.service._usage_value`.
    """
    raw_value = value.get(key)
    if isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, int):
        return raw_value
    if isinstance(raw_value, float) and raw_value.is_integer():
        return int(raw_value)
    return None


def _combine_optional_max(*values: int | None) -> int | None:
    """The largest reported candidate, or None when none of them reported.

    Mirrors `perdura.plugins.builtin.litellm.service._combine_optional_max`:
    picks the larger of two mutually-exclusive field spellings (e.g. the
    Responses API's `input_tokens` vs a Chat-Completions-shaped
    `prompt_tokens`) without letting an absent candidate read as zero.
    """
    present = tuple(value for value in values if value is not None)
    return max(present) if present else None


def _string_field(value: Mapping[str, object], key: str) -> str:
    raw_value = value.get(key)
    if isinstance(raw_value, str):
        return raw_value
    return ""


def _is_object_map(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _optional_string_arg(model_config: ProviderModelConfig, key: str) -> str | None:
    raw_value = model_config.args.get(key)
    if raw_value is None or raw_value == "":
        return None
    if isinstance(raw_value, str):
        return raw_value
    raise ValueError(f"Invalid Codex model config: args.{key} must be a string")


def _string_list_value(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return [item for item in value if isinstance(item, str)]
    raise ValueError("Invalid Codex Responses stop value: expected string or list[str]")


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


def build_codex_service(
    egress: HostConfiguredEgressFactory,
    config: ProviderInferenceConfig,
    model_name: str,
) -> ILLMService:
    return CodexSubscriptionService(
        config,
        model_name,
        HttpxCodexResponsesClient(egress),
    )


__all__ = [
    "OPENAI_CODEX_AUTH_ENV_VAR",
    "OPENAI_CODEX_RESPONSES_BASE_URL",
    "CodexCredentialProvider",
    "CodexResponsesClient",
    "CodexResponsesEvent",
    "CodexResponsesTerminalEvent",
    "CodexResponsesTransport",
    "CodexSubscriptionService",
    "build_codex_service",
]
