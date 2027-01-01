"""API-key-backed server-side web-search executors for litellm's protocols.

One executor per wire protocol the litellm provider family declares, each
speaking the protocol its own capability's inference already speaks:
Chat Completions, Responses, and Anthropic Messages. All three authorize with
the configured API key and call the same ``litellm.aresponses`` /
``litellm.acompletion`` client ``LiteLLMService.complete`` uses. Row
collection stays in ``perdura.abi.plugin.provider_search``.
"""

from __future__ import annotations

import os
from collections.abc import (
    AsyncIterable,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
)
from contextlib import contextmanager
from enum import Enum

import anyio
import httpx
from perdura.abi.execution.syscall_wait import off_the_event_loop
from perdura.abi.json import JsonObject
from perdura.abi.plugin.provider import ProviderModelMetadata, WireProtocol
from perdura.abi.plugin.provider_search import (
    ANTHROPIC_MESSAGES_WEB_SEARCH_MAX_USES,
    ANTHROPIC_MESSAGES_WEB_SEARCH_TOOL_TYPE,
    RESPONSES_WEB_SEARCH_INCLUDE,
    RESPONSES_WEB_SEARCH_INCLUDE_WITHOUT_RESULTS,
    PreparedProviderSearchRoute,
    ProviderSearchError,
    ProviderSearchRequest,
    ProviderSearchRow,
    SearchStreamState,
    collect_anthropic_messages_web_search_event,
    collect_chat_completions_web_search_event,
    collect_responses_web_search_event,
    is_search_request_refusal,
    mapping_value,
    rows_or_empty_error,
    search_status_error,
)
from perdura.plugins.builtin.litellm.capabilities import (
    LITELLM_WIRE_PROTOCOL_BY_PROVIDER,
    configured_api_base,
    litellm_model_name,
)
from perdura.plugins.builtin.litellm.credentials import litellm_request_credentials
from perdura.plugins.builtin.litellm.discovery import resolve_litellm_provider_runtime
from perdura.plugins.builtin.litellm.endpoint import (
    ConfiguredEndpoint,
    RequestLeavesConfiguration,
)
from perdura.plugins.builtin.litellm.sdk import litellm
from perdura.plugins.builtin.litellm.stream_owner import (
    anthropic_stream_client,
    deadline_scope,
    end_stream_without_finish_reason,
    fixed_transport_timeout,
    own_stream,
)
from perdura.plugins.provider_http import require_search_model

type LiteLLMSearchKwargs = dict[str, object]
type LiteLLMSearchCall = Callable[..., Awaitable[object]]
type SearchEventCollector = Callable[[Mapping[str, object], SearchStreamState], object]
type SearchObjectCollector = Callable[[object, SearchStreamState], None]

_ANTHROPIC_SEARCH_MAX_TOKENS = 4096
_ANTHROPIC_SEARCH_INSTRUCTION = (
    "Search the web for the user's query using the web_search tool and report "
    "the most relevant results. Do not answer from prior knowledge without "
    "searching first."
)
_RESPONSES_TERMINAL_EVENT_TYPES = frozenset(
    {"response.completed", "response.incomplete", "response.failed", "error"}
)


def prepare_litellm_search_route(
    configuration: ProviderModelMetadata,
) -> PreparedProviderSearchRoute:
    """Freeze endpoint configuration without invoking SDK credential discovery.

    The private request must retain this base. Passing None would let the SDK
    choose another endpoint from the process environment.
    """
    provider = configuration.provider.strip().casefold()
    protocol = LITELLM_WIRE_PROTOCOL_BY_PROVIDER.get(provider)
    if protocol is None:
        raise ValueError("The selected LiteLLM provider declares no search protocol")
    prefix, _ = resolve_litellm_provider_runtime(provider)
    base = configured_api_base(configuration)
    if protocol is WireProtocol.ANTHROPIC_MESSAGES:
        disable_suffix = (
            os.environ.get("LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX", "")
            .strip()
            .casefold()
            == "true"
        )
        endpoint = (
            base
            if disable_suffix or base.endswith("/v1/messages")
            else base + "/v1/messages"
        )
        # Pass the provider's resolved URL as the admitted request base.
        base = endpoint
    else:
        base = base.rstrip("/")
        path = (
            "responses"
            if protocol is WireProtocol.OPENAI_RESPONSES
            else "chat/completions"
        )
        endpoint = base + "/" + path
    return PreparedProviderSearchRoute(
        model=litellm_model_name(prefix, configuration.model_name),
        api_base=base,
        endpoint_identity=endpoint,
    )


@contextmanager
def _on_the_configured_endpoint(
    request: ProviderSearchRequest, provider: str
) -> Iterator[None]:
    """Hold a search to the endpoint inference uses, as inference is held."""

    api_base = configured_api_base(
        ProviderModelMetadata(
            model_name=request.model, provider=provider, api_base=request.api_base
        )
    )
    try:
        with (
            ConfiguredEndpoint(api_base, keys=None).held(),
            deadline_scope(request.deadline),
        ):
            yield
    except RequestLeavesConfiguration as error:
        raise ProviderSearchError(str(error), retryable=False) from error


async def litellm_responses_search(
    request: ProviderSearchRequest,
) -> tuple[ProviderSearchRow, ...]:
    """Run web search through the configured API-key Responses endpoint."""

    with _on_the_configured_endpoint(request, "responses"):
        return await _run_responses_search(request)


async def _run_responses_search(
    request: ProviderSearchRequest,
) -> tuple[ProviderSearchRow, ...]:
    payload: JsonObject = {
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": request.query}]}
        ],
        "stream": True,
        "store": False,
        "tools": [{"type": "web_search"}],
        "tool_choice": "required",
    }
    kwargs = _client_kwargs(request, payload, protocol="Responses")
    masked = litellm_request_credentials(request.api_key, kwargs)
    try:
        result = await _invoke_litellm(
            "responses",
            {**kwargs, "include": list(RESPONSES_WEB_SEARCH_INCLUDE)},
            query=request.query,
            num=request.num_results,
            api_key=request.api_key,
            arguments=kwargs,
        )
    except ProviderSearchError as refusal:
        if not is_search_request_refusal(refusal.status_code):
            raise
        result = await _invoke_litellm(
            "responses",
            {
                **kwargs,
                "include": list(RESPONSES_WEB_SEARCH_INCLUDE_WITHOUT_RESULTS),
            },
            query=request.query,
            num=request.num_results,
            api_key=request.api_key,
            arguments=kwargs,
        )
    state = SearchStreamState()
    await _collect_stream_or_object(
        result,
        state,
        on_event=collect_responses_web_search_event,
        on_object=_collect_responses_object,
    )
    return rows_or_empty_error(
        query=request.query,
        num=request.num_results,
        state=state,
        credentials=masked,
    )


async def litellm_chat_completions_search(
    request: ProviderSearchRequest,
) -> tuple[ProviderSearchRow, ...]:
    """Run web search through the configured API-key Chat Completions endpoint.

    Chat Completions carries hosted web search as the ``web_search_options``
    request option rather than as a tool, and answers with ``url_citation``
    annotations on the assistant message.

    It is narrower than the Responses route in a way the caller cannot fix
    from here: OpenAI serves web search over Chat Completions only for
    search-specialized models, so this request searches when ``request.model``
    is one and returns an ordinary un-searched completion when it is not. The
    active agent's own model is usually not one. That is deliberately left as
    a runtime outcome rather than a precondition checked here -- a model
    allowlist in this executor would be a second authority over which
    deployments can search, and would go stale against every provider that
    adds the capability. A response carrying no citations raises the retryable
    provider error, so the search fails rather than returning an unsearched
    answer as a search result.

    Whether the endpoint behind a configured ``api_base`` implements the
    option at all is likewise not probed here.
    """

    payload: JsonObject = {
        "messages": [{"role": "user", "content": request.query}],
        "stream": True,
        "web_search_options": {},
    }
    kwargs = _client_kwargs(request, payload, protocol="Chat Completions")
    with _on_the_configured_endpoint(request, "openai"):
        result = await _invoke_litellm(
            "chat",
            kwargs,
            query=request.query,
            num=request.num_results,
            api_key=request.api_key,
        )
        state = SearchStreamState()
        await _collect_stream_or_object(
            result,
            state,
            on_event=collect_chat_completions_web_search_event,
            on_object=_collect_chat_object,
        )
    return rows_or_empty_error(
        query=request.query,
        num=request.num_results,
        state=state,
        credentials=litellm_request_credentials(request.api_key, {}),
    )


async def litellm_anthropic_messages_search(
    request: ProviderSearchRequest,
) -> tuple[ProviderSearchRow, ...]:
    """Run web search through the configured API-key Anthropic Messages endpoint."""

    payload: JsonObject = {
        "max_tokens": _ANTHROPIC_SEARCH_MAX_TOKENS,
        "stream": True,
        "system": _ANTHROPIC_SEARCH_INSTRUCTION,
        "messages": [{"role": "user", "content": request.query}],
        "tools": [
            {
                "type": ANTHROPIC_MESSAGES_WEB_SEARCH_TOOL_TYPE,
                "name": "web_search",
                "max_uses": ANTHROPIC_MESSAGES_WEB_SEARCH_MAX_USES,
            }
        ],
    }
    kwargs = _client_kwargs(request, payload, protocol="Anthropic Messages")
    kwargs["custom_llm_provider"] = "anthropic"
    kwargs["client"] = anthropic_stream_client()
    with _on_the_configured_endpoint(request, "anthropic"):
        result = await _invoke_litellm(
            "chat",
            kwargs,
            query=request.query,
            num=request.num_results,
            api_key=request.api_key,
        )
        state = SearchStreamState()
        await _collect_stream_or_object(
            result,
            state,
            on_event=_collect_anthropic_event,
            on_object=_collect_anthropic_object,
        )
    return rows_or_empty_error(
        query=request.query,
        num=request.num_results,
        state=state,
        credentials=litellm_request_credentials(request.api_key, {}),
    )


def _require_api_key(request: ProviderSearchRequest, *, protocol: str) -> str:
    api_key = (request.api_key or "").strip()
    if not api_key:
        raise ProviderSearchError(
            f"{protocol} API key unavailable for provider web search.",
            retryable=True,
        )
    return api_key


def _client_kwargs(
    request: ProviderSearchRequest,
    payload: JsonObject,
    *,
    protocol: str,
) -> LiteLLMSearchKwargs:
    kwargs: LiteLLMSearchKwargs = {
        **payload,
        "model": require_search_model(request, provider=protocol),
        "num_retries": 0,
        "api_key": _require_api_key(request, protocol=protocol),
    }
    if request.api_base:
        kwargs["api_base"] = request.api_base
    timeout = _timeout_seconds(request)
    if timeout is not None:
        kwargs["timeout"] = timeout
    return kwargs


def _timeout_seconds(request: ProviderSearchRequest) -> float | None:
    if request.deadline is None:
        return None
    remaining = request.deadline.transport_timeout_seconds(anyio.current_time())
    if remaining is None:
        return None
    if remaining <= 0.0:
        raise TimeoutError("LiteLLM web search operation deadline expired")
    return fixed_transport_timeout(remaining)


async def _invoke_litellm(
    protocol: str,
    kwargs: LiteLLMSearchKwargs,
    *,
    query: str,
    num: int,
    api_key: str | None,
    arguments: Mapping[str, object] | None = None,
) -> object:
    def resolve() -> LiteLLMSearchCall:
        return litellm.aresponses if protocol == "responses" else litellm.acompletion

    call = await off_the_event_loop(resolve)
    try:
        return await call(**kwargs)
    except ProviderSearchError:
        raise
    except TimeoutError:
        raise
    except litellm.Timeout as exc:
        # The SDK wraps a transport timeout with an HTTP-shaped status. Keep
        # its transport meaning so the selected route owns its bounded retry.
        raise httpx.ReadTimeout(str(exc)) from exc
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            parsed = getattr(exc, "body", None)
            raise search_status_error(
                query=query,
                num=num,
                status_code=status_code,
                body=b"",
                credentials=litellm_request_credentials(api_key, arguments or {}),
                parsed_body=parsed if isinstance(parsed, Mapping) else None,
                text=str(exc),
            ) from exc
        raise


async def _collect_stream_or_object(
    result: object,
    state: SearchStreamState,
    *,
    on_event: SearchEventCollector,
    on_object: SearchObjectCollector,
) -> None:
    if not isinstance(result, AsyncIterable):
        on_object(result, state)
        return
    async with own_stream(result):
        async for event in end_stream_without_finish_reason(result):
            mapped = _as_event_mapping(event)
            if mapped is not None:
                on_event(mapped, state)
            if state.finished:
                break


def _collect_anthropic_event(
    event: Mapping[str, object], state: SearchStreamState
) -> None:
    """Hand one litellm Anthropic stream chunk to the protocol's collector.

    litellm does not pass the wire's ``content_block_start`` through: it puts
    every result block received so far on the chunk that completes one, under
    ``provider_specific_fields.web_search_results``.
    """

    blocks = _litellm_anthropic_result_blocks(event)
    if not blocks:
        collect_anthropic_messages_web_search_event(event, state)
        return
    for block in blocks:
        collect_anthropic_messages_web_search_event(
            {"type": "content_block_start", "content_block": block}, state
        )


def _litellm_anthropic_result_blocks(event: Mapping[str, object]) -> list[object]:
    choices = event.get("choices")
    if not isinstance(choices, list):
        return []
    blocks: list[object] = []
    for choice in choices:
        for key in ("delta", "message"):
            fields = mapping_value(
                mapping_value(choice, key), "provider_specific_fields"
            )
            results = mapping_value(fields, "web_search_results")
            if isinstance(results, list):
                blocks.extend(results)
    return blocks


def _collect_responses_object(result: object, state: SearchStreamState) -> None:
    mapped = _as_event_mapping(result)
    if mapped is None:
        return
    event_type = str(mapped.get("type") or "")
    event = (
        mapped
        if event_type in _RESPONSES_TERMINAL_EVENT_TYPES
        else {"type": "response.completed", "response": mapped}
    )
    collect_responses_web_search_event(event, state)


def _collect_chat_object(result: object, state: SearchStreamState) -> None:
    mapped = _as_event_mapping(result)
    if mapped is not None:
        collect_chat_completions_web_search_event(mapped, state)


def _collect_anthropic_object(result: object, state: SearchStreamState) -> None:
    mapped = _as_event_mapping(result)
    if mapped is None:
        return
    if mapped.get("type") == "content_block_start":
        collect_anthropic_messages_web_search_event(mapped, state)
        return
    content = mapped.get("content")
    blocks = (
        content
        if isinstance(content, list)
        else _litellm_anthropic_result_blocks(mapped)
    )
    for block in blocks:
        collect_anthropic_messages_web_search_event(
            {"type": "content_block_start", "content_block": block},
            state,
        )


def _as_event_mapping(value: object) -> dict[str, object] | None:
    converted = _as_jsonish(value)
    if isinstance(converted, dict):
        return {str(key): item for key, item in converted.items()}
    return None


def _as_jsonish(value: object) -> object:
    # litellm types its event discriminators as str-mixin Enum members, whose
    # str() is the member name; the collectors compare wire values.
    if isinstance(value, Enum):
        return _as_jsonish(value.value)
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, Mapping):
        return {str(key): _as_jsonish(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_as_jsonish(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump()
        except TypeError:
            dumped = model_dump(mode="python")
        except Exception:
            dumped = None
        if isinstance(dumped, dict):
            return _as_jsonish(dumped)
    public = getattr(value, "__dict__", None)
    if isinstance(public, dict) and public:
        return _as_jsonish(
            {key: item for key, item in public.items() if not str(key).startswith("_")}
        )
    return value


__all__ = [
    "litellm_anthropic_messages_search",
    "litellm_chat_completions_search",
    "litellm_responses_search",
]
