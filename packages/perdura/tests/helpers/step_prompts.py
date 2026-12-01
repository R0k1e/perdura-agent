"""Put a Step's recorded prompt where the runtime puts it.

A fixture that hands a reader a recorded decision has to record the same two
things the real commit records: the compact operation, and the closed
`job.step_prompt` projection the reducer wrote beside it. This helper derives
the second one with the production derivation, so a fixture can never carry a
record shape the producer would not have written.
"""

from __future__ import annotations

from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.prompt_definition_state import (
    PromptDefinitionRecord,
    PromptDefinitionState,
)
from perdura.kernel.execution.step_prompt_record import (
    definition_segment_digest,
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.primitive.identities import StepId


def recorded_step_prompt(
    state: ContextState,
    *,
    step_id: StepId,
    snapshot: AgentPromptSnapshot,
) -> ContextState:
    """The state a Step's committed decision leaves behind, prompt included."""

    definition = recorded_definition_segment(snapshot)
    digest = definition_segment_digest(definition)
    definitions = state.prompt_definitions.records
    if state.prompt_definitions.get(digest) is None:
        definitions += (
            PromptDefinitionRecord(
                digest=digest, segment=definition.model_dump(mode="json")
            ),
        )
    return state.model_copy(
        update={
            "step_prompts": state.step_prompts.recorded(
                derive_step_prompt_record(snapshot, step_id=step_id)
            ),
            "prompt_definitions": PromptDefinitionState(records=definitions),
        }
    )


def step_prompt_state(
    *recorded: tuple[StepId, AgentPromptSnapshot],
) -> StepPromptState:
    """One `job.step_prompt` slice holding exactly these Steps' prompts."""

    return StepPromptState(
        records=tuple(
            derive_step_prompt_record(snapshot, step_id=step_id)
            for step_id, snapshot in recorded
        )
    )


__all__ = ["recorded_step_prompt", "step_prompt_state"]
