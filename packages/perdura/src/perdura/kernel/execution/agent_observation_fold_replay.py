"""Retained observation text is the text the Step recorded.

A recorded prompt re-renders its Provider messages on every read. The retained
turn contributes the observation body its Step recorded.
"""

from __future__ import annotations

from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_segments import AgentGenerationTurn
from perdura.primitive.identities import StepSeq


def retained_observations(
    turn: AgentGenerationTurn,
    *,
    contract_version: int,
    current_step_index: StepSeq | None,
) -> tuple[str, tuple[PromptContentSegment, ...], tuple[MediaRefBlock, ...]]:
    """The observation content, segments and media a retained turn renders."""

    del contract_version, current_step_index
    return (
        turn.observations_content,
        turn.observation_segments,
        turn.observations_media,
    )


__all__ = ["retained_observations"]
