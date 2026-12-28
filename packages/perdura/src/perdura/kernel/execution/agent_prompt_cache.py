"""Provider-cache-prefix projection over one recorded Agent prompt snapshot.

The stable-prefix projection consumes a finished `AgentPromptSnapshot` and adds no
state back to it.
`agent_prompt_cache_prefix` remains the sole Provider-cache-key authority
(`docs/architecture/context-lifecycle-and-data-plane.md`). `agent_prompt.py`
does not re-export these two names -- every caller imports them from here
directly, which is what keeps this a one-directional dependency instead of an
import cycle.
"""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
    TranscriptPresentation,
    data_plane_sections_at,
)
from perdura.abi.plugin.provider import (
    PromptCacheBoundary,
    PromptCacheDirective,
    fingerprint_prompt_cache_prefix,
    fingerprint_prompt_cache_retained_tail,
    prompt_cache_leading_text,
)
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
)
from perdura.kernel.execution.agent_prompt_rendering import render_data_plane_sections
from perdura.kernel.execution.prompt_composition import retained_history_characters
from pydantic import BaseModel, ConfigDict, Field

_PROMPT_CACHE_BOUNDARY_KINDS = frozenset(
    {
        AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT.value,
        AgentDataPlaneSectionKind.CODE_HISTORY.value,
        AgentDataPlaneSectionKind.FUNCTIONS.value,
        AgentDataPlaneSectionKind.HANDLES.value,
        AgentDataPlaneSectionKind.VARIABLES.value,
    }
)


class AgentPromptCachePrefix(BaseModel):
    """One canonical stable-prefix projection shared by runtime and diagnostics.

    `directive` carries both boundaries a Provider adapter may realize.
    `stable_prompt_characters` is the routing prefix's own total character
    count (system content plus its leading data-plane text).
    `extended_prompt_characters` is the same total for the later
    boundary that ends after Code History, and is `None` exactly when
    `directive.extended` is `None` — a request with no Code History section
    has no extended prefix. `retained_tail_prompt_characters` is the same
    total for the retained-tail boundary (PROMPT-TAIL-003): system content,
    plus the full Data Plane, plus the retained-turn history alone, ending
    immediately before the current user message. `None` exactly when
    `directive.retained_tail` is `None` — a snapshot with no retained turn has
    no retained-tail prefix. These two later totals are Dashboard-only: no
    realization or routing code reads them, only `directive`'s own boundaries
    do that.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    directive: PromptCacheDirective
    stable_prompt_characters: int = Field(ge=0)
    extended_prompt_characters: int | None = Field(default=None, ge=0)
    retained_tail_prompt_characters: int | None = Field(default=None, ge=0)


def agent_prompt_cache_prefix(
    snapshot: AgentPromptSnapshot,
) -> AgentPromptCachePrefix | None:
    """Project the exact stable leading text of a versioned Agent request."""

    if snapshot.context_segments is not None:
        return _segment_cache_prefix(snapshot)
    messages = snapshot.provider_messages
    if len(messages) < 2 or messages[0].role is not AgentProviderRole.SYSTEM:
        raise ValueError(
            "agent_prompt_cache_prefix: provider projection must begin with a "
            f"system message; roles={[message.role.value for message in messages]!r}"
        )
    first_user = messages[1]
    if first_user.role is not AgentProviderRole.USER:
        raise ValueError(
            "agent_prompt_cache_prefix: provider projection requires the first "
            f"user message at index 1; role={first_user.role.value!r}"
        )
    first_user_text = prompt_cache_leading_text(first_user.content)
    if first_user_text is None:
        raise ValueError(
            "agent_prompt_cache_prefix: the first user message requires leading "
            "Data Plane text"
        )
    # The sections this message actually contains. The boundary rule below is
    # unchanged -- cut before the first Code-History-or-namespace section --
    # but it has to run over the definition segment, because that is what the
    # first user message carries once placement moves the state sections to
    # the tail. Scanning the whole tuple would find a section that is not in
    # this message at all.
    definition_sections = data_plane_sections_at(
        snapshot.data_plane_sections, SectionPlacement.DEFINITION
    )
    boundary_index = len(definition_sections)
    for index, section in enumerate(definition_sections):
        kind = (
            section.kind.value
            if isinstance(section.kind, AgentDataPlaneSectionKind)
            else section.kind
        )
        if kind in _PROMPT_CACHE_BOUNDARY_KINDS:
            boundary_index = index
            break
    stable_data_plane = render_data_plane_sections(definition_sections[:boundary_index])
    prefix_text = first_user_text[: len(stable_data_plane)]
    if prefix_text != stable_data_plane:
        raise ValueError(
            "agent_prompt_cache_prefix: first user message does not begin with "
            "the rendered stable data plane; "
            f"stable_characters={len(stable_data_plane)} "
            f"message_characters={len(first_user_text)}"
        )
    system_content = _require_system_text(messages[0].content)
    presentation = _ordinary_cache_presentation(snapshot)
    fingerprint = fingerprint_prompt_cache_prefix(
        system_role=messages[0].role.value,
        system_content=system_content,
        first_user_prefix=prefix_text,
        transcript_presentation=presentation,
    )
    extended = _extended_prompt_cache_boundary(
        sections=definition_sections,
        routing_boundary_index=boundary_index,
        system_role=messages[0].role.value,
        system_content=system_content,
        first_user_content=first_user_text,
        transcript_presentation=presentation,
    )
    retained_tail = _retained_tail_prompt_cache_boundary(
        snapshot,
        messages=messages,
        system_role=messages[0].role.value,
        system_content=system_content,
        transcript_presentation=presentation,
    )
    return AgentPromptCachePrefix(
        directive=PromptCacheDirective(
            message_index=1,
            content_characters=len(prefix_text),
            fingerprint=fingerprint,
            extended=extended,
            retained_tail=retained_tail,
            transcript_presentation=(
                None if presentation is None else TranscriptPresentation(presentation)
            ),
        ),
        stable_prompt_characters=len(system_content) + len(prefix_text),
        extended_prompt_characters=(
            None
            if extended is None
            else len(system_content) + extended.content_characters
        ),
        retained_tail_prompt_characters=(
            None
            if retained_tail is None
            else (
                len(system_content)
                + len(snapshot.data_plane_content)
                + retained_history_characters(snapshot)
            )
        ),
    )


def _segment_cache_prefix(snapshot: AgentPromptSnapshot) -> AgentPromptCachePrefix:
    """The three breakpoints of a five-section inference.

    The first user message holds the system section's Context part, the
    standing context and work history. The final breakpoint ends after the tail.
    The first is the routing boundary, so the cache key stays the same when
    Maintenance publishes new standing context or history.
    """

    segments = snapshot.context_segments
    if segments is None:
        raise ValueError("Expected a five-section inference prompt")
    system = snapshot.static_prompt_content
    stable = segments.stable

    def prefix(characters: int) -> str:
        return fingerprint_prompt_cache_prefix(
            system_role=AgentProviderRole.SYSTEM.value,
            system_content=system,
            first_user_prefix=stable[:characters],
            transcript_presentation=None,
        )

    routing = len(segments.agent)
    extended = segments.standing_end
    through = (
        stable,
        *(prompt_cache_leading_text(block) or "" for block in segments.tail),
    )
    return AgentPromptCachePrefix(
        directive=PromptCacheDirective(
            message_index=1,
            content_characters=routing,
            fingerprint=prefix(routing),
            extended=PromptCacheBoundary(
                message_index=1,
                content_characters=extended,
                fingerprint=prefix(extended),
            ),
            retained_tail=PromptCacheBoundary(
                message_index=len(through),
                content_characters=len(through[-1]),
                fingerprint=fingerprint_prompt_cache_retained_tail(
                    system_role=AgentProviderRole.SYSTEM.value,
                    system_content=system,
                    messages_through_boundary=tuple(
                        (AgentProviderRole.USER.value, text) for text in through
                    ),
                    transcript_presentation=None,
                ),
            ),
        ),
        stable_prompt_characters=len(system) + routing,
        extended_prompt_characters=len(system) + extended,
        retained_tail_prompt_characters=len(system) + sum(map(len, through)),
    )


def _ordinary_cache_presentation(snapshot: AgentPromptSnapshot) -> str | None:
    """The presentation a cache fingerprint records, or none for a projecting prefix.

    Only an ordinary transcript changes the identity. A projecting snapshot,
    and a display query with no window policy, keep the fingerprint they had
    before the presentation existed.
    """

    policy = snapshot.window_policy
    if (
        policy is None
        or policy.transcript_presentation
        is not TranscriptPresentation.ORDINARY_TRANSCRIPT
    ):
        return None
    return policy.transcript_presentation.value


def _require_system_text(content: str | tuple[JsonObject, ...]) -> str:
    """The system message never carries media; its content is always text."""

    if not isinstance(content, str):
        raise ValueError(
            "agent_prompt_cache_prefix: system message content must be plain "
            f"text; actual_type={type(content).__name__!r}"
        )
    return content


def _extended_prompt_cache_boundary(
    *,
    sections: tuple[AgentDataPlaneSection, ...],
    routing_boundary_index: int,
    system_role: str,
    system_content: str,
    first_user_content: str,
    transcript_presentation: str | None,
) -> PromptCacheBoundary | None:
    """Project the later boundary ending immediately after Code History.

    The routing boundary already stops at the first of the volatile kinds,
    and Code History is the first of those when present, so this only has a
    boundary to report when the routing boundary landed exactly on that
    section.
    """

    if routing_boundary_index >= len(sections):
        return None
    boundary_section = sections[routing_boundary_index]
    boundary_kind = (
        boundary_section.kind.value
        if isinstance(boundary_section.kind, AgentDataPlaneSectionKind)
        else boundary_section.kind
    )
    if boundary_kind != AgentDataPlaneSectionKind.CODE_HISTORY.value:
        return None
    extended_index = routing_boundary_index + 1
    stable_data_plane = render_data_plane_sections(sections[:extended_index])
    prefix_text = first_user_content[: len(stable_data_plane)]
    if prefix_text != stable_data_plane:
        raise ValueError(
            "agent_prompt_cache_prefix: first user message does not begin with "
            "the rendered extended data plane; "
            f"extended_characters={len(stable_data_plane)} "
            f"message_characters={len(first_user_content)}"
        )
    fingerprint = fingerprint_prompt_cache_prefix(
        system_role=system_role,
        system_content=system_content,
        first_user_prefix=prefix_text,
        transcript_presentation=transcript_presentation,
    )
    # Always the same message the routing boundary itself ends inside: the
    # extended boundary is a later offset within that one first user message,
    # never a later message (PromptCacheBoundary.message_index docstring).
    return PromptCacheBoundary(
        message_index=1, content_characters=len(prefix_text), fingerprint=fingerprint
    )


def _retained_tail_prompt_cache_boundary(
    snapshot: AgentPromptSnapshot,
    *,
    messages: tuple[AgentProviderMessage, ...],
    system_role: str,
    system_content: str,
    transcript_presentation: str | None,
) -> PromptCacheBoundary | None:
    """Project the boundary at the end of the last retained turn's final
    Provider message, immediately before the current user message
    (PROMPT-TAIL-003).

    `render_agent_provider_messages` always appends exactly one current user
    message last whenever `snapshot.retained_turns` is non-empty, and the
    boundary is the message right before it, whatever its role: the last
    retained turn's replayed call result, its completion, or its own mailbox
    user message. None when the snapshot has no retained turn: there is no
    earlier Provider message to bound. A call result always states its
    outcome, so the boundary message always has leading text.
    """

    if not snapshot.retained_turns:
        return None
    if len(messages) < 3 or messages[-1].role is not AgentProviderRole.USER:
        raise ValueError(
            "agent_prompt_cache_prefix: a snapshot with retained turns must "
            "render at least three Provider messages ending in the current "
            f"user message; roles={[message.role.value for message in messages]!r}"
        )
    boundary_index = len(messages) - 2
    boundary_message = messages[boundary_index]
    boundary_text = prompt_cache_leading_text(boundary_message.content)
    if boundary_text is None:
        return None
    preceding: list[tuple[str, str]] = []
    for message in messages[1:boundary_index]:
        text = prompt_cache_leading_text(message.content)
        if text is None:
            return None
        preceding.append((message.role.value, text))
    fingerprint = fingerprint_prompt_cache_retained_tail(
        system_role=system_role,
        system_content=system_content,
        messages_through_boundary=(
            *preceding,
            (boundary_message.role.value, boundary_text),
        ),
        transcript_presentation=transcript_presentation,
    )
    return PromptCacheBoundary(
        message_index=boundary_index,
        content_characters=len(boundary_text),
        fingerprint=fingerprint,
    )


__all__ = [
    "AgentPromptCachePrefix",
    "agent_prompt_cache_prefix",
]
