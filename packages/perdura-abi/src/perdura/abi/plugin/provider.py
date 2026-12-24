"""Default agent inference provider contracts and registry.

Provider capability is a host-facing surface contract. It is not a standalone
plugin taxonomy entry or a second plugin package kind.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum, unique
from typing import Annotated, Protocol, Required, Self, TypedDict

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import TranscriptPresentation
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.plugin.implementation import PluginImplementationReference
from perdura.abi.plugin.media import ProviderMediaCapability
from perdura.abi.plugin.media_delivery import MediaDeliveryReport
from perdura.abi.plugin.output_cap import DEFAULT_REPLY_OUTPUT_TOKENS
from perdura.abi.plugin.provider_search import (
    MaterializedProviderSearchCredentials,
    PreparedProviderSearchRoute,
    ProviderSearchExecutor,
)
from perdura.abi.plugin.provider_usage import (
    CostBasis,
    ProviderAttempt,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SkipValidation,
    field_validator,
    model_validator,
)
from returns.result import Result


class MessageRole(StrEnum):
    """Provider-neutral message roles accepted at the inference ABI."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"
    FUNCTION = "function"


class ReasoningEffort(StrEnum):
    """Reasoning-effort levels accepted by configured models."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


@unique
class NativeToolChoicePolicy(StrEnum):
    """Provider-neutral tool-choice requirements for live execution Steps."""

    REQUIRED_SINGLE = "required_single"
    # The model may call a tool or answer, and calls at most one tool.
    SINGLE = "single"


NATIVE_TOOL_CHOICE_POLICY_KEY = "native_tool_choice_policy"


def anthropic_messages_tool_choice(
    policy: NativeToolChoicePolicy | None,
) -> dict[str, object] | None:
    """The Anthropic Messages `tool_choice` object a policy is sent as.

    The one statement for every route that speaks that protocol. Anthropic
    refuses the forcing choices `any` and `tool` for current models with HTTP
    400 `invalid_request_error`, so REQUIRED_SINGLE asks for one call with
    `auto` and parallel tool use disabled. A reply that still carries no call
    is answered by the runtime as on any route that does not honour a required
    choice, not as a provider failure.
    """

    if policy in {
        NativeToolChoicePolicy.REQUIRED_SINGLE,
        NativeToolChoicePolicy.SINGLE,
    }:
        return {"type": "auto", "disable_parallel_tool_use": True}
    return None


# The conversation one request belongs to, carried across the inference ABI as
# a provider-neutral request-kwargs key. Each adapter that speaks it maps the
# value onto its own wire header and consumes the key, so it never reaches a
# provider SDK as an unknown argument.
PROMPT_SESSION_ID_KEY = "prompt_session_id"


LITELLM_CATALOG_PROVIDER_NAMES: tuple[str, ...] = (
    "anthropic",
    "openai",
    "responses",
)
LITELLM_PROVIDER_ALIAS_NAMES: tuple[str, ...] = ()
LITELLM_PROVIDER_NAMES: tuple[str, ...] = tuple(
    sorted(
        {
            *LITELLM_CATALOG_PROVIDER_NAMES,
            *LITELLM_PROVIDER_ALIAS_NAMES,
        }
    )
)


class ModelReasoningContinuity(BaseModel):
    """Native reasoning needed to keep a provider request valid.

    Only provider request-validity exceptions capture this value. The
    model identity prevents replay after a model switch. Opaque JSON keeps
    the persisted message schema closed at the external protocol boundary.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str
    items: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="model.reasoning_continuity.items"),
    ]

    @field_validator("items")
    @classmethod
    def _validate_items(cls, value: JsonValue) -> JsonValue:
        if not isinstance(value, list) or not all(
            isinstance(item, dict) for item in value
        ):
            raise ValueError(
                "ModelReasoningContinuity.items must be a JSON array of objects; "
                f"actual={type(value).__name__}"
            )
        return value


class LLMMessage(TypedDict, total=False):
    """Primitive provider message crossing the inference ABI."""

    role: Required[str]
    content: Required[str | list[dict[str, object]]]
    name: str
    # OpenAI-chat-shaped calls an assistant message replays, each
    # `{"id", "type": "function", "function": {"name", "arguments"}}` with
    # `arguments` a JSON string; each adapter translates them to its own
    # protocol's native call item.
    tool_calls: list[dict[str, object]]
    # The call a `tool` message answers.
    tool_call_id: str
    # Anthropic cache control on the enclosing tool_result.
    cache_control: dict[str, str]
    reasoning_continuity: ModelReasoningContinuity
    reasoning_content: str
    thinking_blocks: list[JsonObject]


@dataclass(frozen=True)
class RequiredThinkingReplay:
    message_index: int
    blocks: tuple[JsonObject, ...]


def required_thinking_replay(
    messages: Sequence[LLMMessage],
    *,
    target_model_id: str,
) -> RequiredThinkingReplay | None:
    """The signed blocks belonging to the latest call being answered."""
    latest = next(
        (
            index
            for index in range(len(messages) - 1, -1, -1)
            if messages[index]["role"] == "assistant"
        ),
        None,
    )
    if latest is None:
        return None
    message = messages[latest]
    calls = message.get("tool_calls") or []
    answered = {
        item.get("tool_call_id")
        for item in messages[latest + 1 :]
        if item["role"] == "tool"
    }
    if not any(call.get("id") in answered for call in calls):
        return None
    continuity = message.get("reasoning_continuity")
    if (
        continuity is None
        or continuity.model_id != target_model_id
        or not isinstance(continuity.items, list)
    ):
        return None
    # Consecutive USER messages merge, so TOOL(result) + USER(text) still
    # answers the latest tool_use. Its complete thinking/signature is required:
    # https://platform.claude.com/docs/en/api/messages/stream
    # https://platform.claude.com/docs/en/build-with-claude/thinking#preserving-thinking-blocks
    blocks: list[JsonObject] = []
    for item in continuity.items:
        if not isinstance(item, dict):
            continue
        candidates = (
            item.get("thinking_blocks") if "thinking_blocks" in item else [item]
        )
        if isinstance(candidates, list):
            blocks.extend(
                dict(block)
                for block in candidates
                if isinstance(block, dict)
                and block.get("type") in {"thinking", "redacted_thinking"}
            )
    return RequiredThinkingReplay(latest, tuple(blocks)) if blocks else None


class ModelToolCall(BaseModel):
    """One provider-native tool invocation in a complete model generation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: JsonObject


class ModelAdditionalCall(BaseModel):
    """A native call a generation carried after its first, kept as received.

    A Step runs only its completion's first call; a later call is recorded for
    audit and diagnostics; the Step result states how many did not run. Its parts are
    whatever the provider sent: an absent id or name stays None, and the
    arguments stay their text even when they are not valid JSON.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str | None = None
    name: str | None = None
    arguments: str = ""


def _require_lowercase_sha256_hex(value: str, *, symbol: str) -> str:
    """Validate the one hex-digest shape shared by every cache-prefix boundary."""

    if any(character not in "0123456789abcdef" for character in value):
        raise ValueError(
            f"{symbol}.fingerprint must be lowercase SHA-256 hex; actual={value!r}"
        )
    return value


class PromptCacheBoundary(BaseModel):
    """A later cache boundary beside the routing one, present only when the
    request carries something to bound there. It never contributes to
    `prompt_cache_key` derivation: only `PromptCacheDirective`'s own routing
    fields do that.

    `message_index` names the Provider message this boundary ends inside.
    `extended` always shares `PromptCacheDirective.message_index` -- it ends
    later in the same message the routing boundary does -- while
    `retained_tail` (PROMPT-TAIL-003) can end many messages later, at the end
    of the last retained turn's final message, so it carries its own index
    rather than assuming message index 1.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_index: int = Field(ge=0)
    content_characters: int = Field(ge=0)
    fingerprint: str = Field(min_length=64, max_length=64)

    @field_validator("fingerprint")
    @classmethod
    def _validate_fingerprint(cls, value: str) -> str:
        return _require_lowercase_sha256_hex(value, symbol="PromptCacheBoundary")


class PromptCacheDirective(BaseModel):
    """Provider-neutral identity and boundaries for one stable prompt prefix.

    `message_index`, `content_characters`, and `fingerprint` are the routing
    boundary: the sole input to `prompt_cache_key` derivation. `extended` and
    `retained_tail`, when present, are later boundaries a Provider adapter may realize
    only on a route proven to carry them; a route that cannot prove that sends the
    routing boundary alone, exactly as before these fields existed. Neither ever
    contributes to `prompt_cache_key` derivation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_index: int = Field(ge=0)
    content_characters: int = Field(ge=0)
    fingerprint: str = Field(min_length=64, max_length=64)
    extended: PromptCacheBoundary | None = None
    # The boundary at the end of the last retained turn's final Provider
    # message, immediately before the current user message (PROMPT-TAIL-003).
    # None when the snapshot has no retained turn.
    retained_tail: PromptCacheBoundary | None = None
    # Recorded only for an ordinary transcript. A projecting prefix omits it,
    # so its fingerprint stays the one written before this field existed.
    transcript_presentation: TranscriptPresentation | None = None

    @field_validator("fingerprint")
    @classmethod
    def _validate_fingerprint(cls, value: str) -> str:
        return _require_lowercase_sha256_hex(value, symbol="PromptCacheDirective")

    @field_validator("transcript_presentation")
    @classmethod
    def _ordinary_presentation_or_absent(
        cls, value: TranscriptPresentation | None
    ) -> TranscriptPresentation | None:
        if value is TranscriptPresentation.STATE_PROJECTING:
            raise ValueError(
                "PromptCacheDirective.transcript_presentation is recorded only "
                "for an ordinary transcript; a projecting prefix omits it"
            )
        return value


def fingerprint_prompt_cache_prefix(
    *,
    system_role: str,
    system_content: str,
    first_user_prefix: str,
    transcript_presentation: str | None = None,
) -> str:
    """Hash the canonical provider-visible identity of one stable prefix.

    ``transcript_presentation`` participates only when the caller supplies it.
    A projecting prefix omits it, so an existing fingerprint stays stable.
    """

    identity: dict[str, object] = {
        "system": {"role": system_role, "content": system_content},
        "first_user_prefix": first_user_prefix,
    }
    if transcript_presentation is not None:
        identity["transcript_presentation"] = transcript_presentation
    canonical = json.dumps(
        identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def fingerprint_prompt_cache_retained_tail(
    *,
    system_role: str,
    system_content: str,
    messages_through_boundary: Sequence[tuple[str, str]],
    transcript_presentation: str | None = None,
) -> str:
    """Fingerprint PROMPT-TAIL-003's retained-tail boundary.

    ``messages_through_boundary`` is every Provider message strictly after
    the system message, in role/content order, through the boundary message
    itself -- whose own content the caller has already truncated to the
    boundary's exact character offset. Reuses `fingerprint_prompt_cache_prefix`,
    the sole fingerprinting helper `_extended_prompt_cache_boundary` already
    uses, instead of hashing independently: `first_user_prefix` there holds
    the canonical JSON of this ordered sequence rather than one message's
    plain text, because unlike the routing and extended boundaries -- which
    always land inside the one message at `PromptCacheDirective.message_index`
    -- the retained-tail boundary can land many messages later.
    """

    canonical_prefix = json.dumps(
        [
            {"role": role, "content": content}
            for role, content in messages_through_boundary
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return fingerprint_prompt_cache_prefix(
        system_role=system_role,
        system_content=system_content,
        first_user_prefix=canonical_prefix,
        transcript_presentation=transcript_presentation,
    )


def derive_prompt_cache_key(
    *,
    api_model: str,
    directive: PromptCacheDirective,
) -> str:
    """Derive the opaque `perdura:v1:` Provider cache-routing key.

    Keyed by `api_model` and `directive.fingerprint` alone: neither
    `directive.extended` nor `directive.retained_tail` ever participates,
    matching each one's own contract that only the routing fields drive
    `prompt_cache_key` derivation. Every Provider adapter that sends a
    `prompt_cache_key` must call this instead of deriving its own.
    """

    identity = f"{api_model}\0{directive.fingerprint}".encode()
    digest = base64.urlsafe_b64encode(hashlib.sha256(identity).digest()).rstrip(b"=")
    return f"perdura:v1:{digest.decode('ascii')}"


# Keyed into the digest so a session identity can never collide with a cache
# key derived from the same primitives, although both wear the same opaque
# `perdura:v1:` prefix.
_PROMPT_SESSION_DOMAIN = "perdura.prompt_session"


def derive_prompt_session_id(*, context_id: ContextId, model_id: str) -> str:
    """Stable opaque conversation identity for one Context on one model.

    Every Run of a Context extends one conversation, so its Steps share the
    identity while they run on the same model, and a model change starts a
    new one.
    """

    identity = f"{_PROMPT_SESSION_DOMAIN}\0{context_id}\0{model_id}".encode()
    digest = base64.urlsafe_b64encode(hashlib.sha256(identity).digest()).rstrip(b"=")
    return f"perdura:v1:{digest.decode('ascii')}"


def take_prompt_session_id(request_kwargs: MutableMapping[str, object]) -> str | None:
    """Remove one request's conversation identity from its neutral carrier.

    Removing rather than reading is the point: every adapter that speaks the
    key consumes it here, so it can reach neither a request body nor a provider
    SDK's keyword arguments. `None` means the caller named no conversation.
    """

    raw_session_id = request_kwargs.pop(PROMPT_SESSION_ID_KEY, None)
    if raw_session_id is None:
        return None
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise ValueError(
            f"{PROMPT_SESSION_ID_KEY} must be a non-empty string; "
            f"actual={type(raw_session_id).__name__}"
        )
    return raw_session_id


@unique
class AnthropicCacheBoundaryKind(StrEnum):
    """Which `PromptCacheDirective` boundary one Anthropic marker realizes.

    The caller's declared route capability decides the set it passes to
    `apply_anthropic_prompt_cache_directive` (PROMPT-TAIL-002); the function
    itself holds no provider-name branch and no fixed "always realize
    routing" assumption beyond what its caller asks for.
    """

    ROUTING = "routing"
    EXTENDED = "extended"
    RETAINED_TAIL = "retained_tail"
    # Positional, not a Kernel projection: the last block before the latest
    # assistant message. Only that assistant replays signed thinking, so the
    # entry written here holds no thinking a later request strips, and the
    # next request, whose prefix runs through this point unchanged, reads it.
    BEFORE_LATEST_ASSISTANT = "before_latest_assistant"


# Anthropic's Messages API accepts at most four `cache_control` breakpoints
# per request. See https://platform.claude.com/docs/en/build-with-claude/prompt-caching
_ANTHROPIC_CACHE_MARKER_LIMIT = 4


@dataclass(frozen=True)
class _AnthropicCacheMarker:
    """One boundary this call is being asked to realize, flattened to the
    triple `apply_anthropic_prompt_cache_directive` needs to verify and place
    it: which Provider message it ends inside, at what character offset, and
    the fingerprint that offset must reproduce."""

    kind: AnthropicCacheBoundaryKind
    message_index: int
    content_characters: int
    fingerprint: str


def _requested_cache_markers(
    directive: PromptCacheDirective,
    realize: frozenset[AnthropicCacheBoundaryKind],
) -> tuple[_AnthropicCacheMarker, ...]:
    """The markers this call actually places: the caller's requested kinds,
    narrowed to the boundaries the directive actually carries. Requesting a
    kind the directive has no boundary for (e.g. `retained_tail` on a Step 0
    snapshot) places no marker for it rather than raising, because the
    directive -- not the caller's static capability declaration -- is what
    states whether that boundary exists on this exact request."""

    markers: list[_AnthropicCacheMarker] = []
    if AnthropicCacheBoundaryKind.ROUTING in realize:
        markers.append(
            _AnthropicCacheMarker(
                kind=AnthropicCacheBoundaryKind.ROUTING,
                message_index=directive.message_index,
                content_characters=directive.content_characters,
                fingerprint=directive.fingerprint,
            )
        )
    if (
        AnthropicCacheBoundaryKind.EXTENDED in realize
        and directive.extended is not None
    ):
        markers.append(
            _AnthropicCacheMarker(
                kind=AnthropicCacheBoundaryKind.EXTENDED,
                message_index=directive.extended.message_index,
                content_characters=directive.extended.content_characters,
                fingerprint=directive.extended.fingerprint,
            )
        )
    if (
        AnthropicCacheBoundaryKind.RETAINED_TAIL in realize
        and directive.retained_tail is not None
    ):
        markers.append(
            _AnthropicCacheMarker(
                kind=AnthropicCacheBoundaryKind.RETAINED_TAIL,
                message_index=directive.retained_tail.message_index,
                content_characters=directive.retained_tail.content_characters,
                fingerprint=directive.retained_tail.fingerprint,
            )
        )
    return tuple(markers)


def prompt_cache_leading_text(
    content: str | Sequence[Mapping[str, object]],
) -> str | None:
    """Read the text addressed by cache offsets, stopping at the first block."""

    if isinstance(content, str):
        return content
    first = content[0] if content else {}
    text = first.get("text") if first.get("type") == "text" else None
    return text if isinstance(text, str) else None


def _expected_marker_fingerprint(
    marker: _AnthropicCacheMarker,
    *,
    messages: Sequence[LLMMessage],
    boundary_content: str,
    system_role: str,
    system_content: str,
    transcript_presentation: str | None,
) -> str | None:
    if marker.kind is not AnthropicCacheBoundaryKind.RETAINED_TAIL:
        return fingerprint_prompt_cache_prefix(
            system_role=system_role,
            system_content=system_content,
            first_user_prefix=boundary_content,
            transcript_presentation=transcript_presentation,
        )
    boundary_message = messages[marker.message_index]
    preceding: list[tuple[str, str]] = []
    for message in messages[1 : marker.message_index]:
        text = prompt_cache_leading_text(message["content"])
        if text is None:
            return None
        preceding.append((message["role"], text))
    return fingerprint_prompt_cache_retained_tail(
        system_role=system_role,
        system_content=system_content,
        messages_through_boundary=(
            *preceding,
            (str(boundary_message.get("role")), boundary_content),
        ),
        transcript_presentation=transcript_presentation,
    )


def _mark_message(
    message: LLMMessage,
    *,
    markers: Sequence[_AnthropicCacheMarker],
    messages: Sequence[LLMMessage],
    system_role: str,
    system_content: str,
    transcript_presentation: str | None,
    marker_budget: int,
    routing_one_hour: bool,
    allow_short_ttl: bool,
) -> tuple[LLMMessage, int]:
    role = message.get("role")
    content = message["content"]
    if role not in ("user", "assistant", "tool"):
        if isinstance(content, list):
            return message, 0
        raise ValueError(
            "apply_anthropic_prompt_cache_directive: a marked message must be "
            f"text user/assistant/tool content; role={role!r} "
            f"content_type={type(content).__name__}"
        )
    text = prompt_cache_leading_text(content)
    if text is None:
        return message, 0

    marked_offsets: dict[int, bool] = {}
    for marker in markers:
        if marker.content_characters > len(text):
            if isinstance(content, list):
                continue
            raise ValueError(
                "apply_anthropic_prompt_cache_directive: boundary offset is "
                f"outside its message; kind={marker.kind.value} "
                f"offset={marker.content_characters} "
                f"message_characters={len(text)}"
            )
        if marker.content_characters == 0:
            if isinstance(content, list):
                continue
            raise ValueError(
                "apply_anthropic_prompt_cache_directive: a cache boundary must "
                f"have a non-empty resident prefix; kind={marker.kind.value}"
            )
        expected = _expected_marker_fingerprint(
            marker,
            messages=messages,
            boundary_content=text[: marker.content_characters],
            system_role=system_role,
            system_content=system_content,
            transcript_presentation=transcript_presentation,
        )
        if expected is None:
            continue
        if expected != marker.fingerprint:
            raise ValueError(
                "apply_anthropic_prompt_cache_directive: directive fingerprint "
                f"does not match the exact provider messages; "
                f"kind={marker.kind.value} message_index={marker.message_index} "
                f"content_characters={marker.content_characters}"
            )
        long_lived = (
            routing_one_hour and marker.kind is AnthropicCacheBoundaryKind.ROUTING
        )
        if allow_short_ttl or long_lived:
            offset = marker.content_characters
            marked_offsets[offset] = long_lived or marked_offsets.get(offset, False)

    if not marked_offsets or not marker_budget:
        return message, 0

    def control_at(offset: int) -> dict[str, str]:
        if marked_offsets[offset]:
            return {"type": "ephemeral", "ttl": "1h"}
        return {"type": "ephemeral"}

    marked = message.copy()
    if isinstance(content, list):
        first_block = content[0]
        if role == "tool":
            if (
                len(content) == 1
                and len(text) in marked_offsets
                and "cache_control" not in message
            ):
                marked["cache_control"] = control_at(len(text))
                return marked, 1
            return message, 0
        if "cache_control" in first_block:
            return message, 0
        if first_block.keys() - {"type", "text"}:
            if len(text) not in marked_offsets:
                return message, 0
            marked["content"] = [
                {**first_block, "cache_control": control_at(len(text))},
                *content[1:],
            ]
            return marked, 1

    blocks: list[dict[str, object]] = []
    offsets = sorted(marked_offsets)[:marker_budget]
    start = 0
    for offset in offsets:
        blocks.append(
            {
                "type": "text",
                "text": text[start:offset],
                "cache_control": control_at(offset),
            }
        )
        start = offset
    if start < len(text):
        blocks.append({"type": "text", "text": text[start:]})
    if isinstance(content, list):
        blocks.extend(content[1:])
    # A replayed call or the id a result answers stays on the marked message.
    marked["content"] = blocks
    return marked, len(offsets)


def apply_anthropic_prompt_cache_directive(
    messages: Sequence[LLMMessage],
    directive: PromptCacheDirective,
    *,
    realize: frozenset[AnthropicCacheBoundaryKind],
    routing_one_hour: bool = False,
) -> tuple[LLMMessage, ...]:
    """Realize the requested, verifiable boundaries at exact Anthropic breakpoints.

    For block lists, offsets and fingerprints address the leading text block.
    Slice only that text; any following blocks stay in their original order
    outside this breakpoint. A block-list tool result can be marked on its
    enclosing tool_result only when the offset covers its entire content.
    Although the API schema exposes cache_control on the nested text and image
    types, the caching guide specifies breakpoints on top-level blocks:
    https://platform.claude.com/docs/en/build-with-claude/prompt-caching#what-cannot-be-cached

    Leave a boundary unmarked when the list has no addressable text prefix,
    the prefix cannot be represented exactly, or the marker budget or TTL
    ordering would preclude it. Other boundaries can still be realized.
    Fingerprint mismatches and invalid text-only offsets remain errors.
    `realize` states the caller's route capability. A requested
    `BEFORE_LATEST_ASSISTANT` marker is positional and placed last, into
    whatever budget the directive boundaries leave. The optional long TTL
    belongs to the routing marker alone and must precede any short marker.
    """

    markers = _requested_cache_markers(directive, realize)
    if not markers:
        if AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT in realize:
            return _mark_before_latest_assistant(messages)
        return tuple(messages)
    if len(markers) > _ANTHROPIC_CACHE_MARKER_LIMIT:
        raise ValueError(
            "apply_anthropic_prompt_cache_directive: requested more markers "
            f"than Anthropic's per-request limit; requested={len(markers)} "
            f"limit={_ANTHROPIC_CACHE_MARKER_LIMIT}"
        )
    if not messages:
        raise ValueError(
            "apply_anthropic_prompt_cache_directive: at least a system "
            "message is required to realize any boundary"
        )
    system_message = messages[0]
    system_role = system_message.get("role")
    system_content = system_message.get("content")
    if system_role != "system" or not isinstance(system_content, str):
        raise ValueError(
            "apply_anthropic_prompt_cache_directive: message zero must be a "
            f"text system message; role={system_role!r} "
            f"content_type={type(system_content).__name__}"
        )

    markers_by_message: dict[int, list[_AnthropicCacheMarker]] = {}
    for marker in markers:
        if marker.message_index < 1 or marker.message_index >= len(messages):
            raise ValueError(
                "apply_anthropic_prompt_cache_directive: boundary message "
                f"index is outside the request; kind={marker.kind.value} "
                f"index={marker.message_index} message_count={len(messages)}"
            )
        markers_by_message.setdefault(marker.message_index, []).append(marker)

    budget = _ANTHROPIC_CACHE_MARKER_LIMIT
    last_long_ttl = -1
    first_short_ttl = len(messages)
    for index, message in enumerate(messages):
        ttls = _cache_control_ttls(message)
        budget = max(0, budget - len(ttls))
        if "1h" in ttls:
            last_long_ttl = index
        if any(ttl != "1h" for ttl in ttls):
            first_short_ttl = min(first_short_ttl, index)
    routing_location = (directive.message_index, directive.content_characters)
    routing_one_hour = (
        routing_one_hour
        and directive.message_index < first_short_ttl
        and all(
            (marker.message_index, marker.content_characters) >= routing_location
            for marker in markers
        )
    )

    recorded_presentation = directive.transcript_presentation
    presentation = (
        None if recorded_presentation is None else recorded_presentation.value
    )
    transformed: list[LLMMessage] = []
    for index, message in enumerate(messages):
        message_markers = markers_by_message.get(index)
        if message_markers is None:
            transformed.append(message)
            continue
        marked, used = _mark_message(
            message,
            markers=message_markers,
            messages=messages,
            system_role=system_role,
            system_content=system_content,
            transcript_presentation=presentation,
            marker_budget=budget,
            routing_one_hour=routing_one_hour,
            allow_short_ttl=index > last_long_ttl,
        )
        budget -= used
        transformed.append(marked)
    if AnthropicCacheBoundaryKind.BEFORE_LATEST_ASSISTANT in realize:
        return _mark_before_latest_assistant(transformed)
    return tuple(transformed)


# Top-level user content blocks that carry `cache_control` on the wire.
_ANTHROPIC_MARKABLE_BLOCK_TYPES = frozenset({"text", "image", "document"})


def _cache_control_ttls(message: LLMMessage) -> list[object]:
    """The `ttl` of every marker on the message or its blocks, None if unset."""

    controls: list[object] = [message.get("cache_control")]
    content = message["content"]
    if isinstance(content, list):
        controls.extend(block.get("cache_control") for block in content)
    return [control.get("ttl") for control in controls if isinstance(control, dict)]


def _mark_before_latest_assistant(
    messages: Sequence[LLMMessage],
) -> tuple[LLMMessage, ...]:
    """Mark the last block before the latest assistant message, if allowed.

    It is placed after every directive boundary and only into the budget they
    left, so a request at Anthropic's limit drops this marker first and the
    directive boundaries stay exactly as without it. It is also omitted when
    that block already carries a marker, when a 1h-TTL marker sits at or after
    it (longer TTLs must precede shorter ones), or when the block cannot carry
    one: an empty text, a message other than user or tool, or a block type
    outside `_ANTHROPIC_MARKABLE_BLOCK_TYPES`.
    """

    latest = next(
        (
            index
            for index in range(len(messages) - 1, -1, -1)
            if messages[index]["role"] == "assistant"
        ),
        None,
    )
    if latest is None or latest < 2:
        return tuple(messages)
    used = 0
    last_long_ttl = -1
    for index, message in enumerate(messages):
        ttls = _cache_control_ttls(message)
        used += len(ttls)
        if "1h" in ttls:
            last_long_ttl = index
    target_index = latest - 1
    if used >= _ANTHROPIC_CACHE_MARKER_LIMIT or target_index < last_long_ttl:
        return tuple(messages)
    target = messages[target_index]
    if target_index == last_long_ttl and target.get("cache_control") is not None:
        return tuple(messages)
    content = target["content"]
    marked = target.copy()
    ephemeral = {"type": "ephemeral"}
    if target["role"] == "tool":
        # The enclosing tool_result is the block that ends this message.
        if "cache_control" in target:
            return tuple(messages)
        marked["cache_control"] = ephemeral
    elif target["role"] != "user":
        return tuple(messages)
    elif isinstance(content, str):
        if not content:
            return tuple(messages)
        marked["content"] = [
            {"type": "text", "text": content, "cache_control": ephemeral}
        ]
    else:
        last = content[-1] if content else None
        if (
            last is None
            or "cache_control" in last
            or last.get("type") not in _ANTHROPIC_MARKABLE_BLOCK_TYPES
        ):
            return tuple(messages)
        marked["content"] = [*content[:-1], {**last, "cache_control": ephemeral}]
    return (*messages[:target_index], marked, *messages[target_index + 1 :])


class ModelOutputItemCounts(BaseModel):
    """Provider output items counted at the item ceiling."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    reasoning: int = Field(ge=0)
    message: int = Field(ge=0)


class ModelCompletion(BaseModel):
    """One complete logical Provider generation at the public ABI boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Empty replies are provider evidence; the Step classifies them.
    content: str = ""
    usage: UsageMetrics
    finish_reason: str = Field(min_length=1)
    # The generation's first native call; a Step runs it.
    tool_calls: tuple[ModelToolCall, ...] = ()
    malformed_call: ModelAdditionalCall | None = None
    item_counts: ModelOutputItemCounts | None = None
    # Every native call after the first, in model order, as received.
    additional_calls: tuple[ModelAdditionalCall, ...] = ()
    # A provider's own reasoning/thinking text, verbatim, when it returns one;
    # None when it does not. Never derived from `content` by re-parsing
    # (USAGE-AUTH-003).
    reasoning_content: str | None = None
    # Native reasoning retained only when a provider requires replay for
    # validity. Responses and ordinary Chat requests never populate this.
    reasoning_continuity: ModelReasoningContinuity | None = None
    # The calls this request made before the one that produced this
    # completion. `usage` stays this call's own, because it is also read as
    # the measured size of the prompt.
    prior_attempts: tuple[ProviderAttempt, ...] = ()
    # What this request sent as media and what it withheld after a rejection;
    # None when it carried none. Committed with the Step, so a later request
    # of the Task reads what a provider accepted and refused from here.
    media_delivery: MediaDeliveryReport | None = None

    @model_validator(mode="after")
    def _require_additional_calls_follow_first(self) -> ModelCompletion:
        if (
            self.additional_calls
            and not self.tool_calls
            and self.malformed_call is None
        ):
            raise ValueError(
                "ModelCompletion additional_calls follow a first tool call; "
                f"additional_calls={len(self.additional_calls)}"
            )
        return self


# HTTP statuses that mean the provider rejected the credential itself. A
# protocol-level rejection is the only proof that a local subscription login is
# unusable; a credential payload's own expiry field is never consulted.
CREDENTIAL_REJECTED_STATUS_CODES = (401, 403)


class ProviderError(BaseModel):
    """Typed terminal Provider failure with diagnostic location and context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: ProviderErrorCategory
    code: ProviderErrorCode
    summary: str = Field(min_length=1)
    location: str = Field(min_length=1)
    context: dict[str, JsonValue] = Field(default_factory=dict)
    # What the provider measured for the call that produced this error; None
    # when it measured nothing.
    usage: UsageMetrics | None = None
    # The calls this request made before the one that produced this error.
    prior_attempts: tuple[ProviderAttempt, ...] = ()
    # False when no upstream request was made, including local preparation
    # failure and a deadline ending before an attempt or during backoff.
    provider_called: bool = True

    @model_validator(mode="after")
    def _require_a_call_for_usage(self) -> ProviderError:
        if not self.provider_called and self.usage is not None:
            raise ValueError(
                "ProviderError.usage requires a provider call; "
                f"code={self.code.value!r} location={self.location!r}"
            )
        return self

    def calls(self) -> tuple[ProviderAttempt, ...]:
        """Every provider call this failed request made, the failing one last."""
        if not self.provider_called:
            return self.prior_attempts
        return (
            *self.prior_attempts,
            ProviderAttempt(code=self.code, cause=self.code.value, usage=self.usage),
        )

    @property
    def retry_after_seconds(self) -> float | None:
        """A validated request-local provider delay, when the provider supplied one."""
        value = self.context.get("retry_after_seconds")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            seconds = float(value)
        except OverflowError:
            return None
        if not math.isfinite(seconds) or seconds < 0.0:
            return None
        return seconds


class ProviderModelMetadata(BaseModel):
    """Provider model configuration without resolved credential material."""

    model_config = ConfigDict(frozen=True)

    model_name: str
    provider: str
    api_base: str | None = None
    args: dict[str, object] = Field(default_factory=dict)
    stream: bool = True
    reasoning_effort: str | None = None
    # What the operator states this model accepts, for a model its provider
    # does not know or knows wrongly. None means "not stated": the provider
    # answers from what it knows of the model.
    supports_image_input: bool | None = None
    supports_pdf_input: bool | None = None
    supports_audio_input: bool | None = None
    supports_video_input: bool | None = None
    # Subscription providers are not billed per call, so they estimate locally
    # from these; see provider_pricing.estimate_usage_cost.
    input_price_per_1m: float = Field(default=0.0, ge=0.0)
    output_price_per_1m: float = Field(default=0.0, ge=0.0)
    cached_input_price_per_1m: float = Field(default=0.0, ge=0.0)
    # Whether this configured route's own live cache-behavior proof has been
    # recorded (PROMPT-TAIL-001): a declared capability of
    # the route, not a guess from a model or provider name. Defaults to
    # unproven for every route. An Anthropic Messages adapter realizes any
    # `cache_control` marker only when this is true; nothing in this change
    # sets it true anywhere -- that is the separate live-proof stage's job,
    # once it records the three-request proof the decision requires.
    anthropic_cache_markers_proven: bool = False

    @model_validator(mode="after")
    def _reject_args_shadowing_declared_fields(self) -> Self:
        """ACE-007: `args` is a free-form escape hatch for a protocol's own
        passthrough options; it must never carry a second, untyped spelling
        of a field this model already declares (the live incident this
        member fixes: `args.base_url` silently shadowed `api_base`)."""
        declared_fields = {name.upper() for name in ProviderModelConfig.model_fields}
        for key in self.args:
            if key.upper() in declared_fields:
                raise ValueError(
                    "ProviderModelConfig.args: key "
                    f"{key!r} shadows the declared field of the same name; "
                    "set that field directly instead of duplicating it inside "
                    "args"
                )
        return self


class ProviderModelConfig(ProviderModelMetadata):
    """One provider's model configuration with its resolved credential."""

    api_key: str | None = None


class ProviderInferenceConfig(BaseModel):
    """Primitive runtime configuration exposed to provider factories."""

    model_config = ConfigDict(frozen=True)

    default_model_id: str
    seed: int
    models: dict[str, ProviderModelConfig]
    # Output tokens one reply may use unless a model states a smaller maximum
    # or its entry or the request names its own cap.
    max_output_tokens: int = Field(default=DEFAULT_REPLY_OUTPUT_TOKENS, gt=0)
    provider_app_config: dict[str, dict[str, object]] = Field(default_factory=dict)


class ILLMService(Protocol):
    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        # The upper bound on how long a streaming attempt may go without
        # receiving any chunk before it fails and yields its turn back to
        # the caller's retry loop, instead of silently consuming the whole
        # `deadline`. Every implementation accepts and forwards this value
        # unchanged; only an implementation whose transport can itself
        # detect a stalled stream (LiteLLMService today) acts on it. An
        # adapter whose transport already has an equivalent phase guardrail
        # through a different owner (Codex HTTP/WebSocket, Claude Code)
        # accepts and ignores it.
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
        # Present so a Step-scoped caller can pass its own identity straight
        # through the ILLMService interface, not just to the concrete
        # RetryWrappedLLMService decorator. An implementation with no use for
        # them accepts and ignores them; only RetryWrappedLLMService's retry
        # diagnostics currently read them.
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
    ) -> Result[ModelCompletion, ProviderError]: ...


type ProviderServiceFactory = Callable[
    [ProviderInferenceConfig, str],
    ILLMService,
]


class ProviderCatalog(Protocol):
    """Narrow provider discovery surface consumed by config read models."""

    def list_provider_descriptors(self) -> tuple[ProviderDescriptor, ...]: ...

    def resolve_provider_capability(
        self, provider_name: str
    ) -> ProviderCapability | None: ...


type ProviderCapabilityResolver = Callable[[str], ProviderCapability | None]
"""One provider name resolved to its capability for one already-chosen scope.

A reader that holds this has had the owner scope chain resolved for it, so it
cannot accidentally answer for a scope it does not serve.
"""


type ProviderSandboxEnvMutator = Callable[[MutableMapping[str, str]], None]


class ProviderCredentialMode(StrEnum):
    API_KEY = "api_key"  # pragma: allowlist secret
    LOCAL_SUBSCRIPTION = "local_subscription"


class AccountUsageAccessMode(StrEnum):
    NONE = "none"
    API_KEY = "api_key"  # pragma: allowlist secret
    LOCAL_SUBSCRIPTION = "local_subscription"


class AccountUsageWindow(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    used_percent: float | None = None
    reset_at: float | None = None
    detail: str | None = None


class AccountUsageSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    source: str
    fetched_at: float
    title: str = "Account limits"
    plan: str | None = None
    windows: tuple[AccountUsageWindow, ...] = ()
    details: tuple[str, ...] = ()
    unavailable_reason: str | None = None

    @property
    def available(self) -> bool:
        return bool(self.windows or self.details) and not self.unavailable_reason


@unique
class AccountUsageErrorCode(StrEnum):
    """Why a usage read failed, in terms a Dashboard can say in its own words."""

    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"


class AccountUsageFetchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    snapshot: AccountUsageSnapshot | None = None
    error: str | None = None
    error_code: AccountUsageErrorCode | None = None
    # A provider's own wait before the next read, when it named one.
    retry_after_seconds: float | None = None


class ProviderAccountUsageRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    base_url: str | None = None
    api_key: str | None = None
    auth_file: str | None = None


type ProviderAccountUsageFetcher = Callable[
    [ProviderAccountUsageRequest],
    AccountUsageFetchResult,
]


def parse_usage_number(value: object) -> float | None:
    """One figure out of a provider usage payload, or None when it carries none.

    The same figure arrives as a JSON number from one endpoint and as decimal
    text from another -- chatgpt.com sends `credits.balance` as a string -- so
    both spellings are the one fact. `bool` is excluded despite subclassing
    `int`: a flag is not a quantity.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        parsed = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
    else:
        return None
    if math.isnan(parsed) or math.isinf(parsed):
        return None
    return parsed


def parse_usage_timestamp(value: object) -> float | None:
    """One reset instant as epoch seconds, from an epoch number or ISO-8601 text.

    A naive timestamp is read as UTC, which is what every provider usage
    endpoint means by one.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    normalized = f"{text[:-1]}+00:00" if text.endswith("Z") else text
    try:
        moment = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    anchored = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return anchored.timestamp()


def format_usage_plan_label(value: object) -> str | None:
    """A provider plan slug as a display label, or None when there is no slug.

    Words carrying digits stay verbatim: `claude_max_20x` reads as
    "Claude Max 20x", not "Claude Max 20X".
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip().replace("_", " ").replace("-", " ")
    words = cleaned.split()
    if not words:
        return None
    return " ".join(
        word if any(character.isdigit() for character in word) else word.capitalize()
        for word in words
    )


class ModelListSource(StrEnum):
    """The authoritative state of a provider model catalog."""

    DYNAMIC = "dynamic"
    UNAVAILABLE = "unavailable"


class ProviderModelOption(BaseModel):
    """A single selectable model plus the reasoning-effort levels it supports."""

    model_config = ConfigDict(frozen=True, protected_namespaces=())

    model_name: str
    display_name: str = ""
    supported_efforts: tuple[str, ...] = ()
    max_output_tokens: int | None = Field(default=None, gt=0, strict=True)


class ProviderModelListRequest(BaseModel):
    """One ask for the models a configured provider exposes.

    It carries no address: the endpoint a provider is listed from is provider
    configuration, so a lister reads it from its own configuration and never
    from the caller.
    """

    model_config = ConfigDict(frozen=True)

    provider: str
    auth_file: str | None = None


class ProviderModelListResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    models: tuple[ProviderModelOption, ...] = ()
    source: ModelListSource = ModelListSource.UNAVAILABLE
    error: str | None = None
    # Lets a consumer tell a rejected credential apart from an unreachable
    # network without parsing ``error``.
    error_code: ProviderErrorCode | None = None


type ProviderModelLister = Callable[
    [ProviderModelListRequest],
    ProviderModelListResult,
]

type ProviderMediaCapabilityResolver = Callable[
    [ProviderModelMetadata],
    tuple[ProviderMediaCapability, ...],
]
"""One configured model resolved to the media its provider accepts for it."""


class ProviderLoginStatus(StrEnum):
    UNKNOWN = "unknown"
    LOGGED_IN = "logged_in"
    LOGGED_OUT = "logged_out"
    NOT_APPLICABLE = "not_applicable"


class ProviderAuthSource(StrEnum):
    """Where a subscription provider reads its default login on this machine."""

    FILE = "file"
    KEYCHAIN = "keychain"


class ProviderAuthStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    auth_file_path: str | None = None
    # Where the default login is read from when no auth file is configured;
    # `auth_file_path` is that source's file when it is a file.
    auth_source: ProviderAuthSource | None = None
    login_status: ProviderLoginStatus = ProviderLoginStatus.NOT_APPLICABLE


type ProviderAuthStatusProvider = Callable[[], ProviderAuthStatus]


class ProviderModelPrice(BaseModel):
    """What a price table holds for one model, per one million tokens."""

    model_config = ConfigDict(frozen=True)

    input_per_1m: float = Field(ge=0.0)
    output_per_1m: float = Field(ge=0.0)


type ProviderModelPriceResolver = Callable[
    [ProviderModelMetadata],
    ProviderModelPrice | None,
]
"""One model resolved to its table price, or None when the table lacks it."""


class ProviderAuthReadiness(StrEnum):
    """Provider-neutral readiness of a saved model's local auth."""

    READY = "ready"
    MISSING = "missing"
    UNKNOWN = "unknown"


class ProviderAuthState(BaseModel):
    """Result of probing a provider's local auth without a live request.

    Provider-declared and provider-neutral: the host maps it into its own
    health-report vocabulary without knowing which provider produced it.
    """

    model_config = ConfigDict(frozen=True)

    readiness: ProviderAuthReadiness
    message: str = ""


type ProviderAuthStateResolver = Callable[[str | None], ProviderAuthState]


class ProviderDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    auth_mode: ProviderCredentialMode
    default_api_base_url: str | None
    auth_label: str
    auth_copy: str
    requires_api_key: bool
    accepts_auth_file: bool
    account_usage_access_mode: AccountUsageAccessMode
    # Whether this protocol reads a configured API base; a Setup surface offers
    # the field only where it does.
    supports_custom_base_url: bool = False
    auth_file_path: str | None = None
    login_status: ProviderLoginStatus = ProviderLoginStatus.UNKNOWN


@unique
class WireProtocol(StrEnum):
    """Closed set of inference wire protocols this repository implements.

    Closed on purpose: an undeclarable protocol is a construction error rather
    than a free-text string nobody set, and a fourth protocol costs an
    implementation instead of a label.
    """

    OPENAI_CHAT_COMPLETIONS = "openai_chat_completions"
    OPENAI_RESPONSES = "openai_responses"
    ANTHROPIC_MESSAGES = "anthropic_messages"


# The request path each protocol actually reaches, relative to the base URL its
# transport is configured with. This is the single authority behind
# `ProviderCapability.debug_request_path`, which used to be an independently
# settable field whose default was a claim no declaration author had made.
_WIRE_PROTOCOL_REQUEST_PATHS: dict[WireProtocol, str] = {
    WireProtocol.OPENAI_CHAT_COMPLETIONS: "chat/completions",
    WireProtocol.OPENAI_RESPONSES: "responses",
    WireProtocol.ANTHROPIC_MESSAGES: "v1/messages",
}


type ProviderSearchRoutePreparer = Callable[
    [ProviderModelMetadata], PreparedProviderSearchRoute
]

type ProviderSearchCredentialPreparer = Callable[
    [ProviderModelMetadata], Awaitable[MaterializedProviderSearchCredentials]
]


class ProviderCapability(BaseModel):
    """Static provider metadata that the host projects into setup/settings/runtime."""

    # `extra="forbid"`: a declaration that sets a name this model does not
    # carry -- `debug_request_path`, which is now derived, being the live
    # example -- is refused rather than accepted and ignored.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True, extra="forbid")

    provider_name: str
    credential_mode: ProviderCredentialMode = ProviderCredentialMode.API_KEY
    auth_label: str = ""
    auth_copy: str = ""
    requires_api_key: bool | None = None
    accepts_auth_file: bool | None = None
    account_usage_access_mode: AccountUsageAccessMode = AccountUsageAccessMode.NONE
    account_usage_fetcher: ProviderAccountUsageFetcher | None = None
    model_lister: ProviderModelLister | None = None
    auth_status_provider: ProviderAuthStatusProvider | None = None
    auth_state_resolver: ProviderAuthStateResolver | None = None
    login_hint: str = ""
    quick_setup_hint: str = ""
    search_executor: ProviderSearchExecutor | None = None
    search_route_preparer: ProviderSearchRoutePreparer | None = None
    # Called after native authorization for one attempt, never for readiness.
    search_credential_preparer: ProviderSearchCredentialPreparer | None = None
    # What this provider's models accept. When `media_capability_resolver` is
    # set this is only the provider's default for a model the resolver has no
    # fact about; the resolver answers for one configured model.
    media_capabilities: tuple[ProviderMediaCapability, ...] = ()
    media_capability_resolver: ProviderMediaCapabilityResolver | None = None
    # The table price of one model name, offline. Only a provider that carries
    # a price table declares it.
    model_price_resolver: ProviderModelPriceResolver | None = None
    # A subscription provider is not billed per call; this names the API
    # provider whose price table describes the same models.
    equivalent_api_provider: str = ""
    supports_prompt_cache: bool = False
    # ACE-005: declarative, so the CLI/application boundary can reject a
    # request that configures a field this protocol does not honor instead
    # of silently accepting and ignoring it (the live incident this member
    # fixes was exactly a configured `api_base` a protocol never read).
    supports_custom_base_url: bool = False
    supports_non_streaming: bool = False
    # What this capability's own inference requests speak, and what its
    # `search_executor` speaks. Both are declared, never inferred: the display
    # label this repository used to read as a proxy for the first was a default
    # value, so a capability that set nothing appeared to claim a protocol.
    wire_protocol: WireProtocol
    search_protocol: WireProtocol | None = None
    debug_default_base_url: str | None = None

    @field_validator("provider_name", mode="before")
    @classmethod
    def _normalize_provider_name(cls, value: object) -> str:
        normalized = str(value).strip().lower()
        if not normalized:
            raise ValueError("ProviderCapability.provider_name must be non-empty")
        return normalized

    @field_validator("debug_default_base_url", mode="before")
    @classmethod
    def _normalize_debug_default_base_url(cls, value: object) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip().rstrip("/")
        return normalized or None

    @field_validator("auth_label", "auth_copy", mode="before")
    @classmethod
    def _normalize_descriptor_text(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @model_validator(mode="after")
    def _validate_search_protocol_declaration(self) -> ProviderCapability:
        """`search_protocol` is meaningful exactly when there is an executor.

        Refused at construction in both directions rather than accepted and
        ignored: an ignored half-declaration is the shape of defect this pair
        of fields exists to remove.
        """
        if self.search_executor is not None and self.search_protocol is None:
            raise ValueError(
                "ProviderCapability.search_executor requires search_protocol"
            )
        if self.search_executor is None and self.search_protocol is not None:
            raise ValueError(
                "ProviderCapability.search_protocol requires search_executor"
            )
        return self

    @model_validator(mode="after")
    def _validate_capability(self) -> ProviderCapability:
        if (
            self.account_usage_access_mode is not AccountUsageAccessMode.NONE
            and self.account_usage_fetcher is None
        ):
            raise ValueError(
                "ProviderCapability.account_usage_access_mode requires "
                "account_usage_fetcher"
            )
        if (
            self.account_usage_access_mode is AccountUsageAccessMode.NONE
            and self.account_usage_fetcher is not None
        ):
            raise ValueError(
                "ProviderCapability.account_usage_fetcher requires a concrete "
                "account_usage_access_mode"
            )
        if not self.auth_label:
            if self.credential_mode is ProviderCredentialMode.API_KEY:
                object.__setattr__(self, "auth_label", "API key")
            else:
                object.__setattr__(self, "auth_label", "Local subscription login")
        if not self.auth_copy:
            if self.credential_mode is ProviderCredentialMode.API_KEY:
                object.__setattr__(
                    self,
                    "auth_copy",
                    "This provider uses a direct endpoint plus API key.",
                )
            else:
                object.__setattr__(
                    self,
                    "auth_copy",
                    "This provider is configured through a local subscription login.",
                )
        if self.requires_api_key is None:
            object.__setattr__(
                self,
                "requires_api_key",
                self.credential_mode is ProviderCredentialMode.API_KEY,
            )
        if self.accepts_auth_file is None:
            object.__setattr__(
                self,
                "accepts_auth_file",
                self.credential_mode is not ProviderCredentialMode.API_KEY,
            )
        return self

    def prepare_search_route(
        self, configuration: ProviderModelMetadata
    ) -> PreparedProviderSearchRoute:
        """Resolve this capability's compatible route without acquiring credentials."""
        if configuration.provider.strip().casefold() != self.provider_name:
            raise ValueError("Search configuration names another provider capability")
        if self.search_executor is None or self.search_route_preparer is None:
            raise ValueError("The selected provider has no prepared search route")
        if (
            self.search_protocol != self.wire_protocol
            and (configuration.api_base or "").strip()
        ):
            raise ValueError(
                "The configured endpoint does not declare the search protocol"
            )
        return self.search_route_preparer(configuration)

    def model_price_for(
        self, model_config: ProviderModelMetadata
    ) -> ProviderModelPrice | None:
        """The table price of one model, or None when this provider has no table."""
        if self.model_price_resolver is None:
            return None
        return self.model_price_resolver(model_config)

    def media_capabilities_for(
        self, model_config: ProviderModelMetadata
    ) -> tuple[ProviderMediaCapability, ...]:
        """The media this capability's provider accepts for one configured model.

        A provider whose answer depends on the model declares a resolver; every
        other provider's declared `media_capabilities` is the answer.
        """
        if self.media_capability_resolver is None:
            return self.media_capabilities
        return self.media_capability_resolver(model_config)

    @property
    def debug_request_path(self) -> str:
        """Request path this capability's declared wire protocol reaches.

        Derived, not declared: the display label and the protocol are one
        knowledge point with one representation.
        """
        return _WIRE_PROTOCOL_REQUEST_PATHS[self.wire_protocol]

    @property
    def supports_account_usage(self) -> bool:
        return self.account_usage_access_mode is not AccountUsageAccessMode.NONE

    # These three answer an operator question about the provider: can it search
    # server-side, can it list models, can it report auth status. `auth_state_resolver`
    # deliberately has no counterpart -- it resolves an auth string the host already
    # holds, so its presence answers nothing an operator would ask, and publishing
    # it would only widen the surface a Dashboard could switch on.
    @property
    def supports_server_side_search(self) -> bool:
        return self.search_executor is not None

    @property
    def provides_model_listing(self) -> bool:
        return self.model_lister is not None

    @property
    def provides_auth_status(self) -> bool:
        return self.auth_status_provider is not None

    def resolve_default_base_url(self) -> str | None:
        """The base URL declared by this provider capability."""
        return self.debug_default_base_url

    def descriptor(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            name=self.provider_name,
            auth_mode=self.credential_mode,
            default_api_base_url=self.resolve_default_base_url(),
            auth_label=self.auth_label,
            auth_copy=self.auth_copy,
            requires_api_key=bool(self.requires_api_key),
            accepts_auth_file=bool(self.accepts_auth_file),
            account_usage_access_mode=self.account_usage_access_mode,
            supports_custom_base_url=self.supports_custom_base_url,
            auth_file_path=None,
            login_status=ProviderLoginStatus.UNKNOWN,
        )


class ProviderSpec(BaseModel, frozen=True):
    """One default agent inference provider registration."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    name: str
    provider_names: tuple[str, ...]
    catalog_provider_names: tuple[str, ...] = ()
    capabilities: tuple[ProviderCapability, ...] = ()
    description: str = ""
    tokenizer_label: str = ""
    sandbox_env_mutator: ProviderSandboxEnvMutator | None = None
    factory: ProviderServiceFactory
    # The implementation modules this provider's inference calls into, so the
    # Host can prepare them off the event loop before the first decision.
    implementations: tuple[
        SkipValidation[PluginImplementationReference[object]], ...
    ] = ()

    @field_validator("name", "description")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator(
        "provider_names",
        "catalog_provider_names",
        mode="before",
    )
    @classmethod
    def _normalize_names(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            normalized = value.strip().lower()
            return (normalized,) if normalized else ()
        if not isinstance(value, tuple | list):
            raise TypeError("provider names must be a string sequence")
        names: list[str] = []
        for item in value:
            normalized = str(item).strip().lower()
            if normalized and normalized not in names:
                names.append(normalized)
        return tuple(names)

    @model_validator(mode="after")
    def _validate_spec(self) -> ProviderSpec:
        if not self.name:
            raise ValueError("ProviderSpec.name must be non-empty")
        if not self.provider_names:
            raise ValueError("ProviderSpec.provider_names must be non-empty")
        capability_names = {
            capability.provider_name for capability in self.capabilities
        }
        unknown_names = capability_names.difference(self.provider_names)
        if unknown_names:
            rendered = ", ".join(sorted(unknown_names))
            raise ValueError(
                f"ProviderSpec.capabilities contains unknown provider names: {rendered}"
            )
        return self

    @property
    def catalog_names(self) -> tuple[str, ...]:
        if self.catalog_provider_names:
            return self.catalog_provider_names
        return self.provider_names

    def capability_for(self, provider_name: str) -> ProviderCapability:
        normalized = provider_name.strip().lower()
        for capability in self.capabilities:
            if capability.provider_name == normalized:
                return capability
        if normalized not in self.provider_names:
            raise ValueError(
                "ProviderSpec.capability_for: "
                f"provider={provider_name!r} is not owned by spec name={self.name!r}"
            )
        # A spec-owned provider name with no declaration of its own. The
        # protocol is stated here rather than defaulted on the model: this
        # synthesized capability declares no executor, so nothing routes or
        # decides on it, and it renders the Chat Completions request path the
        # host's own generic transport reaches.
        return ProviderCapability(
            provider_name=normalized,
            wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
        )


__all__ = [
    "LITELLM_CATALOG_PROVIDER_NAMES",
    "LITELLM_PROVIDER_ALIAS_NAMES",
    "LITELLM_PROVIDER_NAMES",
    "NATIVE_TOOL_CHOICE_POLICY_KEY",
    "PROMPT_SESSION_ID_KEY",
    "AccountUsageAccessMode",
    "AccountUsageErrorCode",
    "AccountUsageFetchResult",
    "AccountUsageSnapshot",
    "AccountUsageWindow",
    "AnthropicCacheBoundaryKind",
    "CostBasis",
    "ILLMService",
    "LLMMessage",
    "MessageRole",
    "ModelAdditionalCall",
    "ModelCompletion",
    "ModelListSource",
    "ModelOutputItemCounts",
    "ModelReasoningContinuity",
    "ModelToolCall",
    "NativeToolChoicePolicy",
    "PromptCacheBoundary",
    "PromptCacheDirective",
    "ProviderAccountUsageFetcher",
    "ProviderAccountUsageRequest",
    "ProviderAttempt",
    "ProviderAuthReadiness",
    "ProviderAuthSource",
    "ProviderAuthState",
    "ProviderAuthStateResolver",
    "ProviderAuthStatus",
    "ProviderAuthStatusProvider",
    "ProviderCapability",
    "ProviderCapabilityResolver",
    "ProviderCatalog",
    "ProviderCredentialMode",
    "ProviderDescriptor",
    "ProviderError",
    "ProviderErrorCategory",
    "ProviderErrorCode",
    "ProviderInferenceConfig",
    "ProviderLoginStatus",
    "ProviderMediaCapabilityResolver",
    "ProviderModelConfig",
    "ProviderModelListRequest",
    "ProviderModelListResult",
    "ProviderModelLister",
    "ProviderModelMetadata",
    "ProviderModelOption",
    "ProviderModelPrice",
    "ProviderModelPriceResolver",
    "ProviderSandboxEnvMutator",
    "ProviderSearchCredentialPreparer",
    "ProviderSearchRoutePreparer",
    "ProviderServiceFactory",
    "ProviderSpec",
    "ReasoningEffort",
    "UsageMetrics",
    "WireProtocol",
    "anthropic_messages_tool_choice",
    "apply_anthropic_prompt_cache_directive",
    "derive_prompt_cache_key",
    "derive_prompt_session_id",
    "fingerprint_prompt_cache_prefix",
    "fingerprint_prompt_cache_retained_tail",
    "format_usage_plan_label",
    "parse_usage_number",
    "parse_usage_timestamp",
    "prompt_cache_leading_text",
    "required_thinking_replay",
    "take_prompt_session_id",
]
