"""What this Task's next prompt is projected to cost, in tokens.

Deriving the estimate is one cohesive concern, and it is
the only part of that module that reads a recorded prompt at all. The
comparison against the budget itself stays in the one compactable-prefix
authority.

The projection anchors on the previous Step's provider-measured input tokens
rather than a re-render of the whole previous prompt: only the turns entering
or leaving the retained-turn window are rendered, each exactly once, so a
retained observation body is never counted both in the anchor and in the
delta.
"""

from __future__ import annotations

import math
from typing import NamedTuple

from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentGenerationTurn
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import (
    CompactablePrefixMode,
    CompactionTarget,
)
from perdura.kernel.execution.code_history_state import (
    render_code_history,
    render_compacted_transcript,
)
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.transcript import render_generation_turn

# A prompt that fits leaves this much of the window at most, whatever the
# configured factors say.
_FIT_CEILING_FACTOR = 0.98


def fits_context_budget(
    projected_tokens: int,
    *,
    context_window: int,
    context_budget_measured_factor: float,
    context_budget_estimated_factor: float,
) -> bool:
    """Whether a candidate prompt's projected tokens fit the budget.

    The one fit computation every remedy asks. A candidate prompt was never
    sent, so it has no measured figure of its own: its projection is held to
    the stricter of the two thresholds, which bounds it by both.
    """

    return projected_tokens <= math.floor(
        context_window
        * min(
            context_budget_measured_factor,
            context_budget_estimated_factor,
            _FIT_CEILING_FACTOR,
        )
    )


def projected_target_text(
    *,
    mode: CompactablePrefixMode,
    projected_history: CodeHistoryState,
) -> str:
    """The text the compaction target's replacement carries into this Step.

    The Code History block for the index target; the summary that replaced
    the transcript's prefix for the summary target, whose surviving turns are
    counted as entering and leaving turns instead.
    """

    if mode.target is CompactionTarget.CODE_HISTORY:
        return render_code_history(projected_history) or ""
    return render_compacted_transcript(projected_history) or ""


def estimated_input_tokens_for_window(
    state: ContextState,
    *,
    prior_steps: tuple[StepProjection, ...],
    projected_target_text: str,
    previous_retained: tuple[AgentGenerationTurn, ...],
    candidate_retained: tuple[AgentGenerationTurn, ...],
    measured_input_tokens: int | None,
    mode: CompactablePrefixMode,
    previous_summary_characters: int,
    ratio: float,
    replays_calls: bool,
) -> int:
    """Estimate the next prompt's tokens given the retained-turn sets on
    each side of this projection.

    Anchors on ``measured_input_tokens`` and adjusts only for what changed:
    the turns in ``candidate_retained`` but not ``previous_retained``
    (entering) minus the turns in ``previous_retained`` but not
    ``candidate_retained`` (leaving), each rendered exactly once so a turn
    retained on both sides cancels out of the delta rather than being
    re-rendered. The caller decides how ``previous_retained`` is scoped: an
    ordinary admission's excludes the newly completed Step's own turn (always
    "entering"); a context-overflow retry's covers the same turns the retry
    itself sees, since both concern the same Step. No measured figure (e.g. a
    provider refusal) anchors on the recorded prompt characters instead.

    Each target's replacement text is added as its own delta on top. A Code
    History target's previous length is the previous prompt's recorded
    section. A summary target's turns are already the entering/leaving delta
    -- the turns a fresh summary replaced leave -- and only the summary
    itself is added, against ``previous_summary_characters``: the summary the
    previous prompt carried.
    """

    previous = _previous_prompt_projection(state, prior_steps=prior_steps, mode=mode)
    base_tokens = (
        measured_input_tokens
        if measured_input_tokens is not None
        else math.ceil(previous.prompt_characters / ratio)
    )
    entering, leaving = _entering_and_leaving_turns(
        previous_retained=previous_retained,
        candidate_retained=candidate_retained,
    )
    delta_characters = _rendered_characters(
        entering, replays_calls=replays_calls
    ) - _rendered_characters(leaving, replays_calls=replays_calls)
    previous_target_characters = (
        previous.target_characters
        if mode.target is CompactionTarget.CODE_HISTORY
        else previous_summary_characters
    )
    delta_characters += len(projected_target_text) - previous_target_characters
    return max(0, base_tokens + math.ceil(delta_characters / ratio))


def one_more_step_growth_tokens(
    state: ContextState,
    *,
    prior_steps: tuple[StepProjection, ...],
    ratio: float,
) -> int | None:
    """A typical ordinary Step's own tail growth, in tokens.

    Reuses the same measured-character-delta approach applied to the *whole*
    recorded prompt across the two most recent recorded Steps: how much the
    latest recorded Step's own rendered prompt grew over the one immediately
    before it. This is the headroom question one hypothetical additional
    ordinary Step asks (APPEND-011): given the last *confirmed* prompt size
    (`measured_input_tokens`, not this admission's own already-crossing
    projection, which already carries the compaction target's own growth),
    would one more Step's typical, target-independent growth on top of it
    still fit the budget. `None` -- never zero -- when fewer than two prior
    Steps have a recorded decision to compare: there is no evidence here,
    not evidence of flat growth, and the caller must not read an absence of
    evidence as proof of headroom (the caller treats `None` as "no room").
    Zero only when two comparable Steps were actually found and their
    measured growth was zero or negative (a floor advance between them
    shrank the prompt rather than grew it) -- a negative "growth" is not
    evidence that headroom is even larger than measured, it is evidence the
    last two Steps are not comparable, so it is floored at zero rather than
    subtracted.
    """

    # `prior_history_steps` is already ordered by Step index.
    if len(prior_steps) < 2:
        return None
    prompts = state.step_prompts
    earlier = prompts.get(prior_steps[-2].step_id)
    latest = prompts.get(prior_steps[-1].step_id)
    if earlier is None or latest is None:
        return None
    growth_characters = max(
        0,
        latest.sizes.provider_messages.characters
        - earlier.sizes.provider_messages.characters,
    )
    return math.ceil(growth_characters / ratio)


class _PreviousPrompt(NamedTuple):
    """The previous Step's recorded sizes, in the characters this math uses."""

    prompt_characters: int
    target_characters: int


_NO_PREVIOUS_PROMPT = _PreviousPrompt(prompt_characters=0, target_characters=0)


def _previous_prompt_projection(
    state: ContextState,
    *,
    prior_steps: tuple[StepProjection, ...],
    mode: CompactablePrefixMode,
) -> _PreviousPrompt:
    # The latest prior Step *that recorded a prompt* -- the same backward
    # search `most_recent_measured_input_tokens` runs for its own anchor. A
    # Step with no recorded decision at all (e.g. a Maintenance Step, which
    # never asks model.infer) contributes nothing to project from; reading it
    # as "no previous prompt" (rather than skipping to the last Step that
    # actually has one) would silently anchor on zero.
    # `prior_history_steps` is already ordered by Step index, so the walk
    # back stops at the latest Step that recorded one.
    for step in reversed(prior_steps):
        prompt = state.step_prompts.get(step.step_id)
        if prompt is not None:
            # Only the Code History target has a recorded size that is not
            # already the entering/leaving delta itself; a retained-turn
            # target's own growth is that delta, so no recorded figure is
            # read for it here.
            target_characters = (
                prompt.sizes.code_history_section_characters
                if mode.target is CompactionTarget.CODE_HISTORY
                else 0
            )
            return _PreviousPrompt(
                prompt_characters=prompt.sizes.provider_messages.characters,
                target_characters=target_characters,
            )
    return _NO_PREVIOUS_PROMPT


def _entering_and_leaving_turns(
    *,
    previous_retained: tuple[AgentGenerationTurn, ...],
    candidate_retained: tuple[AgentGenerationTurn, ...],
) -> tuple[tuple[AgentGenerationTurn, ...], tuple[AgentGenerationTurn, ...]]:
    """The turns present in ``candidate_retained`` but not
    ``previous_retained``, and the reverse -- a turn present in both sets
    appears in neither."""

    previous_indices = {turn.step_index for turn in previous_retained}
    candidate_indices = {turn.step_index for turn in candidate_retained}
    entering = tuple(
        turn for turn in candidate_retained if turn.step_index not in previous_indices
    )
    leaving = tuple(
        turn for turn in previous_retained if turn.step_index not in candidate_indices
    )
    return entering, leaving


def _rendered_characters(
    turns: tuple[AgentGenerationTurn, ...], *, replays_calls: bool
) -> int:
    return sum(
        len(render_generation_turn(turn, replays_calls=replays_calls)) for turn in turns
    )


__all__ = [
    "estimated_input_tokens_for_window",
    "fits_context_budget",
    "one_more_step_growth_tokens",
    "projected_target_text",
]
