"""What an Agent's recorded prompt was made of, as the text of each block.

``AgentPromptSnapshot`` stores the prompt in blocks; this module is the sole
place that says which block contributes which text, so the observability plugin
(``perdura.infra.diagnostics``) and the Dashboard Task history query layer
(``perdura.app.task_history_queries``) read one answer rather than two. Both live
outside ``perdura.kernel`` and neither may import the other.

Sizes are characters and UTF-8 bytes of exactly these texts. A per-block token
figure is derived from the same ``(provider, model)`` characters-per-token
ratio ``perdura.kernel.execution.usage`` folds from recorded usage, then normalized so
the blocks sum exactly to the Step's one measured ``input_tokens`` total
(TOKEN-ATTRIBUTION-001);
it is always labelled as an estimate distinct from that measured total, never
presented as a second measurement. This module also gains a reader inside
``perdura.kernel`` itself: ``rendered_prompt_characters`` is the one function that
sizes the exact text a Provider was charged for, read both by the ratio in
``kernel.execution.usage`` and by the Code History compaction trigger's estimated-
input projection in ``kernel.run.continuation_planner``.
"""

from __future__ import annotations

import math
from typing import NamedTuple

from perdura.abi.json import JsonObject
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
    render_agent_provider_messages,
)
from perdura.kernel.execution.agent_provider_message import replayed_call_text
from perdura.kernel.execution.observation_deltas import TextSizeDelta, text_size_delta
from perdura.primitive.identities import StepSeq

# The one separator every join in this module places, and the one rule that
# places it: between each pair of non-empty parts, never around an empty one.
_PART_SEPARATOR = "\n"


def _join_parts(parts: tuple[str, ...]) -> str:
    return _PART_SEPARATOR.join(part for part in parts if part)


def _join_cost(parts: tuple[str, ...]) -> int:
    """What ``_join_parts`` spends on separators for exactly these parts.

    Stated from the rule rather than measured against the joined text: a figure
    obtained by subtracting the parts from the block would agree with any join
    rule at all, including a wrong one.
    """

    return max(sum(1 for part in parts if part) - 1, 0) * len(_PART_SEPARATOR)


class PromptCompositionTexts(NamedTuple):
    """One recorded prompt, as the text each of its blocks contributed.

    The whole provider conversation is not a block: it is those blocks laid out
    for the Provider, and rendering it walks every retained turn. It is stated
    by ``provider_messages_size_delta`` so a caller that wants block sizes is
    not charged for a rendering it discards.
    """

    static_prompt: str
    data_plane: str
    retained_history: str
    current_mailbox: str

    @property
    def control_plane(self) -> str:
        """Retained turns plus this Step's mailbox — the conversation control.

        The two blocks the Agent is told about the run itself, as opposed to the
        static instructions and the Data Plane's state. Empty parts are dropped
        so a Step with no retained history is not charged for a separator.
        """
        return _join_parts((self.retained_history, self.current_mailbox))


class PromptCompositionDeltas(NamedTuple):
    """Each block's size, and how it moved since the previous Step."""

    static_prompt: TextSizeDelta
    data_plane: TextSizeDelta
    retained_history: TextSizeDelta
    current_mailbox: TextSizeDelta
    control_plane: TextSizeDelta


_EMPTY_COMPOSITION = PromptCompositionTexts(
    static_prompt="",
    data_plane="",
    retained_history="",
    current_mailbox="",
)


class ControlPlaneTurnSize(NamedTuple):
    """One retained turn, in the characters of the fields it recorded itself.

    ``completion_characters`` is ``None`` where the turn recorded no completion
    and zero for a tool-only ``ModelCompletion``, which carries no assistant
    text.
    """

    step_index: StepSeq
    mailbox_characters: int
    completion_characters: int | None


class ControlPlaneBreakdown(NamedTuple):
    """The control plane as the separately recorded pieces it is joined from.

    Every figure is ``len()`` of a field the snapshot holds on its own; the
    joined text is never parsed. ``separator_characters`` is what the two joins
    spend, so the turns, the current mailbox and it sum to the control plane
    block exactly.
    """

    turns: tuple[ControlPlaneTurnSize, ...]
    current_mailbox_characters: int
    separator_characters: int


def _retained_history_parts(snapshot: AgentPromptSnapshot) -> tuple[str, ...]:
    parts: list[str] = []
    for turn in snapshot.retained_turns:
        parts.append(turn.mailbox_content)
        if turn.completion is not None:
            parts.append(turn.completion.content)
    return tuple(parts)


def _retained_history(snapshot: AgentPromptSnapshot) -> str:
    return _join_parts(_retained_history_parts(snapshot))


def retained_history_characters(snapshot: AgentPromptSnapshot) -> int:
    """Characters of the retained-turn history alone, without the current
    mailbox joined after it.

    This is the exact span the `retained_tail` cache boundary (PROMPT-TAIL-003)
    ends at -- immediately before the current user message -- in the same
    global-character unit `prompt_composition_deltas`' blocks are measured in,
    so a caller adding `static_prompt.characters + data_plane.characters` to
    this gets the boundary's position in the composition bar's own
    coordinate space without a second accounting of what the control plane
    contains. A Step that retained no turn measures zero.
    """

    return len(_retained_history(snapshot))


def control_plane_breakdown(snapshot: AgentPromptSnapshot) -> ControlPlaneBreakdown:
    """Break the control plane into the pieces the runtime recorded separately.

    The separator figure covers both joins the block passes through: the one
    that makes the retained history out of the turns' own parts, and the one
    that puts that history in front of this Step's mailbox.
    """

    retained_parts = _retained_history_parts(snapshot)
    control_parts = (_join_parts(retained_parts), snapshot.current_mailbox_content)
    return ControlPlaneBreakdown(
        turns=tuple(
            ControlPlaneTurnSize(
                step_index=turn.step_index,
                mailbox_characters=len(turn.mailbox_content),
                completion_characters=(
                    None if turn.completion is None else len(turn.completion.content)
                ),
            )
            for turn in snapshot.retained_turns
        ),
        current_mailbox_characters=len(snapshot.current_mailbox_content),
        separator_characters=_join_cost(retained_parts) + _join_cost(control_parts),
    )


def prompt_composition_texts(
    snapshot: AgentPromptSnapshot | None,
) -> PromptCompositionTexts:
    """The blocks of one recorded prompt; an absent snapshot contributes none."""

    if snapshot is None:
        return _EMPTY_COMPOSITION
    return PromptCompositionTexts(
        static_prompt=snapshot.static_prompt_content,
        data_plane=snapshot.data_plane_content,
        retained_history=_retained_history(snapshot),
        current_mailbox=snapshot.current_mailbox_content,
    )


def _provider_message_content_text(
    message_content: str | tuple[JsonObject, ...],
) -> str:
    """Size one rendered message's content, for observability only.

    Plain text renders exactly. A media-bearing block-tuple content contributes
    its leading text block plus one short constant-width marker per media
    block instead of that block's bytes -- this function must never claim to
    size the media bytes or tokens actually sent to the provider.
    """

    if isinstance(message_content, str):
        return message_content
    parts: list[str] = []
    for block in message_content:
        if block.get("type") == AgentContentBlockKind.TEXT:
            text = block.get("text")
            parts.append(text if isinstance(text, str) else "")
            continue
        sha256 = block.get("sha256")
        token = sha256[:12] if isinstance(sha256, str) else "unknown"
        parts.append(f"[media {token}]")
    return "".join(parts)


def _provider_message_text(message: AgentProviderMessage) -> str:
    """One message's measured text: its content, then any call it replays."""

    return _join_parts(
        (
            _provider_message_content_text(message.content),
            *(replayed_call_text(call) for call in message.tool_calls),
        )
    )


def provider_messages_text(snapshot: AgentPromptSnapshot | None) -> str:
    """The exact text one prompt sent to the Provider, as one string.

    The one rendering both size readers measure: `rendered_prompt_characters`
    counts its characters and the Step prompt record's own derivation counts
    its UTF-8 bytes, so neither states a second answer for the same text.
    """

    if snapshot is None:
        return ""
    return "\n".join(
        _provider_message_text(message)
        for message in render_agent_provider_messages(snapshot)
    )


def rendered_prompt_characters(snapshot: AgentPromptSnapshot | None) -> int:
    """The exact character count of the text one prompt sent to the Provider.

    This is the one figure both the characters-per-token ratio
    (``kernel.execution.usage.characters_per_token_ratio``, TOKEN-RATIO-001) and the
    Code History compaction trigger's estimated-input projection
    (``kernel.run.continuation_planner``, TOKEN-BUDGET-001) read:
    the same text the provider counted tokens against.
    """

    return len(provider_messages_text(snapshot))


class PromptBlockEstimatedTokens(NamedTuple):
    """Each block's estimated share of one Step's measured `input_tokens`."""

    static_prompt: int | None
    data_plane: int | None
    control_plane: int | None


class ProviderMessageBreakdown(NamedTuple):
    """Mutually exclusive characters of the exact Provider conversation."""

    system: int
    retained_user: int
    # Retained assistant text plus the calls those messages replay.
    retained_assistant: int
    # Replayed call results; zero when the window replays no call.
    retained_tool: int
    current_user: int
    separators: int

    @property
    def total(self) -> int:
        return sum(self)


class ProviderMessageEstimatedTokens(NamedTuple):
    """Measured input tokens apportioned across the exclusive message shares."""

    system: int | None
    retained_user: int | None
    retained_assistant: int | None
    retained_tool: int | None
    current_user: int | None
    separators: int | None


def provider_message_breakdown(
    snapshot: AgentPromptSnapshot,
) -> ProviderMessageBreakdown:
    """Divide the rendered Provider text once, with no overlap or remainder."""

    messages = render_agent_provider_messages(snapshot)
    text = tuple(_provider_message_text(message) for message in messages)
    current_user_index = max(
        index
        for index, message in enumerate(messages)
        if message.role is AgentProviderRole.USER
    )
    system = sum(
        len(content)
        for message, content in zip(messages, text, strict=True)
        if message.role is AgentProviderRole.SYSTEM
    )
    retained_user = sum(
        len(content)
        for index, (message, content) in enumerate(zip(messages, text, strict=True))
        if message.role is AgentProviderRole.USER and index != current_user_index
    )
    retained_assistant = sum(
        len(content)
        for message, content in zip(messages, text, strict=True)
        if message.role is AgentProviderRole.ASSISTANT
    )
    retained_tool = sum(
        len(content)
        for message, content in zip(messages, text, strict=True)
        if message.role is AgentProviderRole.TOOL
    )
    current_user = len(text[current_user_index])
    return ProviderMessageBreakdown(
        system=system,
        retained_user=retained_user,
        retained_assistant=retained_assistant,
        retained_tool=retained_tool,
        current_user=current_user,
        separators=max(len(messages) - 1, 0),
    )


def estimated_provider_message_tokens(
    breakdown: ProviderMessageBreakdown,
    *,
    ratio: float,
    measured_input_tokens: int | None,
) -> ProviderMessageEstimatedTokens:
    """Apportion one measured input-token total across the exclusive shares."""

    if measured_input_tokens is None:
        return ProviderMessageEstimatedTokens(None, None, None, None, None, None)
    values = _largest_remainder_allocation(
        tuple(breakdown), ratio=ratio, total=measured_input_tokens
    )
    return ProviderMessageEstimatedTokens(*values)


def estimated_prompt_block_tokens(
    deltas: PromptCompositionDeltas,
    *,
    ratio: float,
    measured_input_tokens: int | None,
) -> PromptBlockEstimatedTokens:
    """Per-block estimated tokens, normalized to sum exactly to the Step's own
    measured `input_tokens` (TOKEN-ATTRIBUTION-001).

    Every field is `None` together when the Step's inference recorded no
    `input_tokens`: the total these blocks would share is itself unknown, so
    no per-block portion of it can be stated either -- never a zero, which
    would claim a measurement that was not made.
    """

    if measured_input_tokens is None:
        return PromptBlockEstimatedTokens(None, None, None)
    characters = (
        deltas.static_prompt.current.characters,
        deltas.data_plane.current.characters,
        deltas.control_plane.current.characters,
    )
    static_tokens, data_plane_tokens, control_plane_tokens = (
        _largest_remainder_allocation(
            characters, ratio=ratio, total=measured_input_tokens
        )
    )
    return PromptBlockEstimatedTokens(
        static_prompt=static_tokens,
        data_plane=data_plane_tokens,
        control_plane=control_plane_tokens,
    )


def _largest_remainder_allocation(
    characters: tuple[int, ...],
    *,
    ratio: float,
    total: int,
) -> tuple[int, ...]:
    """Split `total` across `characters`' proportions, summing exactly to it.

    A plain per-block `characters / ratio` would round independently and
    could sum to one more or less than the Step's own recorded total; this
    scales each raw estimate to the same total first, floors every share, and
    hands the few leftover units to the blocks with the largest fractional
    remainder -- the standard largest-remainder apportionment, so the sum is
    exact by construction rather than by coincidence.
    """

    raw = tuple(count / ratio for count in characters)
    raw_total = sum(raw)
    if raw_total <= 0:
        # No characters in any block: nothing to proportion the total by, so
        # the first block absorbs it rather than guessing a split.
        return (total, *([0] * (len(characters) - 1)))
    scaled = tuple(value / raw_total * total for value in raw)
    floors = [math.floor(value) for value in scaled]
    remainder = total - sum(floors)
    fractional_order = sorted(
        range(len(scaled)),
        key=lambda index: scaled[index] - floors[index],
        reverse=True,
    )
    for index in fractional_order[:remainder]:
        floors[index] += 1
    return tuple(floors)


def provider_messages_size_delta(
    snapshot: AgentPromptSnapshot,
    previous: AgentPromptSnapshot | None,
) -> TextSizeDelta:
    """Size the whole rendered provider conversation, for a caller that wants it.

    Kept out of ``prompt_composition_deltas`` because rendering the conversation
    is the expensive half of the work and only the observability plugin reads
    the figure; every other caller sizes the blocks and pays nothing for this.
    """

    return text_size_delta(
        provider_messages_text(snapshot),
        provider_messages_text(previous),
    )


def prompt_composition_deltas(
    snapshot: AgentPromptSnapshot,
    previous: AgentPromptSnapshot | None,
) -> PromptCompositionDeltas:
    """Size every block of one prompt against the Step recorded before it."""

    current = prompt_composition_texts(snapshot)
    before = prompt_composition_texts(previous)
    return PromptCompositionDeltas(
        static_prompt=text_size_delta(current.static_prompt, before.static_prompt),
        data_plane=text_size_delta(current.data_plane, before.data_plane),
        retained_history=text_size_delta(
            current.retained_history, before.retained_history
        ),
        current_mailbox=text_size_delta(
            current.current_mailbox, before.current_mailbox
        ),
        control_plane=text_size_delta(current.control_plane, before.control_plane),
    )


__all__ = [
    "ControlPlaneBreakdown",
    "ControlPlaneTurnSize",
    "PromptBlockEstimatedTokens",
    "PromptCompositionDeltas",
    "PromptCompositionTexts",
    "ProviderMessageBreakdown",
    "ProviderMessageEstimatedTokens",
    "control_plane_breakdown",
    "estimated_prompt_block_tokens",
    "estimated_provider_message_tokens",
    "prompt_composition_deltas",
    "prompt_composition_texts",
    "provider_message_breakdown",
    "provider_messages_size_delta",
    "provider_messages_text",
    "rendered_prompt_characters",
    "retained_history_characters",
]
