"""LLM abstractions and LiteLLM implementation.

UsageMetrics  — token usage and cost tracking (defined in types.metrics)
LiteLLMService — concrete implementation backed by LiteLLM

Every completion on this path is opened by ``litellm`` itself and does not
reach the Host egress owner. ``litellm.acompletion`` and
``litellm.aresponses`` dispatch to per-provider handlers that build their own
client in ``AsyncHTTPHandler.create_client``, which constructs its transport
inline and accepts no caller-supplied transport or client; the one
process-global seam, ``litellm.aclient_session``, carries a single client for
every provider, so it cannot represent one owner per configured endpoint.
Moving this path means replacing the library's dispatch for the providers Perdura
supports, which is a larger change than the stage that introduced the two
owners.
"""

import json
import time
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import anyio
from anyio.to_thread import run_sync
from loguru import logger
from opentelemetry import trace as otel_trace
from opentelemetry.trace import Tracer
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import (
    JsonObject,
    is_string_object_mapping,
    validate_json_object_projection,
    validate_json_value,
)
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.media import (
    MediaPresentationKind,
    ProviderMediaCapability,
    reject_unhandled_media_ref_blocks,
)
from perdura.abi.plugin.media_capabilities import MediaCapabilityRegistry
from perdura.abi.plugin.media_delivery import (
    MediaDeliveryReport,
    MediaHistory,
    MediaItemPresentation,
    MediaRefusal,
    MediaRejection,
    take_media_history,
)
from perdura.abi.plugin.media_models import (
    MediaInputRef,
    MediaPlanningContext,
    MediaPresentationPlan,
)
from perdura.abi.plugin.media_planner import MediaPresentationPlanner
from perdura.abi.plugin.native_calls import (
    NO_NATIVE_CALLS,
    NativeCallPart,
    NativeCalls,
    NativeCallShapeError,
    native_calls,
    output_limit_calls,
)
from perdura.abi.plugin.output_cap import default_reply_output_tokens
from perdura.abi.plugin.provider import (
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    AnthropicCacheBoundaryKind,
    CostBasis,
    ILLMService,
    LLMMessage,
    MessageRole,
    ModelCompletion,
    ModelOutputItemCounts,
    ModelReasoningContinuity,
    NativeToolChoicePolicy,
    PromptCacheDirective,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelMetadata,
    ProviderModelPrice,
    UsageMetrics,
    WireProtocol,
    anthropic_messages_tool_choice,
    apply_anthropic_prompt_cache_directive,
    derive_prompt_cache_key,
    required_thinking_replay,
    take_prompt_session_id,
)
from perdura.abi.plugin.provider_finish_reason import normalize_finish_reason
from perdura.abi.plugin.provider_stream_liveness import iterate_with_idle_guard
from perdura.abi.plugin.responses_output import (
    assemble_responses_output_items,
    record_streamed_function_call,
)
from perdura.abi.plugin.upstream_error import (
    error_body,
    upstream_error_text,
)
from perdura.plugins.builtin.litellm.capabilities import (
    DIRECT_AUDIO_MEDIA_CAPABILITY,
    DIRECT_DOCUMENT_MEDIA_CAPABILITY,
    DIRECT_IMAGE_MEDIA_CAPABILITY,
    DIRECT_VIDEO_MEDIA_CAPABILITY,
    LITELLM_WIRE_PROTOCOL_BY_PROVIDER,
    litellm_model_name,
    protocol_default_media_capabilities,
)
from perdura.plugins.builtin.litellm.credentials import (
    litellm_request_credentials,
    redact_litellm_debug_arguments,
)
from perdura.plugins.builtin.litellm.discovery import resolve_litellm_provider_runtime
from perdura.plugins.builtin.litellm.response_shape import (
    LiteLLMInvalidResponse,
    provider_error_from_exception,
    require_first_choice,
)
from perdura.plugins.builtin.litellm.responses_input import project_responses_input
from perdura.plugins.builtin.litellm.sdk import litellm, record_output_item_chunk
from perdura.plugins.builtin.litellm.search import (
    litellm_anthropic_messages_search,
    litellm_chat_completions_search,
    litellm_responses_search,
)
from perdura.plugins.builtin.litellm.stream_owner import (
    end_stream_without_finish_reason,
    own_stream,
)
from perdura.plugins.builtin.litellm.supplemental_prices import (
    SUPPLEMENTAL_MODEL_PRICES,
)
from perdura.plugins.media_renderer import (
    prepare_media_bytes,
    render_presentation_artifacts,
)
from perdura.primitive.identities import ContextId, RunId, StepId
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from returns.result import Failure, Result, Success

# Verbose output, dropped-parameter handling and the callback lists are set
# by the facade's import owner before it publishes the module. This module
# does not touch the SDK at import time.

# Type-boundary rationale: LiteLLM does not export stable types for completion responses or its
# provider-specific keyword surface; both are validated by LiteLLM at runtime.
type LiteLLMBoundaryValue = Any


__all__ = [
    "SUPPLEMENTAL_MODEL_PRICES",
    "LiteLLMService",
    "UsageMetrics",
    "build_litellm_service",
    "litellm_anthropic_messages_search",
    "litellm_chat_completions_search",
    "litellm_model_price",
    "litellm_responses_search",
]


def _request_metadata(arguments: Mapping[str, object]) -> dict[str, object]:
    """Bounded wire metadata without prompt bodies or operator argument values."""
    value = arguments.get("messages", arguments.get("input"))
    tools = arguments.get("tools")
    return {
        "model": str(arguments.get("model", ""))[:160],
        "stream": bool(arguments.get("stream")),
        "messages": len(value) if isinstance(value, list | tuple) else 0,
        "tools": len(tools) if isinstance(tools, list | tuple) else 0,
    }


def _raw_field(raw_usage: object, name: str) -> object:
    if isinstance(raw_usage, dict):
        raw_usage_map = {str(key): item for key, item in raw_usage.items()}
        return raw_usage_map.get(name)
    return getattr(raw_usage, name, None)


def _usage_value(raw_usage: object, *names: str) -> int | None:
    """The first candidate field a provider actually reported, or None.

    Candidate names are mutually-exclusive spellings from different response
    shapes (e.g. Responses API `input_tokens` vs Chat Completions
    `prompt_tokens`), tried in order. A present, non-negative value wins
    immediately -- including an explicit ``0`` -- so a provider-reported zero
    stays distinguishable from a field the provider never sent
    (USAGE-AUTH-001).
    A negative value is provider garbage, not a quantity; it is skipped like a
    missing field rather than surfaced as a fabricated positive count.
    """
    for name in names:
        value = _raw_field(raw_usage, name)
        if not isinstance(value, str | int | float) or isinstance(value, bool):
            continue
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            continue
        if parsed < 0:
            continue
        return parsed
    return None


def _usage_nested_value(raw_usage: object, *path: str) -> int | None:
    current: object = raw_usage
    for name in path:
        current = _raw_field(current, name)
    if not isinstance(current, str | int | float) or isinstance(current, bool):
        return None
    try:
        parsed = int(current)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _combine_optional_max(*values: int | None) -> int | None:
    """The largest reported candidate, or None when none of them reported."""
    present = tuple(value for value in values if value is not None)
    return max(present) if present else None


def _usage_metrics_from_raw(
    *,
    raw_usage: object,
    model: str,
    cost: float,
) -> UsageMetrics:
    """Read the token counts litellm's raw usage payload actually reports.

    A field the provider did not send stays None all the way through: no
    count here is ever estimated from message or completion text
    (USAGE-AUTH-002).
    """
    input_tokens = _usage_value(raw_usage, "input_tokens", "prompt_tokens")
    output_tokens = _usage_value(raw_usage, "output_tokens", "completion_tokens")
    cached_input_tokens = _combine_optional_max(
        _usage_nested_value(raw_usage, "input_tokens_details", "cached_tokens"),
        _usage_nested_value(raw_usage, "prompt_tokens_details", "cached_tokens"),
    )
    cache_write_input_tokens = _combine_optional_max(
        _usage_nested_value(raw_usage, "input_tokens_details", "cache_write_tokens"),
        _usage_nested_value(raw_usage, "prompt_tokens_details", "cache_write_tokens"),
    )
    total_tokens = _usage_value(raw_usage, "total_tokens")
    # completion_tokens_details.reasoning_tokens is the Chat Completions
    # shape (OpenAI o-series); output_tokens_details.reasoning_tokens is the
    # Responses API shape. Exactly one is ever present for one call.
    reasoning_tokens = _combine_optional_max(
        _usage_nested_value(raw_usage, "completion_tokens_details", "reasoning_tokens"),
        _usage_nested_value(raw_usage, "output_tokens_details", "reasoning_tokens"),
    )
    if (
        cached_input_tokens is not None
        and input_tokens is not None
        and cached_input_tokens > input_tokens
    ):
        # cached_tokens is a breakdown of prompt_tokens, never an addition to it.
        # Clamping here would hide a provider whose accounting disagrees.
        raise ValueError(
            "litellm usage reports more cached input than input; "
            f"model={model!r} input={input_tokens} cached={cached_input_tokens} "
            f"output={output_tokens}"
        )
    if (
        cache_write_input_tokens is not None
        and input_tokens is not None
        and cache_write_input_tokens > input_tokens - (cached_input_tokens or 0)
    ):
        raise ValueError(
            "litellm usage reports more cache writes than uncached input; "
            f"model={model!r} input={input_tokens} cached={cached_input_tokens} "
            f"writes={cache_write_input_tokens} output={output_tokens}"
        )
    return UsageMetrics(
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        cache_write_input_tokens=cache_write_input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        reasoning_tokens=reasoning_tokens,
        total_cost=cost,
        cost_basis=CostBasis.PRICE_TABLE if cost > 0.0 else CostBasis.NONE,
    )


def _thinking_disabled(kwargs: Mapping[str, object]) -> bool:
    thinking = kwargs.get("thinking")
    extra_body = kwargs.get("extra_body")
    if thinking is None and isinstance(extra_body, Mapping):
        thinking = extra_body.get("thinking")
    return isinstance(thinking, Mapping) and thinking.get("type") == "disabled"


def _requires_native_reasoning(
    provider: str, api_base: str | None, kwargs: Mapping[str, object]
) -> bool:
    # The shipped OpenAI-compatible route recognizes DeepSeek by its official
    # endpoint, not an unregistered provider name. OpenAI's SDK transport takes
    # native thinking controls through extra_body; top-level thinking may be
    # dropped by LiteLLM and therefore cannot establish that thinking is off.
    # https://api-docs.deepseek.com/guides/thinking_mode/#thinking-mode-toggle-and-effort-control
    body = kwargs.get("extra_body")
    return (
        provider == "openai"
        and urlsplit(api_base or "").hostname == "api.deepseek.com"
        and bool(kwargs.get("tools"))
        and not (is_string_object_mapping(body) and _thinking_disabled(body))
    )


def _reasoning_content_from_message(message: object) -> str | None:
    """The provider's own reasoning/thinking text, verbatim, or None.

    litellm normalizes both `reasoning_content` (OpenAI reasoning-model
    style) and provider `reasoning` payloads onto `Message.reasoning_content`
    (`litellm.types.utils.Message`), so this one attribute covers every
    Chat Completions provider litellm proxies.
    """
    value = getattr(message, "reasoning_content", None)
    if isinstance(value, str) and value:
        return value
    return None


def _first_choice_message(response: object) -> object:
    """The raw first message of a response `require_first_choice` accepted."""
    choices = getattr(response, "choices", None)
    if not isinstance(choices, Sequence) or not choices:
        return None
    return getattr(choices[0], "message", None)


def _chat_thinking_blocks(message: object) -> list[JsonObject]:
    raw = _value(message, "thinking_blocks")
    if not isinstance(raw, list):
        return []
    return [
        validate_json_object_projection(
            block, location="LiteLLMService.thinking_blocks"
        )
        for block in raw
        if isinstance(block, dict)
    ]


def _chat_reasoning_items(
    reasoning: str | None, blocks: list[JsonObject]
) -> tuple[JsonObject, ...]:
    fields: JsonObject = {}
    if reasoning is not None:
        fields["reasoning_content"] = reasoning
    if blocks:
        fields["thinking_blocks"] = validate_json_value(
            blocks, location="LiteLLMService.reasoning_continuity"
        )
    return (fields,) if fields else ()


def _reasoning_content_from_responses_output(output: Sequence[object]) -> str | None:
    """Reasoning summary text from a non-streaming Responses API output list.

    A `type: "reasoning"` output item carries its text as `summary`, a list of
    `{"type": "summary_text", "text": ...}` blocks
    (OpenAI Responses API; litellm's `ChatCompletionReasoningItem`).
    """
    parts: list[str] = []
    for item in output:
        if getattr(item, "type", None) != "reasoning":
            continue
        for block in getattr(item, "summary", None) or ():
            text = getattr(block, "text", None)
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts) or None


def _merge_stop_sequences(
    base_stop: Sequence[str] | None, call_stop: Sequence[str] | None
) -> list[str]:
    """Merge model-level and call-level stop sequences with deduplication."""
    base_list = list(base_stop) if base_stop is not None else []
    call_list = list(call_stop) if call_stop is not None else []
    merged_stop = list(dict.fromkeys(base_list + call_list))
    return merged_stop


def _stop_sequences(value: object) -> tuple[str, ...]:
    """Validate one provider stop-sequence setting at the adapter boundary."""

    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list | tuple):
        raise ValueError(
            "litellm_service._stop_sequences: expected text or a text sequence; "
            f"actual_type={type(value).__name__!r} value={value!r}"
        )
    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(
                "litellm_service._stop_sequences: expected every sequence member "
                f"to be text; actual_type={type(item).__name__!r} value={item!r}"
            )
        normalized.append(item)
    return tuple(normalized)


def _truncate_at_first_stop(
    content: str, stop_sequences: Sequence[str] | None
) -> tuple[str, str]:
    """Truncate content at the first matching stop sequence.

    Returns the possibly truncated content and the stop sequence that matched,
    or an empty string when no stop sequence was found.
    """
    if not stop_sequences:
        return content, ""

    matched_stop = ""
    stop_index = len(content)
    for stop_sequence in stop_sequences:
        candidate_index = content.find(stop_sequence)
        if candidate_index == -1:
            continue
        if candidate_index < stop_index:
            stop_index = candidate_index
            matched_stop = stop_sequence

    if not matched_stop:
        return content, ""
    return content[:stop_index], matched_stop


_FIRST_CHUNK_LATENCY_ATTRIBUTE = "llm.ttft_ms"


def _record_first_token_latency(requested_at: float) -> None:
    """Record the delay to the first content chunk on the active provider span.

    Called on every content delta and deliberately idempotent: the attribute is
    written only while it is absent, so the value describes the first chunk
    rather than the most recent one.
    """
    span = otel_trace.get_current_span()
    attributes = getattr(span, "attributes", None)
    if attributes is not None and _FIRST_CHUNK_LATENCY_ATTRIBUTE in attributes:
        return
    span.set_attribute(
        _FIRST_CHUNK_LATENCY_ATTRIBUTE,
        (time.perf_counter() - requested_at) * 1000,
    )


class _TextChunks:
    """Append-only output with bounded overlap for cross-chunk stop matching."""

    def __init__(self, stops: Sequence[str] = ()) -> None:
        self.parts: list[str] = []
        self.tail = ""
        self.stops = stops
        self.overlap = max((len(stop) - 1 for stop in stops), default=0)

    def append(self, delta: str) -> bool:
        if not self.stops:
            self.parts.append(delta)
            return False
        candidate = self.tail + delta
        retained, stop = _truncate_at_first_stop(candidate, self.stops)
        if stop:
            self.parts.append(retained)
            self.tail = ""
            return True
        boundary = max(0, len(candidate) - self.overlap)
        self.parts.append(candidate[:boundary])
        self.tail = candidate[boundary:]
        return False

    def text(self) -> str:
        return "".join((*self.parts, self.tail))


@dataclass
class _AttemptUsage:
    response: object = None
    last_response: object = None

    def observe(self, response: object) -> None:
        self.last_response = response
        if _value(response, "usage") is not None:
            self.response = response


class _ProviderUsageStream:
    def __init__(self, source: AsyncIterator[object], usage: _AttemptUsage) -> None:
        self.source = source
        self.usage = usage

    def __aiter__(self) -> AsyncIterator[object]:
        return self

    async def __anext__(self) -> object:
        response = await anext(self.source)
        self.usage.observe(response)
        return response

    def __getattr__(self, name: str) -> object:
        return getattr(self.source, name)


@contextmanager
def _observe_provider_chat_usage(
    # A live annotation resolves the SDK while this module is imported.
    # Collection and plugin admission both import the module before any call.
    stream: "litellm.CustomStreamWrapper",
    usage: _AttemptUsage,
) -> Iterator[None]:
    # Observe before LiteLLM strips usage, fills omitted fields with zero, or
    # synthesizes tokenizer counts at EOF. The request owns this SDK wrapper.
    source = stream.completion_stream
    if source is None:
        raise ValueError("Chat usage observation requires an opened provider stream")
    observed = _ProviderUsageStream(aiter(source), usage)
    stream.completion_stream = observed
    try:
        yield
    finally:
        if stream.completion_stream is observed:
            stream.completion_stream = source


class _MeasuredAttemptFailure(Exception):
    def __init__(self, error: Exception, usage: UsageMetrics | None) -> None:
        super().__init__(str(error))
        self.error = error
        self.usage = usage


@dataclass
class _ChatToolParts:
    call_id: str | None = None
    name: str | None = None
    arguments: list[str] = field(default_factory=list)


# ── Media capability: one model-scoped projection ─────────────────────────
# LiteLLM's table supplies provider facts and the protocol default fills the
# gaps for models it does not describe. Operator statements are applied to the
# configured model entry at read time: registering them in LiteLLM's
# process-wide table lets one entry change another entry that uses the same
# upstream model name, so they are never registered there.


def _litellm_model_info(litellm_model: str) -> Mapping[str, object] | None:
    """litellm's description of a model, or None when it does not describe it.

    litellm raises a bare `Exception` ("This model isn't mapped yet") for a
    model its table lacks. An entry carrying no `mode` only states a fact this
    service registered about streaming and describes nothing about media.
    """
    try:
        info = litellm.get_model_info(model=litellm_model)
    except Exception as error:
        logger.debug(
            "[LLM] model metadata unavailable; model={} exception_type={} reason={}",
            litellm_model,
            type(error).__qualname__,
            sanitize_diagnostic_text(str(error)),
        )
        return None
    if not info.get("mode"):
        return None
    normalized = dict(info)
    # LiteLLM 1.93.2 keeps this newer field in its raw model table but omits it
    # from the typed get_model_info projection. Read it beside that projection
    # here so every downstream capability consumer still has one authority.
    raw_table = getattr(litellm, "model_cost", None)
    raw_info = raw_table.get(litellm_model) if isinstance(raw_table, dict) else None
    if isinstance(raw_info, Mapping):
        for field in ("supports_audio_input", "supports_video_input"):
            if field in raw_info:
                normalized[field] = raw_info[field]
        modalities = raw_info.get("supported_modalities")
        if isinstance(modalities, list | tuple | set | frozenset):
            for field, modality in (
                ("supports_audio_input", "audio"),
                ("supports_video_input", "video"),
            ):
                if normalized.get(field) is None:
                    normalized[field] = modality in modalities
    return normalized


def _declares(
    capabilities: tuple[ProviderMediaCapability, ...],
    capability: ProviderMediaCapability,
) -> bool:
    return capability in capabilities


def _media_support(
    model_config: ProviderModelMetadata, litellm_model: str
) -> tuple[bool, bool, bool, bool]:
    """Resolve image, PDF, audio and video support for this model entry."""
    provider_name = model_config.provider
    info = _litellm_model_info(litellm_model)
    chat_media_route = (
        LITELLM_WIRE_PROTOCOL_BY_PROVIDER.get(provider_name)
        is WireProtocol.OPENAI_CHAT_COMPLETIONS
    )
    defaults = protocol_default_media_capabilities(provider_name)

    def resolve(statement: bool | None, info_field: str, default: bool) -> bool:
        if statement is not None:
            return statement
        if info is None:
            return default
        return bool(info.get(info_field))

    return (
        resolve(
            model_config.supports_image_input,
            "supports_vision",
            _declares(defaults, DIRECT_IMAGE_MEDIA_CAPABILITY),
        ),
        resolve(
            model_config.supports_pdf_input,
            "supports_pdf_input",
            _declares(defaults, DIRECT_DOCUMENT_MEDIA_CAPABILITY),
        ),
        chat_media_route
        and resolve(model_config.supports_audio_input, "supports_audio_input", False),
        chat_media_route
        and resolve(model_config.supports_video_input, "supports_video_input", False),
    )


def litellm_media_capabilities(
    model_config: ProviderModelMetadata,
) -> tuple[ProviderMediaCapability, ...]:
    """The media rows of one configured model, for the planner.

    Order of authority: this model entry's operator statement, LiteLLM's own
    description of the upstream model, then the protocol default.
    """
    litellm_provider, _ = resolve_litellm_provider_runtime(model_config.provider)
    litellm_model = litellm_model_name(litellm_provider, model_config.model_name)
    image, pdf, audio, video = _media_support(model_config, litellm_model)
    rows: list[ProviderMediaCapability] = []
    if image:
        rows.append(DIRECT_IMAGE_MEDIA_CAPABILITY)
    if audio:
        rows.append(DIRECT_AUDIO_MEDIA_CAPABILITY)
    if pdf:
        rows.append(DIRECT_DOCUMENT_MEDIA_CAPABILITY)
    if video:
        rows.append(DIRECT_VIDEO_MEDIA_CAPABILITY)
    return tuple(rows)


def litellm_model_price(
    model_config: ProviderModelMetadata,
) -> ProviderModelPrice | None:
    """The per-1M price of one model in litellm's bundled table, or None.

    The model name is resolved exactly as a completion resolves it, so the
    price shown is the one cost reporting uses. The table is read offline.
    A name the table has no entry for has no price: litellm answers some
    provider families (Anthropic) with a capability-derived record whose
    missing costs read as zero, and that record is not a price. Only then is
    the repository supplement consulted, by the bare model name.
    """
    litellm_provider, _ = resolve_litellm_provider_runtime(model_config.provider)
    litellm_model = litellm_model_name(litellm_provider, model_config.model_name)
    try:
        info = litellm.get_model_info(model=litellm_model)
    except Exception:
        info = None
    if info is not None and info.get("key") in litellm.model_cost:
        # Read the actual table entry. LiteLLM can supply synthetic zeroes
        # for entries that describe capabilities without listing a price.
        entry = litellm.model_cost[info["key"]]
        input_per_token = entry.get("input_cost_per_token")
        output_per_token = entry.get("output_cost_per_token")
        if isinstance(input_per_token, int | float) and isinstance(
            output_per_token, int | float
        ):
            return _price_per_1m(input_per_token, output_per_token)
    supplement = SUPPLEMENTAL_MODEL_PRICES.get(model_config.model_name)
    if supplement is None:
        return None
    return _price_per_1m(supplement.input_per_token, supplement.output_per_token)


def _price_per_1m(
    input_per_token: float, output_per_token: float
) -> ProviderModelPrice:
    return ProviderModelPrice(
        input_per_1m=round(input_per_token * 1_000_000, 6),
        output_per_1m=round(output_per_token * 1_000_000, 6),
    )


_REJECTION_CAUSE_DEPTH = 8


def _provider_response_text(error: Exception) -> str | None:
    """The response body an exception's causes kept, when litellm parsed none.

    litellm's Responses route raises with no `body`; the exception it wraps
    carries the response text as its `message`.
    """
    cause = error.__cause__ or error.__context__
    for _ in range(_REJECTION_CAUSE_DEPTH):
        if cause is None:
            return None
        text = getattr(cause, "message", None)
        if isinstance(text, str) and text:
            return text
        cause = cause.__cause__ or cause.__context__
    return None


def _media_rejection(
    error: Exception, *, credentials: tuple[str, ...]
) -> MediaRejection:
    """A provider's rejection as its own words: the status and the error body.

    Read from the exception's parsed body, or from the response text its
    causes kept, and from nothing else it carries: no header, no request
    content, no debug information. The mask over every credential the
    request carried is `upstream_error_text`. The message is that masked
    full text.
    """
    status = getattr(error, "status_code", None)
    body: object = getattr(error, "body", None)
    response_text: str | None = None
    if not isinstance(body, Mapping):
        response_text = _provider_response_text(error)
        if response_text is not None:
            try:
                body = error_body(json.loads(response_text))
            except ValueError:
                body = None
    stated = upstream_error_text(
        body=(
            {str(name): value for name, value in body.items()}
            if isinstance(body, Mapping)
            else None
        ),
        text=response_text or str(error),
        error_type=type(error).__name__,
        credentials=credentials,
        status=(
            status if isinstance(status, int) and not isinstance(status, bool) else None
        ),
    )
    return MediaRejection(
        status=stated.status,
        message=stated.message,
        code=stated.code,
        type=stated.type,
        param=stated.param,
    )


def _rejection_text(rejection: MediaRejection) -> str:
    status = "no status" if rejection.status is None else f"HTTP {rejection.status}"
    stated = ", ".join(
        f"{name}={value}"
        for name, value in (
            ("code", rejection.code),
            ("type", rejection.type),
            ("param", rejection.param),
        )
        if value
    )
    return f"{status}: {rejection.message}" + (f" ({stated})" if stated else "")


@dataclass(frozen=True)
class _MediaEntry:
    """One media block of a request with what earlier requests settled for it."""

    source: MediaInputRef
    proven: frozenset[MediaPresentationKind]
    refusals: tuple[MediaRefusal, ...]


class _MediaPass:
    """The media blocks of one request, in order, and how each was planned.

    Built from the neutral messages before either wire projection, so the Chat
    and the Responses path plan the same blocks the same way. A block's history
    is found by the hash of its bytes: the first `showings` blocks of an item
    are covered by what earlier requests settled, and a later one is new.
    """

    def __init__(
        self,
        messages: Sequence[LLMMessage],
        history: MediaHistory | None,
        *,
        demoted: Mapping[int, MediaRefusal] | None = None,
    ) -> None:
        settled = {item.sha256: item for item in history.items} if history else {}
        seen: dict[str, int] = {}
        self.entries: list[_MediaEntry] = []
        self._filenames: dict[str, str] = {}
        for message in messages:
            content = message["content"]
            if not isinstance(content, list):
                continue
            for block in content:
                if block.get("type") != AgentContentBlockKind.MEDIA_REF:
                    continue
                source = _media_input_ref_from_block(block)
                if source is None:
                    continue
                showing = seen.get(source.sha256, 0)
                seen[source.sha256] = showing + 1
                self._filenames.setdefault(source.sha256, source.filename)
                item = settled.get(source.sha256)
                covered = item is not None and showing < item.showings
                self.entries.append(
                    _MediaEntry(
                        source=source,
                        proven=frozenset(item.proven)
                        if covered and item
                        else frozenset(),
                        refusals=item.refused if covered and item else (),
                    )
                )
        self._demoted = dict(demoted or {})
        self._announced: set[tuple[MediaRejection, tuple[str, ...]]] = set()
        self.planned: list[MediaPresentationKind] = []

    def refusals_of_next(self) -> tuple[MediaRefusal, ...]:
        """Every refusal that applies to the block about to be planned."""
        index = len(self.planned)
        entry = self.entries[index]
        demoted = self._demoted.get(index)
        return entry.refusals if demoted is None else (*entry.refusals, demoted)

    def record(self, kind: MediaPresentationKind) -> None:
        self.planned.append(kind)

    def announce(self, refusal: MediaRefusal) -> bool:
        """True the first time this request states one rejection in full."""
        key = (refusal.rejection, refusal.withdrawn_with)
        if key in self._announced:
            return False
        self._announced.add(key)
        return True

    def names(self, refusal: MediaRefusal) -> tuple[str, ...]:
        """The filenames, in this request, of the items withdrawn together."""
        return tuple(
            self._filenames[sha256]
            for sha256 in refusal.withdrawn_with
            if sha256 in self._filenames
        )

    def sent(self) -> tuple[MediaItemPresentation, ...]:
        """Each item this request carried as media, with its presentation."""
        carried: dict[tuple[str, MediaPresentationKind], MediaItemPresentation] = {}
        for entry, kind in zip(self.entries, self.planned, strict=True):
            if kind is MediaPresentationKind.UNSUPPORTED:
                continue
            carried.setdefault(
                (entry.source.sha256, kind),
                MediaItemPresentation(sha256=entry.source.sha256, kind=kind),
            )
        return tuple(carried.values())


@dataclass(frozen=True)
class _MediaRetry:
    """The one retry of a rejected request and what it will have settled."""

    messages: list[LLMMessage]
    media: _MediaPass
    refused: tuple[MediaItemPresentation, ...] = ()
    rejection: MediaRejection | None = None


def _refused_media_text(
    name: str, refusal: MediaRefusal, *, in_full: bool, withdrawn: tuple[str, ...]
) -> str:
    """The text standing where media a provider refused would be.

    It states what happened to the request and gives the provider's own error.
    It says nothing about what the model accepts.
    """
    rejection = refusal.rejection
    if not in_full:
        status = "" if rejection.status is None else f" (HTTP {rejection.status})"
        return f"[{name}: not sent; refused with the same request{status}]"
    together = (
        f" Refused in one request with: {', '.join(withdrawn)}. The provider "
        "did not say which it refused; showing one of them again sends that "
        "one alone."
        if len(withdrawn) > 1
        else ""
    )
    return (
        f"[{name}: not sent. The provider rejected the request that carried "
        f"it. {_rejection_text(rejection)}{together}]"
    )


def _image_url_block_from_media_ref(
    block: dict[str, object],
) -> dict[str, object] | None:
    """Convert one image `media_ref` block into litellm's own `image_url` shape.

    Reads the real bytes at the block's own `path` and base64-encodes them --
    no re-derivation, no placeholder. Returns `None` for a non-image media
    type (a PDF, for instance) or a malformed block, leaving
    `reject_unhandled_media_ref_blocks` to fail loudly on it exactly as
    before this function existed: litellm consumption is image-only for now.
    """

    media_type = block.get("media_type")
    path = block.get("path")
    if not isinstance(media_type, str) or not media_type.startswith("image/"):
        return None
    if not isinstance(path, str) or not path:
        return None
    return _image_url_block(media_type, path)


def _image_url_block(media_type: str, path: str) -> dict[str, object]:
    encoded = prepare_media_bytes(path).base64
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{media_type};base64,{encoded}"},
    }


def _file_block_from_media_ref(
    block: dict[str, object],
) -> dict[str, object] | None:
    """Convert one PDF `media_ref` block into litellm's own `file` content part.

    litellm translates this OpenAI-style part onto the wire of the protocol the
    request speaks (an Anthropic `document` block, an OpenAI `file` part); the
    Responses projection maps it to that API's `input_file`. The real bytes at
    the block's own `path` are base64-encoded verbatim.
    """

    media_type = block.get("media_type")
    path = block.get("path")
    if not isinstance(media_type, str) or media_type != "application/pdf":
        return None
    if not isinstance(path, str) or not path:
        return None
    return _file_block(block, path)


def _file_block(block: dict[str, object], path: str) -> dict[str, object]:
    """The `file` part carrying the PDF bytes at `path` under the block's name."""
    media_type = "application/pdf"
    filename = block.get("filename")
    encoded = prepare_media_bytes(path).base64
    return {
        "type": "file",
        "file": {
            "filename": filename
            if isinstance(filename, str) and filename
            else Path(path).name,
            "file_data": f"data:{media_type};base64,{encoded}",
        },
    }


def _selects_the_whole_pdf(source: MediaInputRef, plan: MediaPresentationPlan) -> bool:
    """Whether the planned pages are every page, so the source goes as it is."""
    return source.page_count is not None and plan.pages == tuple(
        range(1, source.page_count + 1)
    )


def _image_not_accepted_block(block: dict[str, object]) -> dict[str, object]:
    """The text standing where an image the model does not accept would be."""
    filename = block.get("filename")
    label = filename if isinstance(filename, str) and filename else "image"
    return {
        "type": "text",
        "text": f"[{label}: not shown, the model does not accept images]",
    }


def _text_block_from_artifact(path: str) -> dict[str, object]:
    return {"type": "text", "text": Path(path).read_text(encoding="utf-8")}


def _video_url_block_from_media_ref(
    block: dict[str, object],
) -> dict[str, object] | None:
    """Convert one video `media_ref` block into litellm's own `video_url` shape.

    Symmetric to `_image_url_block_from_media_ref`: reads the real bytes at
    the block's own `path` and base64-encodes them -- no re-derivation, no
    placeholder.
    """

    media_type = block.get("media_type")
    path = block.get("path")
    if media_type != "video/mp4":
        return None
    if not isinstance(path, str) or not path:
        return None
    prepared = prepare_media_bytes(path)
    content = prepared.raw
    if not _has_mp4_file_type_box(content):
        return None
    encoded = prepared.base64
    return {
        "type": "video_url",
        "video_url": {"url": f"data:{media_type};base64,{encoded}"},
    }


def _audio_input_block_from_media_ref(
    block: dict[str, object],
) -> dict[str, object] | None:
    """Build LiteLLM's standard input_audio content part from a local file."""
    media_type = block.get("media_type")
    path = block.get("path")
    if not isinstance(media_type, str) or not media_type.startswith("audio/"):
        return None
    if not isinstance(path, str) or not path:
        return None
    subtype = media_type.partition("/")[2].split(";", 1)[0].lower()
    audio_format = (
        "mp3"
        if subtype in {"mpeg", "mp3"}
        else "wav"
        if subtype in {"wav", "wave", "x-wav"}
        else None
    )
    if audio_format is None:
        return None
    prepared = prepare_media_bytes(path)
    content = prepared.raw
    if not _matches_audio_container(audio_format, content):
        return None
    encoded = prepared.base64
    return {
        "type": "input_audio",
        "input_audio": {"data": encoded, "format": audio_format},
    }


def _has_mp4_file_type_box(content: bytes) -> bool:
    """Recognize the ISO BMFF ftyp box before advertising bytes as MP4."""
    if len(content) < 16 or content[4:8] != b"ftyp":
        return False
    box_size = int.from_bytes(content[:4], byteorder="big")
    return 16 <= box_size <= len(content)


def _matches_audio_container(audio_format: str, content: bytes) -> bool:
    if audio_format == "wav":
        return (
            len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WAVE"
        )
    if audio_format == "mp3":
        return content.startswith(b"ID3") or (
            len(content) >= 2 and content[0] == 0xFF and content[1] & 0xE0 == 0xE0
        )
    return False


def _media_input_ref_from_block(block: dict[str, object]) -> MediaInputRef | None:
    """Admit declared media with its required immutable-resource provenance."""

    if block.get("type") != AgentContentBlockKind.MEDIA_REF:
        return None
    media_type = _required_media_string(block, "media_type")
    path = _required_media_string(block, "path")
    filename = block.get("filename")
    sha256 = _required_media_string(block, "sha256")
    source_path = _required_media_string(block, "source_path")
    resource_id = _required_media_string(block, "resource_id")
    page = block.get("page")
    page_count = block.get("page_count")
    return MediaInputRef(
        path=path,
        filename=filename if isinstance(filename, str) else "",
        media_type=media_type,
        sha256=sha256,
        source_path=source_path,
        resource_id=resource_id,
        page=page if isinstance(page, int) else None,
        page_count=page_count if isinstance(page_count, int) else None,
    )


def _required_media_string(block: dict[str, object], field: str) -> str:
    value = block.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"media_ref requires non-empty {field}")
    return value


def _normalize_chat_message_roles(
    messages: Sequence[LLMMessage],
    *,
    model_name: str,
) -> list[LLMMessage]:
    normalized_messages: list[LLMMessage] = []
    normalized_model_name = model_name.lower()
    promote_system_to_developer = (
        normalized_model_name.startswith("gpt-5") or "/gpt-5" in normalized_model_name
    )

    for message in messages:
        copied = _copy_llm_message(message)
        if promote_system_to_developer and copied.get("role") == MessageRole.SYSTEM:
            copied["role"] = "developer"
        normalized_messages.append(copied)

    return normalized_messages


def _chat_tool_results_with_media_after(
    messages: Sequence[LLMMessage],
) -> list[LLMMessage]:
    """Move a call result's media into a user message right after it.

    An OpenAI Chat `tool` message carries text parts only, so the result keeps
    its text and the media it showed follows at once, in order, as the next
    user turn. Every other message passes through unchanged.
    """

    projected: list[LLMMessage] = []
    for message in messages:
        content = message["content"]
        if message["role"] != MessageRole.TOOL or isinstance(content, str):
            projected.append(message)
            continue
        text_blocks = [block for block in content if block.get("type") == "text"]
        media_blocks = [block for block in content if block.get("type") != "text"]
        if not media_blocks:
            projected.append(message)
            continue
        result = message.copy()
        result["content"] = text_blocks
        projected.append(result)
        projected.append(LLMMessage(role=MessageRole.USER.value, content=media_blocks))
    return projected


def _copy_llm_message(message: LLMMessage) -> LLMMessage:
    copied = message.copy()
    copied["role"] = str(message["role"])
    copied["content"] = message["content"]
    return copied


_SESSION_HEADER_NAME = "session_id"


def _chat_body_reaches_a_conversation_wire(provider: str) -> bool:
    """Whether a Chat-shaped request for this provider reaches an endpoint the
    conversation header belongs on.

    `_build_completion_kwargs` builds one Chat Completions body for every
    configured provider, but litellm translates that body onto the Anthropic
    Messages wire for the provider declaring that protocol -- the same reason
    this builder marks `cache_control` blocks there rather than setting
    `prompt_cache_key`. That one declared wire carries no conversation header.
    Every other Chat route does, including the non-catalogued neutral `custom`
    name, which declares no capability and reaches an OpenAI-compatible
    endpoint.
    """

    return (
        LITELLM_WIRE_PROTOCOL_BY_PROVIDER.get(provider)
        is not WireProtocol.ANTHROPIC_MESSAGES
    )


def _extra_headers_naming_the_conversation(
    configured: object,
    session_id: str,
) -> dict[str, object]:
    """Merge the derived conversation identity into the configured headers.

    An HTTP header name is case-insensitive, so a configured header that
    already names this conversation -- whatever its spelling -- is what the
    request carries: an operator who has named it has said something this
    derivation cannot know better than, and adding a second spelling of one
    header would send both.
    """

    headers: dict[str, object] = (
        {str(name): value for name, value in configured.items()}
        if isinstance(configured, Mapping)
        else {}
    )
    if any(name.lower() == _SESSION_HEADER_NAME for name in headers):
        return headers
    headers[_SESSION_HEADER_NAME] = session_id
    return headers


def _prompt_cache_directive(
    request_kwargs: dict[str, object],
) -> PromptCacheDirective | None:
    if "prompt_cache_key" in request_kwargs:
        raise ValueError(
            "LiteLLM prompt_cache_key is provider-owned and cannot be supplied by "
            "the caller; pass PromptCacheDirective instead."
        )
    raw_directive = request_kwargs.pop("prompt_cache_directive", None)
    if raw_directive is None:
        return None
    if not isinstance(raw_directive, PromptCacheDirective):
        raise ValueError(
            "LiteLLM prompt_cache_directive must be PromptCacheDirective; "
            f"actual={type(raw_directive).__name__}"
        )
    return raw_directive


# OpenAI Responses streaming event taxonomy (mirrors litellm ResponsesAPIStreamEvents).
_RESPONSES_OUTPUT_TEXT_DELTA = "response.output_text.delta"
_RESPONSES_REASONING_SUMMARY_TEXT_DELTA = "response.reasoning_summary_text.delta"
_RESPONSES_OUTPUT_ITEM_DONE = "response.output_item.done"
_RESPONSES_FUNCTION_CALL_PROGRESS = frozenset(
    {"response.output_item.added", "response.function_call_arguments.delta"}
)
_RESPONSES_FAILED_EVENT = "response.failed"
_RESPONSES_TERMINAL_EVENTS = frozenset(
    {"response.completed", "response.incomplete", "response.failed"}
)


def _value(value: object, name: str) -> object:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _incomplete_reason(response: object) -> str | None:
    details = _value(response, "incomplete_details")
    if details is None:
        return None
    reason = _value(details, "reason")
    if not isinstance(reason, str):
        return None
    return reason


class _ResponsesKind(StrEnum):
    """How one Responses terminal event is read. Not a public outcome."""

    OUTPUT_LIMIT = "output_limit"
    ITEM_CEILING = "item_ceiling"
    STRICT = "strict"


class _ResponsesTerminal(NamedTuple):
    finish_reason: str
    kind: _ResponsesKind


def _responses_terminal_finish(response: object, event_type: str) -> _ResponsesTerminal:
    """Finish reason, and which incomplete class this terminal event is.

    An incomplete reply whose reason is absent or empty is the output limit,
    the same as `max_output_tokens`. `max_messages` is the output-item ceiling.
    `content_filter`, `steered`, and any other explicit reason stay strict.
    """

    status = _value(response, "status")
    if not isinstance(status, str) or not status.strip():
        status = {
            "response.completed": "completed",
            "response.incomplete": "incomplete",
        }.get(event_type, "")
    if status == "completed":
        return _ResponsesTerminal("stop", _ResponsesKind.STRICT)
    if status != "incomplete":
        return _ResponsesTerminal(status or "unknown", _ResponsesKind.STRICT)
    reason = _incomplete_reason(response)
    if reason == "content_filter":
        return _ResponsesTerminal("content_filter", _ResponsesKind.STRICT)
    if reason is None or reason.strip() == "" or reason == "max_output_tokens":
        return _ResponsesTerminal("length", _ResponsesKind.OUTPUT_LIMIT)
    if reason == "max_messages":
        return _ResponsesTerminal("max_messages", _ResponsesKind.ITEM_CEILING)
    return _ResponsesTerminal(reason, _ResponsesKind.STRICT)


def _message_item_text(item: object) -> str:
    """Text parts of one message item, joined with no separator."""

    content = _value(item, "content")
    if isinstance(content, str):
        return content
    if not isinstance(content, Sequence) or isinstance(content, str | bytes):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        text = _value(part, "text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _item_ceiling_text(items: Sequence[object]) -> str:
    """Item-type counts beside each completed message item's own text."""

    texts: list[str] = []
    for item in items:
        kind = _value(item, "type")
        if kind == "reasoning":
            continue
        if kind != "message":
            continue
        text = _message_item_text(item)
        if text:
            texts.append(text)
    return "\n\n".join(texts)


def _item_ceiling_body(
    items: Sequence[object],
) -> tuple[str, NativeCalls]:
    """Preserve item counts, text and calls; classification withholds execution."""

    counts = ModelOutputItemCounts(
        reasoning=sum(_value(item, "type") == "reasoning" for item in items),
        message=sum(_value(item, "type") == "message" for item in items),
    )
    calls = _tool_calls_from_output_items(items)
    return _item_ceiling_text(items), NativeCalls(
        tool_calls=calls.tool_calls,
        additional_calls=calls.additional_calls,
        malformed_call=calls.malformed_call,
        item_counts=counts,
    )


def _output_limit_body(
    items: Sequence[object],
    assistant_text: str,
) -> tuple[str, NativeCalls]:
    """One output-limit reply: a whole first call, or the cut call's raw
    arguments as content."""

    return output_limit_calls(
        _function_call_parts(items),
        assistant_text,
        location="LiteLLMService._output_limit_body",
    )


def _chat_tools(raw_tools: object) -> list[dict[str, object]]:
    if not isinstance(raw_tools, list):
        raise ValueError("LiteLLM chat request tools must be a list")
    tools: list[dict[str, object]] = []
    for index, raw_tool in enumerate(raw_tools):
        if not isinstance(raw_tool, dict):
            raise ValueError(f"LiteLLM chat request tools[{index}] must be an object")
        if isinstance(raw_tool.get("function"), dict):
            tools.append({str(key): value for key, value in raw_tool.items()})
            continue
        if raw_tool.get("type") != "function":
            raise ValueError(
                f"LiteLLM chat request tools[{index}] must have type='function'"
            )
        name = raw_tool.get("name")
        parameters = raw_tool.get("parameters")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"LiteLLM chat request tools[{index}] needs a name")
        if not isinstance(parameters, dict):
            raise ValueError(
                f"LiteLLM chat request tools[{index}] needs object parameters"
            )
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name.strip(),
                    "description": str(raw_tool.get("description") or ""),
                    "parameters": parameters,
                },
            }
        )
    return tools


def _tool_calls_from_output_items(items: Sequence[object]) -> NativeCalls:
    """The native calls of a sequence of Responses ``output`` items, in order.

    The sole parser for both the non-streaming path (fed the terminal
    response's own ``output``) and the streaming path (fed
    ``assemble_responses_output_items``). Only a malformed first call refuses
    the response.
    """
    return _native_calls_or_invalid(
        _function_call_parts(items),
        location="LiteLLMService._tool_calls_from_output_items",
    )


def _function_call_parts(items: Sequence[object]) -> list[NativeCallPart]:
    return [
        NativeCallPart(
            call_id=_value(item, "call_id") or _value(item, "id"),
            name=_value(item, "name"),
            arguments=_value(item, "arguments"),
        )
        for item in items
        if _value(item, "type") == "function_call"
    ]


def _native_calls_or_invalid(
    parts: Sequence[NativeCallPart], *, location: str
) -> NativeCalls:
    try:
        return native_calls(parts, location=location)
    except NativeCallShapeError as exc:
        raise LiteLLMInvalidResponse(str(exc), context=exc.context) from exc


def _responses_tool_calls(response: object) -> NativeCalls:
    raw_output = _value(response, "output")
    if not isinstance(raw_output, Sequence) or isinstance(raw_output, str | bytes):
        return NO_NATIVE_CALLS
    return _tool_calls_from_output_items(raw_output)


def _as_plain_dict(value: object) -> dict[str, object] | None:
    """Bridge a litellm streaming payload (pydantic model or dict) to a dict.

    Type-boundary rationale: litellm's typed Responses streaming events carry
    each output item as a pydantic model; the reused
    ``record_output_item_chunk`` expects a plain dict, the same shape litellm
    produces internally by parsing raw SSE JSON.
    """
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        dumped = dump()
        if isinstance(dumped, dict):
            return {str(key): item for key, item in dumped.items()}
    return None


def _record_streamed_output_item(
    event: object, streamed_output_items: dict[int, dict[str, object]]
) -> None:
    item = _as_plain_dict(_value(event, "item"))
    if item is None:
        return
    parsed_chunk: dict[str, object] = {"item": item}
    output_index = _value(event, "output_index")
    if output_index is not None:
        parsed_chunk["output_index"] = output_index
    record_output_item_chunk(
        parsed_chunk=parsed_chunk, output_items=streamed_output_items
    )


def _accumulate_chat_tool_calls(
    parts: dict[int, _ChatToolParts],
    raw_calls: object,
) -> None:
    if raw_calls is None:
        return
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, str | bytes):
        raise LiteLLMInvalidResponse(
            "LiteLLM streaming tool_calls had an invalid shape"
        )
    for fallback_index, raw_call in enumerate(raw_calls):
        raw_index = _value(raw_call, "index")
        index = (
            raw_index
            if isinstance(raw_index, int) and raw_index >= 0
            else fallback_index
        )
        part = parts.setdefault(index, _ChatToolParts())
        call_id = _value(raw_call, "id")
        if isinstance(call_id, str) and call_id:
            part.call_id = call_id
        function = _value(raw_call, "function")
        name = _value(function, "name")
        if isinstance(name, str) and name:
            part.name = name
        arguments = _value(function, "arguments")
        if isinstance(arguments, str):
            part.arguments.append(arguments)


def _finish_chat_tool_calls(
    parts: dict[int, _ChatToolParts],
) -> NativeCalls:
    """The streamed Chat calls, in ``tool_calls[i].index`` order."""

    return _native_calls_or_invalid(
        _chat_call_parts(parts),
        location="LiteLLMService._finish_chat_tool_calls",
    )


def _chat_call_parts(parts: dict[int, _ChatToolParts]) -> list[NativeCallPart]:
    return [
        NativeCallPart(
            call_id=parts[index].call_id,
            name=parts[index].name,
            arguments="".join(parts[index].arguments),
        )
        for index in sorted(parts)
    ]


def _responses_failure_detail(model: str, provider: str, event: object) -> str:
    response = getattr(event, "response", None)
    error = getattr(response, "error", None) if response is not None else None
    if error is None:
        error = getattr(event, "error", None)
    return (
        "OpenAI Responses stream failed: "
        f"model={model!r} provider={provider!r} error={error!r}"
    )


def _declare_native_streaming(litellm_model: str, litellm_provider: str) -> None:
    """Make litellm stream a model this service is configured to stream.

    litellm's Responses route asks its own model table whether a model streams
    natively and, for any model it does not know, silently sends a
    non-streaming request and replays synthesized events once the whole
    response has arrived. The service's configuration is the authority on
    whether a call streams, so it states that fact in the one input litellm
    reads. ``register_model`` merges into an existing entry, so a model litellm
    already knows keeps every other field it has.
    """
    litellm.register_model(
        {
            litellm_model: {
                "litellm_provider": litellm_provider,
                "supports_native_streaming": True,
            }
        }
    )


# ── LiteLLMService ────────────────────────────────────────────────────────────


def unsupported_request_parameters(
    model: str, provider: str, parameters: Iterable[str]
) -> tuple[str, ...]:
    """The request parameters litellm drops for this model, by name.

    Only names litellm knows as Chat Completions parameters are judged: a
    name it does not know is passed through, not dropped. A model litellm
    cannot describe yields none.
    """

    if not provider:
        return ()
    supported = litellm.get_supported_openai_params(
        model=model, custom_llm_provider=provider
    )
    if supported is None:
        return ()
    known = frozenset(litellm.OPENAI_CHAT_COMPLETION_PARAMS)
    accepted = frozenset(supported)
    return tuple(
        sorted(name for name in parameters if name in known and name not in accepted)
    )


class DroppedParameterReports:
    """Which (model, dropped parameter set) pairs were already reported."""

    def __init__(self) -> None:
        self._reported: set[tuple[str, tuple[str, ...]]] = set()

    def report(self, model: str, dropped: tuple[str, ...]) -> bool:
        """Log one dropped set once; whether this call was the one that logged."""

        if not dropped or (model, dropped) in self._reported:
            return False
        self._reported.add((model, dropped))
        logger.warning(
            "[LLM] request parameters dropped because the model does not accept "
            "them; model={} parameters={}",
            model,
            list(dropped),
        )
        return True


_DROPPED_PARAMETER_REPORTS = DroppedParameterReports()


def _responses_reasoning(kwargs: dict[str, object]) -> dict[str, object]:
    """Carry effort inside the Responses reasoning object.

    LiteLLM copies a separate ``reasoning_effort`` into ``reasoning`` only
    when ``reasoning`` is absent. This route always sets that object, so the
    sibling argument is removed here.

    Precedence for ``reasoning.effort``: an effort already present on the
    merged object wins. That object is model ``args.reasoning``, overlaid by
    the call's ``reasoning``. Otherwise the separate ``reasoning_effort`` is
    used; a configured default has already replaced a request-level
    ``reasoning_effort``. ``reasoning.context`` is always ``current_turn``.
    """

    reasoning_value = kwargs.get("reasoning")
    reasoning = dict(reasoning_value) if isinstance(reasoning_value, Mapping) else {}
    separate_effort = kwargs.pop("reasoning_effort", None)
    if "effort" not in reasoning and separate_effort is not None:
        reasoning["effort"] = separate_effort
    reasoning["context"] = "current_turn"
    return reasoning


class LiteLLMService:
    """LLM service backed by LiteLLM — supports any provider it supports."""

    def __init__(
        self,
        config: ProviderInferenceConfig,
        model_name: str,
        tracer: Tracer | None = None,
    ) -> None:
        self._tracer = (
            tracer if tracer is not None else otel_trace.get_tracer("perdura")
        )
        self.config = config
        self.model_name = model_name
        model_config = config.models.get(model_name)
        if model_config is None:
            available_models = ", ".join(sorted(config.models))
            raise ValueError(
                "Unknown model_name for LiteLLMService: "
                f"model_name={model_name!r}, "
                f"available_models=[{available_models}]"
            )
        self.model_config = model_config
        # The per-model semaphore that used to cap concurrent calls here has
        # been removed and nothing replaced it: this service does not throttle
        # LLM concurrency at all. A Task issues one Step-decision call at a time
        # (the actor processes Steps sequentially), and this service does not
        # add a second global concurrency authority.
        # The configured provider name is the single source for the Responses
        # choice: `responses` routes through litellm's `openai` provider with the
        # Responses API enabled; every other name uses chat completions.
        litellm_provider, use_responses_api = resolve_litellm_provider_runtime(
            self.model_config.provider
        )

        def _non_empty(value: str | None) -> str | None:
            return value if value and value.strip() else None

        model_api_base = (
            _non_empty(self.model_config.api_base)
            if self.model_config.api_base is not None
            else None
        )
        model_api_key = self.model_config.api_key

        self.api_base = model_api_base
        self.api_key = model_api_key
        self.provider = litellm_provider
        self.inference_args = self.model_config.args.copy()
        self.stream = self.model_config.stream
        self.use_responses_api = use_responses_api
        self.litellm_model = litellm_model_name(
            litellm_provider, self.model_config.model_name
        )
        info = _litellm_model_info(self.litellm_model)
        self._max_output_tokens = default_reply_output_tokens(
            config.max_output_tokens,
            info.get("max_output_tokens") if info is not None else None,
        )
        if self.stream and self.use_responses_api:
            _declare_native_streaming(self.litellm_model, litellm_provider)

    def _effective_inference_args(
        self,
        request_kwargs: dict[str, object],
    ) -> dict[str, object]:
        effective_args = dict(self.inference_args)
        effective_args.update(request_kwargs)
        if self.use_responses_api:
            if (
                "max_output_tokens" in request_kwargs
                and "max_tokens" not in request_kwargs
            ):
                effective_args.pop("max_tokens", None)
            elif "max_tokens" in effective_args:
                effective_args["max_output_tokens"] = effective_args.pop("max_tokens")
        if not any(
            name in effective_args
            for name in ("max_tokens", "max_output_tokens", "max_completion_tokens")
        ):
            effective_args[
                "max_output_tokens" if self.use_responses_api else "max_tokens"
            ] = self._max_output_tokens
        # Read by `complete`; it is no provider argument.
        take_media_history(effective_args)
        configured_effort = self.model_config.reasoning_effort
        if configured_effort is not None:
            effective_args["reasoning_effort"] = configured_effort
        return effective_args

    def _apply_native_tool_choice_policy(self, kwargs: dict[str, object]) -> None:
        raw_policy = kwargs.pop(NATIVE_TOOL_CHOICE_POLICY_KEY, None)
        if raw_policy is None:
            return
        if not isinstance(raw_policy, NativeToolChoicePolicy):
            raise ValueError(
                "LiteLLM native tool-choice policy must be a "
                "NativeToolChoicePolicy; "
                f"actual={type(raw_policy).__name__}"
            )
        if (
            LITELLM_WIRE_PROTOCOL_BY_PROVIDER.get(self.provider)
            is WireProtocol.ANTHROPIC_MESSAGES
        ):
            # litellm builds the Messages `tool_choice` object from two
            # Chat-shaped arguments: its `type` from `tool_choice`, and
            # `disable_parallel_tool_use` as the inverse of `parallel_tool_calls`.
            choice = anthropic_messages_tool_choice(raw_policy)
            if choice is not None:
                kwargs["tool_choice"] = choice["type"]
                kwargs["parallel_tool_calls"] = not choice["disable_parallel_tool_use"]
            return
        if raw_policy is NativeToolChoicePolicy.REQUIRED_SINGLE:
            kwargs["tool_choice"] = "required"
            kwargs["parallel_tool_calls"] = False
        elif raw_policy is NativeToolChoicePolicy.SINGLE:
            kwargs["parallel_tool_calls"] = False

    def _build_completion_kwargs(
        self,
        messages: list[LLMMessage],
        temperature: float,
        request_kwargs: dict[str, object],
        timeout: float | None,
    ) -> dict[str, Any]:
        """Build the kwargs dict shared by both sync and async completion calls."""
        kwargs = self._effective_inference_args(request_kwargs)
        self._apply_native_tool_choice_policy(kwargs)
        prompt_cache_directive = _prompt_cache_directive(kwargs)
        session_id = take_prompt_session_id(kwargs)

        if "temperature" not in kwargs and "temperature" in self.inference_args:
            kwargs["temperature"] = temperature
        elif "temperature" not in kwargs:
            kwargs["temperature"] = temperature

        if "seed" not in kwargs:
            kwargs["seed"] = self.config.seed

        litellm_model = self.litellm_model
        formatted_messages = _normalize_chat_message_roles(
            messages,
            model_name=litellm_model,
        )
        thinking_replay = (
            required_thinking_replay(
                formatted_messages, target_model_id=self.model_config.model_name
            )
            if self.provider == "anthropic" and not _thinking_disabled(kwargs)
            else None
        )
        for index, message in enumerate(formatted_messages):
            continuity = message.pop("reasoning_continuity", None)
            message.pop("reasoning_content", None)
            message.pop("thinking_blocks", None)
            if thinking_replay is not None and thinking_replay.message_index == index:
                message["thinking_blocks"] = list(thinking_replay.blocks)
            # DeepSeek's tools-enabled thinking requests require every prior
            # reasoning_content, including turns before the latest USER:
            # https://api-docs.deepseek.com/guides/thinking_mode/#tool-calls
            if (
                _requires_native_reasoning(self.provider, self.api_base, kwargs)
                and continuity is not None
                and continuity.model_id == self.model_config.model_name
                and isinstance(continuity.items, list)
            ):
                for item in continuity.items:
                    if isinstance(item, dict) and isinstance(
                        item.get("reasoning_content"), str
                    ):
                        message["reasoning_content"] = item["reasoning_content"]
        if prompt_cache_directive is not None and self.provider == "anthropic":
            # This route's own declared capability: the routing boundary and
            # the block before the latest assistant, whose entry the next
            # request reads because only that assistant replays thinking.
            # Extended and retained-tail have no recorded live proof on this
            # route, so they stay unrealized here.
            formatted_messages = list(
                apply_anthropic_prompt_cache_directive(
                    formatted_messages,
                    prompt_cache_directive,
                    realize=frozenset(
                        {
                            AnthropicCacheBoundaryKind.ROUTING,
                            AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT,
                        }
                    ),
                )
            )
        kwargs["messages"] = (
            formatted_messages
            if self.provider == "anthropic"
            else _chat_tool_results_with_media_after(formatted_messages)
        )

        completion_kwargs: dict[str, Any] = dict(kwargs)
        completion_kwargs.update(
            {
                "model": litellm_model,
                "num_retries": 0,
                "timeout": timeout,
            }
        )
        if prompt_cache_directive is not None and self.provider == "openai":
            completion_kwargs["prompt_cache_key"] = derive_prompt_cache_key(
                api_model=self.model_config.model_name,
                directive=prompt_cache_directive,
            )
        if session_id is not None and _chat_body_reaches_a_conversation_wire(
            self.provider
        ):
            completion_kwargs["extra_headers"] = _extra_headers_naming_the_conversation(
                completion_kwargs.get("extra_headers"),
                session_id,
            )
        if self.api_base:
            completion_kwargs["api_base"] = self.api_base
        if self.api_key:
            completion_kwargs["api_key"] = self.api_key
        _DROPPED_PARAMETER_REPORTS.report(
            litellm_model,
            unsupported_request_parameters(litellm_model, self.provider, kwargs),
        )
        logger.opt(lazy=True).debug(
            "[LLM] Request: {}", lambda: self._safe_request_metadata(completion_kwargs)
        )

        return completion_kwargs

    def _build_responses_kwargs(
        self,
        messages: list[LLMMessage],
        temperature: float,
        request_kwargs: dict[str, object],
        timeout: float | None,
    ) -> dict[
        str, Any
    ]:  # Type-boundary rationale: Responses API kwargs shape is protocol-defined by litellm; cannot be narrowed
        """Build kwargs for litellm.aresponses (OpenAI Responses API)."""

        kwargs = self._effective_inference_args(request_kwargs)
        self._apply_native_tool_choice_policy(kwargs)
        kwargs["reasoning"] = _responses_reasoning(kwargs)
        prompt_cache_directive = _prompt_cache_directive(kwargs)
        session_id = take_prompt_session_id(kwargs)

        # The current ChatGPT-backed Responses route does not support the
        # explicit cache option object or nested breakpoint metadata. The
        # provider-owned cache key below remains the only cache control this
        # route emits.
        kwargs.pop("prompt_cache_options", None)
        kwargs.pop("prompt_cache_breakpoint", None)

        instructions, input_items = project_responses_input(
            messages,
            media_renderer=self._render_media_ref_block,
        )

        if "temperature" not in kwargs and "temperature" in self.inference_args:
            kwargs["temperature"] = temperature
        elif "temperature" not in kwargs:
            kwargs["temperature"] = temperature

        litellm_model = self.litellm_model

        responses_kwargs: dict[str, Any] = dict(kwargs)
        responses_kwargs.update(
            {
                "model": litellm_model,
                "input": input_items,
                "store": False,
                "num_retries": 0,
                "timeout": timeout,
            }
        )
        if prompt_cache_directive is not None:
            responses_kwargs["prompt_cache_key"] = derive_prompt_cache_key(
                api_model=self.model_config.model_name,
                directive=prompt_cache_directive,
            )
        if session_id is not None:
            responses_kwargs["extra_headers"] = _extra_headers_naming_the_conversation(
                responses_kwargs.get("extra_headers"),
                session_id,
            )
        if instructions:
            responses_kwargs["instructions"] = instructions
        if self.api_base:
            responses_kwargs["api_base"] = self.api_base
        if self.api_key:
            responses_kwargs["api_key"] = self.api_key
        logger.opt(lazy=True).debug(
            "[LLM/Responses] Request: {}",
            lambda: self._safe_request_metadata(responses_kwargs),
        )

        return responses_kwargs

    def _parse_response(
        self,
        response: LiteLLMBoundaryValue,
    ) -> tuple[str, UsageMetrics, str | None, NativeCalls]:
        """Extract text, usage, reasoning, and native tools from a response."""
        choice = require_first_choice(
            response,
            location="LiteLLMService._parse_response",
        )
        content: str = choice.message.content
        reasoning_content = _reasoning_content_from_message(response.choices[0].message)
        cost = self._completion_cost(response)

        usage = (
            response.usage if hasattr(response, "usage") and response.usage else None
        )
        usage_metrics = _usage_metrics_from_raw(
            raw_usage=usage,
            model=self.model_name,
            cost=cost,
        )
        return content, usage_metrics, reasoning_content, choice.message.tool_calls

    def _message_with_resolved_media_ref_blocks(
        self, message: LLMMessage, media: _MediaPass
    ) -> LLMMessage:
        """Copy one message, replacing every `media_ref` block its declared
        provider capability can render with litellm's own wire shape. Mirrors
        `_copy_llm_message`'s exact field-by-field TypedDict construction,
        extended with the one resolved field.
        """

        resolved = _copy_llm_message(message)
        resolved["content"] = self._resolve_media_ref_blocks(message["content"], media)
        return resolved

    def _resolve_media_ref_blocks(
        self, content: str | list[dict[str, object]], media: _MediaPass
    ) -> str | list[dict[str, object]]:
        """Replace every renderable `media_ref` block in one message's
        content with litellm's own wire shape, leaving every other block
        (plain text, an unrenderable `media_ref`) untouched and in its
        original position.
        """

        if not isinstance(content, list):
            return content
        resolved: list[dict[str, object]] = []
        for block in content:
            if block.get("type") == AgentContentBlockKind.MEDIA_REF:
                rendered_blocks = self._render_media_ref_block(block, media)
                if rendered_blocks is not None:
                    resolved.extend(rendered_blocks)
                    continue
            resolved.append(block)
        return resolved

    def _plan_media(
        self,
        source: MediaInputRef,
        refused: frozenset[MediaPresentationKind] = frozenset(),
    ) -> MediaPresentationPlan:
        """Plan one media input against what litellm says this model accepts.

        Looked up by the raw configured `provider` string (not `self.provider`,
        which `resolve_litellm_provider_runtime` may have normalized, e.g.
        "responses" -> "openai") so the rows are keyed by the provider name the
        planner is asked about. The rows are read at each call because a
        capability nobody stated is learned from a rejection for the process.
        `refused` are the presentations a provider refused for this item; the
        planner selects below them.
        """
        registry = MediaCapabilityRegistry.from_capabilities(
            self.model_config.provider,
            litellm_media_capabilities(self.model_config),
        )
        return MediaPresentationPlanner(registry).plan(
            source,
            MediaPlanningContext(
                provider=self.model_config.provider,
                model=self.model_name,
                refused_presentations=refused,
            ),
        )

    def _render_media_ref_block(
        self, block: dict[str, object], media: _MediaPass | None = None
    ) -> list[dict[str, object]] | None:
        """Render one `media_ref` block into litellm's own wire shape, driven
        entirely by `MediaCapabilityRegistry`/`MediaPresentationPlanner` for
        this service's own configured provider/model -- never a hardcoded
        media-type check.

        `media` is the request's own pass over its blocks; with it, the block
        is planned below what a provider refused for it and its presentation
        is recorded. An image a provider refused stands as the provider's own
        error, an image the model's capability excludes as a text note. Returns
        `None` when the planner resolves no working presentation for any other
        media, or resolves a presentation litellm has no renderer for, leaving
        `reject_unhandled_media_ref_blocks`
        to fail loudly on it.
        """

        source = _media_input_ref_from_block(block)
        if source is None:
            return None
        refusals = () if media is None else media.refusals_of_next()
        plan = self._plan_media(source, frozenset(refusal.kind for refusal in refusals))
        if media is not None:
            media.record(plan.kind)
        rendered = self._rendered_plan(block, source, plan, refused=bool(refusals))
        if rendered is None or media is None or not refusals:
            return rendered
        refusal = refusals[-1]
        text = _refused_media_text(
            source.filename,
            refusal,
            in_full=media.announce(refusal),
            withdrawn=media.names(refusal),
        )
        return [*rendered, {"type": "text", "text": text}]

    def _rendered_plan(
        self,
        block: dict[str, object],
        source: MediaInputRef,
        plan: MediaPresentationPlan,
        *,
        refused: bool,
    ) -> list[dict[str, object]] | None:
        """The wire blocks of one plan; an empty list where a refused image was."""
        if plan.kind == MediaPresentationKind.DIRECT_IMAGE:
            image_block = _image_url_block_from_media_ref(block)
            return None if image_block is None else [image_block]
        if plan.kind == MediaPresentationKind.DIRECT_DOCUMENT:
            if _selects_the_whole_pdf(source, plan):
                file_block = _file_block_from_media_ref(block)
                return None if file_block is None else [file_block]
            return [
                _file_block(block, artifact.path)
                for artifact in render_presentation_artifacts(plan)
            ]
        if plan.kind == MediaPresentationKind.DIRECT_AUDIO:
            audio_block = _audio_input_block_from_media_ref(block)
            return None if audio_block is None else [audio_block]
        if plan.kind == MediaPresentationKind.DIRECT_VIDEO:
            video_block = _video_url_block_from_media_ref(block)
            return None if video_block is None else [video_block]
        if plan.kind == MediaPresentationKind.PDF_RENDERED_PAGES:
            return [
                _image_url_block(artifact.media_type, artifact.path)
                for artifact in render_presentation_artifacts(plan)
            ]
        if plan.kind == MediaPresentationKind.PDF_EXTRACTED_MARKDOWN:
            return [
                _text_block_from_artifact(artifact.path)
                for artifact in render_presentation_artifacts(plan)
            ]
        if (
            plan.kind == MediaPresentationKind.UNSUPPORTED
            and source.media_type.startswith("image/")
        ):
            return [] if refused else [_image_not_accepted_block(block)]
        return None

    def _degrade_media_after_rejection(
        self,
        error: Exception,
        messages: Sequence[LLMMessage],
        attempted: _MediaPass,
        history: MediaHistory | None,
        *,
        credentials: tuple[str, ...],
    ) -> _MediaRetry | None:
        """The one retry of a request a provider rejected deterministically.

        Applies only when the rejected request carried media. The
        highest-fidelity kind present is the one in question: a native PDF
        first, otherwise images, direct or rendered from a PDF. The caller
        sends the retry once; there is no second degradation.

        The suspects are the items of that kind no accepted request has
        carried in it: they go one
        fallback down, the items proven before stay as they were, and when the
        retry is accepted the suspects are what the completion reports
        refused. With no suspect the media matches what was accepted before,
        so every item of the kind is demoted for this one request and nothing
        is reported.
        """
        # The one classification of a deterministic rejection is
        # `provider_error_from_exception`: INVALID_CONFIGURATION is a client
        # refusal of this request; a credential rejection, a context overflow,
        # a timeout and a rate limit classify as something else.
        if (
            self._provider_error_from_exception(error).code
            is not ProviderErrorCode.INVALID_CONFIGURATION
        ):
            return None
        planned = attempted.planned
        if MediaPresentationKind.DIRECT_DOCUMENT in planned:
            rejected_kinds = frozenset({MediaPresentationKind.DIRECT_DOCUMENT})
        elif MediaPresentationKind.DIRECT_IMAGE in planned or (
            MediaPresentationKind.PDF_RENDERED_PAGES in planned
        ):
            rejected_kinds = frozenset(
                {
                    MediaPresentationKind.DIRECT_IMAGE,
                    MediaPresentationKind.PDF_RENDERED_PAGES,
                }
            )
        else:
            return None
        rejection = _media_rejection(error, credentials=credentials)
        of_the_kind = [
            index for index, kind in enumerate(planned) if kind in rejected_kinds
        ]
        suspects = [
            index
            for index in of_the_kind
            if planned[index] not in attempted.entries[index].proven
        ]
        withdrawn_with = tuple(
            dict.fromkeys(attempted.entries[index].source.sha256 for index in suspects)
        )
        demoted = {
            index: MediaRefusal(
                kind=planned[index],
                rejection=rejection,
                withdrawn_with=withdrawn_with,
            )
            for index in suspects or of_the_kind
        }
        logger.warning(
            "[LLM] A request carrying media was rejected; it is sent once more "
            "with {} of {} media item(s) one fallback down. {} model={!r} "
            "provider={!r}",
            len(demoted),
            len(planned),
            _rejection_text(rejection),
            self.model_name,
            self.provider,
        )
        refused = tuple(
            {
                (item.sha256, item.kind): item
                for item in (
                    MediaItemPresentation(
                        sha256=attempted.entries[index].source.sha256,
                        kind=planned[index],
                    )
                    for index in suspects
                )
            }.values()
        )
        return _MediaRetry(
            messages=list(messages),
            media=_MediaPass(messages, history, demoted=demoted),
            refused=refused,
            rejection=rejection if refused else None,
        )

    def _build_generation_kwargs(
        self,
        message_list: list[LLMMessage],
        temperature: float,
        kwargs: dict[str, Any],
        timeout: float | None,
        *,
        media: _MediaPass | None = None,
    ) -> dict[str, Any]:
        normalized_request_kwargs: dict[str, object] = {
            str(key): value for key, value in kwargs.items()
        }
        media_pass = _MediaPass(message_list, None) if media is None else media
        # Every `media_ref` block is resolved through
        # `MediaCapabilityRegistry`/`MediaPresentationPlanner` for this
        # service's own configured provider/model -- never a hardcoded
        # media-type check. A presentation kind litellm has a renderer for
        # (`DIRECT_IMAGE`, `DIRECT_VIDEO`) is resolved into litellm's own
        # wire shape (real base64 bytes read from the block's own `path`);
        # anything else (`DIRECT_DOCUMENT`/PDF, a media type no capability
        # declares, `UNSUPPORTED`) is left unresolved, so forwarding an
        # unresolved block unrecognized to the SDK would silently corrupt the
        # request instead of failing loudly.
        message_list = [
            self._message_with_resolved_media_ref_blocks(message, media_pass)
            for message in message_list
        ]
        for message in message_list:
            reject_unhandled_media_ref_blocks(
                message.get("content"),
                location="LiteLLMService._build_generation_kwargs",
            )
        if not self.use_responses_api:
            raw_tools = normalized_request_kwargs.get("tools")
            if raw_tools is not None:
                normalized_request_kwargs["tools"] = _chat_tools(raw_tools)
        if self.use_responses_api:
            completion_kwargs = self._build_responses_kwargs(
                message_list,
                temperature,
                normalized_request_kwargs,
                timeout,
            )
        else:
            completion_kwargs = self._build_completion_kwargs(
                message_list,
                temperature,
                normalized_request_kwargs,
                timeout,
            )

        base_stop = _stop_sequences(self.inference_args.get("stop"))
        call_stop = _stop_sequences(kwargs.get("stop"))
        _ = completion_kwargs.pop("stop", None)
        merged_stop = _merge_stop_sequences(base_stop, call_stop)
        if merged_stop:
            completion_kwargs["stop"] = merged_stop

        if self.stream:
            completion_kwargs["stream"] = True
            if not self.use_responses_api:
                completion_kwargs["stream_options"] = {"include_usage": True}

        return completion_kwargs

    async def _run_responses_attempt(
        self,
        completion_kwargs: dict[str, Any],
        usage: _AttemptUsage,
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
    ) -> tuple[str, str | None, Any, str, NativeCalls, tuple[JsonObject, ...]]:
        if completion_kwargs.get("stream"):
            return await self._run_responses_streaming_attempt(
                completion_kwargs,
                usage,
                deadline=deadline,
                stream_idle_timeout_seconds=stream_idle_timeout_seconds,
            )
        return await self._run_responses_non_streaming_attempt(completion_kwargs, usage)

    async def _run_responses_streaming_attempt(
        self,
        completion_kwargs: dict[str, Any],
        usage: _AttemptUsage,
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
    ) -> tuple[str, str | None, Any, str, NativeCalls, tuple[JsonObject, ...]]:
        requested_at = time.perf_counter()
        stream = await litellm.aresponses(**completion_kwargs)
        if not isinstance(stream, AsyncIterator):
            raise LiteLLMInvalidResponse(
                "Responses request for a stream returned a single response"
            )
        accumulated = _TextChunks(_stop_sequences(completion_kwargs.get("stop")))
        reasoning_parts: list[str] = []
        last_response: Any = None  # Type-boundary rationale: Responses event payload has no exported stable Python type
        finish_reason = ""
        tool_calls = NO_NATIVE_CALLS
        streamed_output_items: dict[int, dict[str, object]] = {}
        output_items: list[object] = []
        terminated = False
        async with own_stream(stream):
            async for event in iterate_with_idle_guard(
                stream,
                deadline=deadline,
                stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                model_name=self.model_name,
                provider=self.provider,
            ):
                usage.observe(getattr(event, "response", None) or event)
                event_type = getattr(event, "type", "") or ""
                if event_type == _RESPONSES_OUTPUT_TEXT_DELTA:
                    delta = getattr(event, "delta", "") or ""
                    if not delta:
                        continue
                    _record_first_token_latency(requested_at)
                    hit_stop = accumulated.append(delta)
                    if hit_stop:
                        finish_reason = "stop"
                        break
                    continue
                if event_type == _RESPONSES_REASONING_SUMMARY_TEXT_DELTA:
                    reasoning_delta = getattr(event, "delta", "") or ""
                    reasoning_parts.append(reasoning_delta)
                    continue
                if event_type == _RESPONSES_OUTPUT_ITEM_DONE:
                    _record_streamed_output_item(event, streamed_output_items)
                    continue
                if event_type in _RESPONSES_FUNCTION_CALL_PROGRESS:
                    record_streamed_function_call(
                        streamed_output_items, event_type, event
                    )
                    continue
                if event_type in _RESPONSES_TERMINAL_EVENTS:
                    terminated = True
                    last_response = getattr(event, "response", None) or event
                    raw_terminal_output = _value(last_response, "output")
                    terminal_output: Sequence[object] = (
                        raw_terminal_output
                        if isinstance(raw_terminal_output, Sequence)
                        and not isinstance(raw_terminal_output, str | bytes)
                        else ()
                    )
                    output_items = assemble_responses_output_items(
                        streamed_output_items, terminal_output
                    )
                    if event_type == _RESPONSES_FAILED_EVENT:
                        raise LiteLLMInvalidResponse(
                            _responses_failure_detail(
                                self.model_name, self.provider, event
                            )
                        )
                    if not finish_reason:
                        terminal = _responses_terminal_finish(last_response, event_type)
                        finish_reason = terminal.finish_reason
                        if terminal.kind is _ResponsesKind.OUTPUT_LIMIT:
                            replacement, tool_calls = _output_limit_body(
                                output_items, accumulated.text()
                            )
                            accumulated = _TextChunks()
                            accumulated.append(replacement)
                        elif terminal.kind is _ResponsesKind.ITEM_CEILING:
                            replacement, tool_calls = _item_ceiling_body(output_items)
                            accumulated = _TextChunks()
                            accumulated.append(replacement)
                        else:
                            tool_calls = _tool_calls_from_output_items(output_items)
                    break
        if not terminated and finish_reason != "stop":
            raise LiteLLMInvalidResponse(
                "Responses stream ended before a terminal event"
            )
        return (
            accumulated.text(),
            "".join(reasoning_parts) or None,
            usage.response if usage.response is not None else last_response,
            finish_reason,
            tool_calls,
            (),
        )

    async def _run_responses_non_streaming_attempt(
        self,
        completion_kwargs: dict[str, Any],
        usage: _AttemptUsage,
    ) -> tuple[str, str | None, Any, str, NativeCalls, tuple[JsonObject, ...]]:
        response = await litellm.aresponses(**completion_kwargs)
        usage.observe(response)
        output = getattr(response, "output", [])
        content = ""
        for item in output:
            # A reasoning item states `content` as null rather than omitting it.
            for part in getattr(item, "content", None) or ():
                content += getattr(part, "text", "") or ""
        content, matched_stop = _truncate_at_first_stop(
            content,
            completion_kwargs.get("stop"),
        )
        terminal = _responses_terminal_finish(response, "")
        finish_reason = terminal.finish_reason
        output_limit = terminal.kind is _ResponsesKind.OUTPUT_LIMIT
        item_ceiling = terminal.kind is _ResponsesKind.ITEM_CEILING
        if matched_stop:
            finish_reason = "stop"
            output_limit = False
            item_ceiling = False
        if output_limit:
            content, tool_calls = _output_limit_body(output, content)
        elif item_ceiling:
            content, tool_calls = _item_ceiling_body(output)
        else:
            tool_calls = _responses_tool_calls(response)
        reasoning_content = _reasoning_content_from_responses_output(output)
        return (
            content,
            reasoning_content,
            response,
            finish_reason,
            tool_calls,
            (),
        )

    async def _run_chat_streaming_attempt(
        self,
        completion_kwargs: dict[str, Any],
        usage: _AttemptUsage,
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
    ) -> tuple[str, str | None, Any, str, NativeCalls, tuple[JsonObject, ...]]:
        requested_at = time.perf_counter()
        stream = await litellm.acompletion(**completion_kwargs)
        if isinstance(stream, litellm.ModelResponse):
            raise LiteLLMInvalidResponse(
                "Chat request for a stream returned a single response"
            )
        accumulated = _TextChunks(_stop_sequences(completion_kwargs.get("stop")))
        reasoning_parts: list[str] = []
        thinking_blocks: list[JsonObject] = []
        finish_reason = ""
        tool_call_parts: dict[int, _ChatToolParts] = {}
        provider_chat_usage = (
            LITELLM_WIRE_PROTOCOL_BY_PROVIDER.get(self.provider)
            is WireProtocol.OPENAI_CHAT_COMPLETIONS
        )
        observation = (
            _observe_provider_chat_usage(stream, usage)
            if provider_chat_usage
            else nullcontext()
        )
        with observation:
            async with own_stream(stream):
                async for chunk in iterate_with_idle_guard(
                    end_stream_without_finish_reason(stream),
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    model_name=self.model_name,
                    provider=self.provider,
                ):
                    if not provider_chat_usage:
                        usage.observe(chunk)
                    choices = getattr(chunk, "choices", ())
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.delta.content or ""
                    _accumulate_chat_tool_calls(
                        tool_call_parts,
                        getattr(choice.delta, "tool_calls", None),
                    )
                    for block in _chat_thinking_blocks(choice.delta):
                        if (
                            thinking_blocks
                            and block.get("type") == "thinking"
                            and thinking_blocks[-1].get("type") == "thinking"
                            and not thinking_blocks[-1].get("signature")
                        ):
                            if block.get("signature"):
                                thinking_blocks[-1] = block
                            else:
                                previous = thinking_blocks[-1].get("thinking", "")
                                delta_thinking = block.get("thinking", "")
                                if isinstance(previous, str) and isinstance(
                                    delta_thinking, str
                                ):
                                    thinking_blocks[-1]["thinking"] = (
                                        previous + delta_thinking
                                    )
                        else:
                            thinking_blocks.append(block)
                    reasoning_delta = (
                        getattr(choice.delta, "reasoning_content", None) or ""
                    )
                    reasoning_parts.append(reasoning_delta)
                    chunk_finish = getattr(choice, "finish_reason", None)
                    if delta:
                        _record_first_token_latency(requested_at)
                        hit_stop = accumulated.append(delta)
                        if hit_stop:
                            finish_reason = "stop"
                            break
                    if chunk_finish:
                        finish_reason = chunk_finish
        if not finish_reason:
            # A stream that ended without a finish_reason completed normally;
            # litellm 1.100.4 closed it with this same synthetic reason.
            finish_reason = "tool_calls" if tool_call_parts else "stop"
        content = accumulated.text()
        if normalize_finish_reason(finish_reason) == "length":
            content, tool_calls = output_limit_calls(
                _chat_call_parts(tool_call_parts),
                content,
                location="LiteLLMService._finish_chat_tool_calls",
            )
        else:
            tool_calls = _finish_chat_tool_calls(tool_call_parts)
        return (
            content,
            "".join(reasoning_parts) or None,
            usage.response if usage.response is not None else usage.last_response,
            finish_reason,
            tool_calls,
            _chat_reasoning_items("".join(reasoning_parts) or None, thinking_blocks),
        )

    async def _run_chat_non_streaming_attempt(
        self,
        completion_kwargs: dict[str, Any],
        usage: _AttemptUsage,
    ) -> tuple[str, str | None, Any, str, NativeCalls, tuple[JsonObject, ...]]:
        response = await litellm.acompletion(**completion_kwargs)
        usage.observe(response)
        content, _usage, reasoning_content, tool_calls = self._parse_response(response)
        content, matched_stop = _truncate_at_first_stop(
            content, completion_kwargs.get("stop")
        )
        choice = require_first_choice(
            response,
            location="LiteLLMService._run_chat_non_streaming_attempt",
        )
        finish_reason = getattr(choice, "finish_reason", "") or ""
        if matched_stop:
            finish_reason = "stop"
        return (
            content,
            reasoning_content,
            response,
            finish_reason,
            tool_calls,
            _chat_reasoning_items(
                reasoning_content,
                _chat_thinking_blocks(_first_choice_message(response)),
            ),
        )

    @staticmethod
    def _completion_cost(last_chunk: object) -> float:
        _cost_fn = getattr(litellm, "completion_cost", None)
        if _cost_fn is None or last_chunk is None:
            return 0.0
        try:
            cost = _cost_fn(completion_response=last_chunk)
        except Exception as error:
            logger.debug(
                "[LLM] cost unavailable; exception_type={}",
                type(error).__qualname__,
            )
            return 0.0
        return float(cost or 0.0)

    def _build_error_diagnostic(
        self,
        completion_kwargs: dict[str, Any],
        exc: Exception,
    ) -> dict[str, Any]:
        error = self._error_from_attempt(exc, completion_kwargs)
        return redact_litellm_debug_arguments(
            {
                "model": self.model_name,
                "provider": self.provider,
                "stream": self.stream,
                "request": self._safe_request_metadata(completion_kwargs),
                "error": error.model_dump(mode="json"),
            },
            credentials=litellm_request_credentials(
                self.api_key, {**self.inference_args, **completion_kwargs}
            ),
        )

    def _safe_request_metadata(
        self, completion_kwargs: Mapping[str, object]
    ) -> dict[str, object]:
        return redact_litellm_debug_arguments(
            _request_metadata(completion_kwargs),
            credentials=litellm_request_credentials(
                self.api_key, {**self.inference_args, **completion_kwargs}
            ),
        )

    def _error_from_attempt(
        self,
        exc: Exception,
        completion_kwargs: Mapping[str, object],
    ) -> ProviderError:
        source = exc.error if isinstance(exc, _MeasuredAttemptFailure) else exc
        credentials = litellm_request_credentials(
            self.api_key, {**self.inference_args, **completion_kwargs}
        )
        error = provider_error_from_exception(
            source,
            model=self.model_name,
            provider=self.provider,
            location="LiteLLMService.complete",
            credentials=credentials,
        )
        error = ProviderError.model_validate(
            redact_litellm_debug_arguments(
                error.model_dump(mode="json"),
                credentials=credentials,
            )
        )
        if isinstance(exc, _MeasuredAttemptFailure):
            error = error.model_copy(update={"usage": exc.usage})
        return error

    def _build_usage_metrics(
        self,
        *,
        last_chunk: object,
        completion_kwargs: dict[str, Any],
    ) -> UsageMetrics:
        usage_model = str(completion_kwargs.get("model") or self.model_name)
        raw_usage = _value(last_chunk, "usage")
        return _usage_metrics_from_raw(
            raw_usage=raw_usage,
            model=usage_model,
            cost=self._completion_cost(last_chunk) if raw_usage is not None else 0.0,
        )

    async def _run_attempt(
        self,
        completion_kwargs: dict[str, LiteLLMBoundaryValue],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
    ) -> tuple[
        str,
        str | None,
        LiteLLMBoundaryValue,
        str,
        NativeCalls,
        tuple[JsonObject, ...],
    ]:
        """One provider request on this service's protocol and streaming mode."""
        measured = _AttemptUsage()
        try:
            if self.use_responses_api:
                return await self._run_responses_attempt(
                    completion_kwargs,
                    measured,
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                )
            if self.stream:
                return await self._run_chat_streaming_attempt(
                    completion_kwargs,
                    measured,
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                )
            return await self._run_chat_non_streaming_attempt(
                completion_kwargs, measured
            )
        except Exception as exc:
            usage = self._build_usage_metrics(
                last_chunk=measured.response, completion_kwargs=completion_kwargs
            ).measured
            raise _MeasuredAttemptFailure(exc, usage) from exc

    def _attempt_failure(
        self,
        span: otel_trace.Span,
        completion_kwargs: dict[str, LiteLLMBoundaryValue],
        exc: Exception,
    ) -> Failure[ProviderError]:
        error = self._error_from_attempt(exc, completion_kwargs)
        span.set_status(otel_trace.StatusCode.ERROR, error.summary)
        diagnostic = self._build_error_diagnostic(completion_kwargs, exc)
        # One attempt's failure: the retry wrapper decides whether the request
        # retries it (a warning) or fails with it (an error), and logs that.
        logger.debug(
            "[LLM] inference attempt failed config={}",
            json.dumps(diagnostic, ensure_ascii=False, default=str),
        )
        return Failure(error)

    async def _prepare_generation_kwargs(
        self,
        messages: list[LLMMessage],
        temperature: float,
        kwargs: dict[str, LiteLLMBoundaryValue],
        media: _MediaPass,
        deadline: LocalDeadline,
        prior_attempts: tuple[ProviderAttempt, ...] = (),
    ) -> Result[dict[str, LiteLLMBoundaryValue], ProviderError]:
        timeout = deadline.transport_timeout_seconds(anyio.current_time())
        completion_kwargs: dict[str, LiteLLMBoundaryValue] | None = None
        if timeout is None or timeout > 0.0:
            try:
                completion_kwargs = await run_sync(
                    partial(
                        self._build_generation_kwargs,
                        message_list=messages,
                        temperature=temperature,
                        kwargs=kwargs,
                        timeout=timeout,
                        media=media,
                    )
                )
            except Exception as exc:
                error = self._error_from_attempt(exc, kwargs).model_copy(
                    update={
                        "category": ProviderErrorCategory.CONFIGURATION,
                        "code": ProviderErrorCode.INVALID_CONFIGURATION,
                        "provider_called": False,
                        "prior_attempts": prior_attempts,
                    }
                )
                logger.debug("[LLM] Request preparation failed: {}", error.summary)
                return Failure(error)
            timeout = deadline.transport_timeout_seconds(anyio.current_time())
        if completion_kwargs is None or (timeout is not None and timeout <= 0.0):
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.TRANSPORT,
                    code=ProviderErrorCode.TIMEOUT,
                    summary="LiteLLM inference operation deadline expired",
                    location="LiteLLMService.complete",
                    context={
                        "timeout_owner": "operation_deadline",
                        "timeout_reason": "before_provider_request",
                    },
                    provider_called=False,
                    prior_attempts=prior_attempts,
                )
            )
        completion_kwargs["timeout"] = timeout
        return Success(completion_kwargs)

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
        """Return one complete generation while keeping upstream streams private."""
        # ILLMService.complete's identity parameters exist for
        # RetryWrappedLLMService's retry diagnostics; this raw adapter has no
        # use for them and is never called with them directly (retry.py never
        # forwards them to the wrapped service it decorates).
        del context_id, run_id, step_id
        if model_name and model_name != self.model_name:
            raise ValueError(
                "LiteLLMService.complete: model_name does not match the service's "
                f"bound model; bound={self.model_name!r} requested={model_name!r}"
            )
        kwargs: dict[str, LiteLLMBoundaryValue] = request_kwargs or {}
        with self._tracer.start_as_current_span("llm.complete") as span:
            span.set_attribute("llm.model", self.model_name)
            message_list = list(messages)
            media_history = take_media_history(dict(kwargs))
            accepted_media = _MediaPass(message_list, media_history)
            prior_attempts: tuple[ProviderAttempt, ...] = ()
            refused_media: tuple[MediaItemPresentation, ...] = ()
            media_rejection: MediaRejection | None = None
            prepared = await self._prepare_generation_kwargs(
                message_list,
                temperature,
                kwargs,
                accepted_media,
                deadline,
            )
            if isinstance(prepared, Failure):
                return Failure(prepared.failure())
            completion_kwargs = prepared.unwrap()

            try:
                outcome = await self._run_attempt(
                    completion_kwargs,
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                )
            except Exception as exc:
                # One deterministic media rejection is answered by sending the
                # same request once more with media one fallback down; a second
                # failure of any kind is the request's failure, and then
                # nothing was settled about the media.
                source_error = (
                    exc.error if isinstance(exc, _MeasuredAttemptFailure) else exc
                )
                retry = self._degrade_media_after_rejection(
                    source_error,
                    message_list,
                    accepted_media,
                    media_history,
                    credentials=litellm_request_credentials(
                        self.api_key, {**self.inference_args, **completion_kwargs}
                    ),
                )
                if retry is None:
                    return self._attempt_failure(span, completion_kwargs, exc)
                prior_attempts = self._error_from_attempt(
                    exc, completion_kwargs
                ).calls()
                prepared_retry = await self._prepare_generation_kwargs(
                    retry.messages,
                    temperature,
                    kwargs,
                    retry.media,
                    deadline,
                    prior_attempts,
                )
                if isinstance(prepared_retry, Failure):
                    return Failure(prepared_retry.failure())
                completion_kwargs = prepared_retry.unwrap()
                try:
                    outcome = await self._run_attempt(
                        completion_kwargs,
                        deadline=deadline,
                        stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    )
                except Exception as retry_exc:
                    failed = self._attempt_failure(
                        span, completion_kwargs, retry_exc
                    ).failure()
                    return Failure(
                        failed.model_copy(update={"prior_attempts": prior_attempts})
                    )
                accepted_media = retry.media
                refused_media = retry.refused
                media_rejection = retry.rejection
            (
                full_content,
                reasoning_content,
                last_chunk,
                finish_reason,
                tool_calls,
                native_reasoning_items,
            ) = outcome

            logger.debug("[LLM] Completion received ({} chars)", len(full_content))
            # Built before judging the content: an empty completion is still
            # a call the provider billed.
            usage = self._build_usage_metrics(
                last_chunk=last_chunk,
                completion_kwargs=completion_kwargs,
            )
            # A missing count is never fabricated onto the span either: an
            # absent OTel attribute correctly reads as "not recorded", the
            # same meaning `usage.*_tokens is None` carries here.
            if usage.input_tokens is not None:
                span.set_attribute("llm.input_tokens", usage.input_tokens)
            if usage.cached_input_tokens is not None:
                span.set_attribute("llm.cached_input_tokens", usage.cached_input_tokens)
            if usage.uncached_input_tokens is not None:
                span.set_attribute(
                    "llm.uncached_input_tokens", usage.uncached_input_tokens
                )
            if usage.output_tokens is not None:
                span.set_attribute("llm.output_tokens", usage.output_tokens)
            span.set_attribute(
                "llm.prompt_cache_key",
                str(completion_kwargs.get("prompt_cache_key") or ""),
            )
            if usage.cache_hit_rate is not None:
                span.set_attribute("llm.cache_hit_rate", usage.cache_hit_rate)
            reasoning_continuity = (
                ModelReasoningContinuity(
                    model_id=self.model_config.model_name,
                    items=[{"reasoning_content": reasoning_content}],
                )
                if reasoning_content is not None
                and not self.use_responses_api
                and _requires_native_reasoning(
                    self.provider, self.api_base, completion_kwargs
                )
                else None
            )
            if (
                self.provider == "anthropic"
                and tool_calls.tool_calls
                and not _thinking_disabled(completion_kwargs)
            ):
                thinking_items = [
                    {"thinking_blocks": item["thinking_blocks"]}
                    for item in native_reasoning_items
                    if item.get("thinking_blocks")
                ]
                if thinking_items:
                    reasoning_continuity = ModelReasoningContinuity(
                        model_id=self.model_config.model_name,
                        items=thinking_items,
                    )
            return Success(
                ModelCompletion(
                    content=full_content,
                    usage=usage,
                    prior_attempts=prior_attempts,
                    finish_reason=finish_reason or "unknown",
                    reasoning_content=reasoning_content,
                    reasoning_continuity=reasoning_continuity,
                    tool_calls=tool_calls.tool_calls,
                    additional_calls=tool_calls.additional_calls,
                    malformed_call=tool_calls.malformed_call,
                    item_counts=tool_calls.item_counts,
                    media_delivery=self._media_delivery_report(
                        accepted_media, refused_media, media_rejection
                    ),
                )
            )

    def _media_delivery_report(
        self,
        accepted: _MediaPass,
        refused: tuple[MediaItemPresentation, ...],
        rejection: MediaRejection | None,
    ) -> MediaDeliveryReport | None:
        """What the accepted request sent as media and what it withheld."""
        sent = accepted.sent()
        if not sent and not refused:
            return None
        return MediaDeliveryReport(
            model=self.model_name, sent=sent, refused=refused, rejection=rejection
        )

    def _provider_error_from_exception(self, error: Exception) -> ProviderError:
        return provider_error_from_exception(
            error,
            model=self.model_name,
            provider=self.provider,
            location="LiteLLMService.complete",
            credentials=self._request_credentials(),
        )

    def _request_credentials(self) -> tuple[str, ...]:
        """What every error text of this service's requests is masked with."""
        return litellm_request_credentials(self.api_key, self.inference_args)


def build_litellm_service(
    config: ProviderInferenceConfig,
    model_name: str,
) -> ILLMService:
    return LiteLLMService(config, model_name)
