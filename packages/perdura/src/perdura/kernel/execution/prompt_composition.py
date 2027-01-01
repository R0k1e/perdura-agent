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
presented as a second measurement. ``rendered_prompt_characters`` sizes the exact
text a Provider was charged for, including historical prompt records.
"""

from __future__ import annotations

from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
)

# The one separator every join in this module places, and the one rule that
# places it: between each pair of non-empty parts, never around an empty one.
_PART_SEPARATOR = "\n"


def _join_parts(parts: tuple[str, ...]) -> str:
    return _PART_SEPARATOR.join(part for part in parts if part)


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


__all__ = [
    "retained_history_characters",
]
