"""Reads of the retired Steps a Context's state keeps.

A Step was one turn of a retired Run. No Host runs Steps any more; these reads
answer for the Steps a store recorded before native execution, and for the
recovery that closes a Step a Host left open.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

# The decoded Step records, named here for readers outside the retired Run
# package; only kernel/legacy and that package import their modules.
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.step_prompt_record import StepPromptRecord
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.run.projections import StepProjection, StepProjectionFacts

if TYPE_CHECKING:
    from perdura.kernel.context.conversation_lineage import ConversationLineage
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.execution.agent_prompt_segments import (
        RetainedDefinitionSegment,
    )
    from perdura.kernel.run.maintenance_round import MaintainedContextHistory
    from perdura.kernel.run.progress_history import StepProgressHistory
    from perdura.primitive.identities import RunId, StepId, StepSeq


def retained_steps(state: ContextState) -> tuple[StepProjection, ...]:
    """Every Step the state holds, in conversation order."""

    return state.steps


def current_steps(state: ContextState) -> tuple[StepProjection, ...]:
    """The Steps current state keeps when its Step history is not loaded."""

    return state.current_steps


def latest_current_step(state: ContextState) -> StepProjection | None:
    """The newest Step current state keeps, if any."""

    steps = state.current_steps
    return steps[-1] if steps else None


def find_step(state: ContextState, step_id: StepId) -> StepProjection | None:
    return state.find_step(step_id)


def step_by_id(state: ContextState, step_id: StepId) -> StepProjection:
    return state.step(step_id)


def steps_of(state: ContextState, run_id: RunId) -> tuple[StepProjection, ...]:
    """The Steps one Run executed, in order."""

    return state.steps_of(run_id)


def prior_history_steps(
    state: ContextState,
    *,
    before_seq: StepSeq,
    at_or_above: StepSeq | None = None,
) -> tuple[StepProjection, ...]:
    """The conversation's Steps numbered from `at_or_above` up to `before_seq`."""

    return state.prior_history_steps(before_seq=before_seq, at_or_above=at_or_above)


def next_step_seq(state: ContextState) -> StepSeq:
    """The number the conversation's next Step would have had."""

    return state.next_step_seq()


def active_step_ids(state: ContextState) -> frozenset[StepId]:
    """The Steps that have not ended: at most one."""

    return state.active_step_ids()


def has_active_step(state: ContextState) -> bool:
    return state.has_active_step()


def active_step(state: ContextState, run_id: RunId) -> StepProjection | None:
    """The Step of this Run that has not ended, if any."""

    return state.active_step(run_id)


def step_progress_history(state: ContextState) -> StepProgressHistory:
    return state.step_progress_history()


def step_prompt(state: ContextState, step_id: StepId) -> StepPromptRecord | None:
    """The prompt one Step recorded, or None when it recorded none."""

    return state.step_prompts.get(step_id)


def step_prompts(state: ContextState) -> StepPromptState:
    """Every recorded Step prompt, in the order the Steps committed them."""

    return state.step_prompts


def prompt_definitions(state: ContextState) -> PromptDefinitionState:
    """Every recorded prompt front, once per definition digest."""

    return state.prompt_definitions


def prompt_definition(
    state: ContextState, digest: str
) -> RetainedDefinitionSegment | None:
    """The prompt front a Step prompt names by its digest."""

    return state.prompt_definitions.get(digest)


def conversation_lineage(state: ContextState) -> ConversationLineage:
    """The lineage the Context's Steps extended, with its code history."""

    return state.conversation


def maintained_history(state: ContextState) -> MaintainedContextHistory | None:
    """The maintenance summary a retired maintenance Step left, if any."""

    return state.maintained_history


__all__ = [
    "PromptDefinitionState",
    "StepProjection",
    "StepProjectionFacts",
    "StepPromptRecord",
    "StepPromptState",
    "active_step",
    "active_step_ids",
    "conversation_lineage",
    "current_steps",
    "find_step",
    "has_active_step",
    "latest_current_step",
    "maintained_history",
    "next_step_seq",
    "prior_history_steps",
    "prompt_definition",
    "prompt_definitions",
    "retained_steps",
    "step_by_id",
    "step_progress_history",
    "step_prompt",
    "step_prompts",
    "steps_of",
]
