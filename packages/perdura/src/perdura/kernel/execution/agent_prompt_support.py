"""Shared validation and canonical rendering helpers for agent prompts."""

from __future__ import annotations

from typing import Protocol

from perdura.primitive.identities import StepSeq


class IndexedGenerationTurn(Protocol):
    @property
    def step_index(self) -> StepSeq: ...


def validate_prior_turns(
    *,
    prior_turns: tuple[IndexedGenerationTurn, ...],
    current: StepSeq,
) -> None:
    indexes = tuple(int(turn.step_index) for turn in prior_turns)
    if indexes != tuple(sorted(set(indexes))):
        raise ValueError(
            "render_agent_prompt.prior_turns: StepSeq values must be strictly "
            f"ordered and unique; indexes={indexes!r}"
        )
    if indexes and indexes[-1] >= int(current):
        raise ValueError(
            "render_agent_prompt.prior_turns: each retained Step precedes current; "
            f"prior={indexes[-1]} current={int(current)}"
        )


__all__ = ["validate_prior_turns"]
