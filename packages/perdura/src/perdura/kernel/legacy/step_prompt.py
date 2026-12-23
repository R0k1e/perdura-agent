"""The one reconstruction of a Step's recorded prompt.

Context current state keeps the turn tail and one static front per
`definition_digest`. There is no alternate full-snapshot body reader.

Every reader that needs raw prompt content goes through this module.
"""

from __future__ import annotations

import re

from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TranscriptPresentation,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    CurrentState,
    RetainedDefinitionSegment,
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.agent_prompt_turn_visibility import (
    cleared_before_anchor,
    newest_full_anchor_index,
)
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.step_prompt_record import (
    StepPromptRecord,
    recorded_state_for_prompt,
)
from perdura.kernel.execution.transcript_presentation import present_sections
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.legacy.steps import StepProjection
from perdura.kernel.run.transcript import run_generation_turns
from perdura.primitive.identities import RunId, StepId, StepSeq
from pydantic import BaseModel, ConfigDict


def assemble_recorded_prompt(
    step_id: StepId,
    state: ContextState,
) -> AgentPromptSnapshot | None:
    """Rebuild one Step's prompt from its current Context records.

    The definition
    blob, all prior tails, and this Step's record are composed.
    `None` when the definition digest cannot be resolved: never flatten
    Provider text as mailbox.
    """

    resolved = _state_prompt(step_id, state)
    if resolved is None:
        return None
    record, definition = resolved
    step = legacy_steps.find_step(state, step_id)
    retained_turns: tuple[AgentGenerationTurn, ...] = ()
    if step is not None:
        history = legacy_steps.conversation_lineage(state).code_history
        retained_turns = tuple(
            turn
            for prior_step in legacy_steps.prior_history_steps(
                state, before_seq=step.seq
            )
            for turn in (_history_turn(state, prior_step, history),)
            if turn is not None
        )
        if step.retained_turn_window is not None:
            retained_turns = step.retained_turn_window.retain(retained_turns)
        retained_turns = cleared_before_anchor(
            retained_turns, newest_full_anchor_index(retained_turns)
        )
        if retained_turns:
            floor = retained_turns[0]
            retained_turns = (
                floor.model_copy(update={"definition": definition}),
                *retained_turns[1:],
            )
    return _step_prompt(record, definition, step, retained_turns=retained_turns)


class RecordedHistoryStep(BaseModel):
    """One Step of a Task's history, with what its recorded prompt holds.

    `turn` is the turn a later Step of the Task retains for this Step, its
    definition unset, or None when later Steps retain none. `prompt` is this
    Step's prompt as Job state assembles it, with no retained turns, or None
    when Job state does not assemble it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    step: StepProjection
    turn: AgentGenerationTurn | None
    prompt: AgentPromptSnapshot | None


def recorded_run_history(
    run_id: RunId,
    state: ContextState,
) -> tuple[RecordedHistoryStep, ...]:
    """The conversation through one Run's newest Step, in the order prompts retain it.

    The Steps earlier Runs of the Context added come first, then this Run's
    and any it follows, in ascending number. For a Step of this Run, `assemble_recorded_prompt` returns
    `prompt` with the turns of the earlier entries of smaller index as its
    retained turns, the first of them carrying the front that Step names.
    """

    history = legacy_steps.conversation_lineage(state).code_history
    run = run_by_id(state, run_id)
    through = (
        StepSeq(0)
        if not run.step_ids
        else StepSeq(int(legacy_steps.step_by_id(state, run.step_ids[-1]).seq) + 1)
    )
    return tuple(
        RecordedHistoryStep(
            step=step,
            turn=_history_turn(state, step, history),
            prompt=_prompt_without_retained_turns(step, state),
        )
        for step in legacy_steps.prior_history_steps(state, before_seq=through)
    )


def _history_turn(
    state: ContextState,
    step: StepProjection,
    history: CodeHistoryState,
) -> AgentGenerationTurn | None:
    """The turn one Step leaves in its Task's history, or None when it leaves none."""

    turns = run_generation_turns(state, prior_steps=(step,), history=history)
    return turns[0] if turns else None


def _prompt_without_retained_turns(
    step: StepProjection,
    state: ContextState,
) -> AgentPromptSnapshot | None:
    resolved = _state_prompt(step.step_id, state)
    if resolved is None:
        return None
    record, definition = resolved
    return _step_prompt(record, definition, step, retained_turns=())


def _step_prompt(
    record: StepPromptRecord,
    definition: RetainedDefinitionSegment,
    step: StepProjection | None,
    *,
    retained_turns: tuple[AgentGenerationTurn, ...],
) -> AgentPromptSnapshot:
    """One Step's prompt from its record, its front and the turns it retains."""

    current_step_index = None if step is None else step.seq
    turn = record.turn
    state_segment = recorded_state_for_prompt(record)
    return AgentPromptSnapshot(
        contract_version=record.contract_version,
        static_prompt_content=definition.static_prompt_content,
        capability_instruction=definition.capability_instruction,
        capabilities=definition.capabilities,
        context_prefix=ContextPrefix(sections=definition.sections),
        current_state=_assembled_current_state(state_segment, current_step_index),
        retained_turns=retained_turns,
        definition_change_pending=False,
        current_mailbox_content=turn.mailbox_content,
        current_mailbox_media=turn.mailbox_media,
        current_mailbox_segments=turn.mailbox_segments,
        observations_content=turn.observations_content,
        observations_media=turn.observations_media,
        observation_segments=turn.observation_segments,
        observation_is_call_result=turn.observation_is_call_result,
        current_step_index=current_step_index,
        current_inbox_message_ids=record.inbox_message_ids,
        timezone_policy=record.timezone_policy,
        namespace_observation=(
            None if state_segment is None else state_segment.namespace_observation
        ),
        current_visible_messages=record.recorded_visible_messages,
        window_policy=(
            None
            if step is None or step.retained_turn_window is None
            else AgentPromptWindowPolicy.for_recorded_window(
                step.retained_turn_window,
                replay_retained_calls=record.replay_retained_calls,
                transcript_presentation=record.transcript_presentation,
            )
        ),
        dashboard_assembly=None,
    )


def _state_prompt(
    step_id: StepId,
    state: ContextState,
) -> tuple[StepPromptRecord, RetainedDefinitionSegment] | None:
    """This Step's record and the static front Job state resolves it to.

    `None` exactly when `assemble_recorded_prompt` cannot assemble the prompt
    from Job state: no record, no resolvable front, or an empty one.
    """

    record = legacy_steps.step_prompt(state, step_id)
    if record is None:
        return None
    definition = legacy_steps.prompt_definition(state, record.definition_digest)
    if definition is None or not definition.static_prompt_content:
        return None
    return record, definition


def state_assembles_prompt(step_id: StepId, state: ContextState) -> bool:
    """Whether Job state alone assembles this Step's recorded prompt.

    When it does, the prompt a reader resolves exists whatever the request
    Message retained, so a reader that asks only whether one exists needs no
    log read and no assembly.
    """

    return _state_prompt(step_id, state) is not None


def state_prompt_namespace(
    step_id: StepId,
    state: ContextState,
) -> AgentDataPlaneNamespaceObservation | None:
    """The namespace observation the state-assembled prompt of this Step carries.

    Exactly `assemble_recorded_prompt(step_id, state).namespace_observation`
    for a Step `state_assembles_prompt` answers for, read from its own record
    without assembling the retained window.
    """

    resolved = _state_prompt(step_id, state)
    if resolved is None:
        return None
    state_segment = resolved[0].turn.state_segment
    return None if state_segment is None else state_segment.namespace_observation


_STATE_SECTION_TITLES: dict[str, AgentDataPlaneSectionKind] = {
    "Instructions": AgentDataPlaneSectionKind.INSTRUCTIONS,
    "Functions": AgentDataPlaneSectionKind.FUNCTIONS,
    "Handles": AgentDataPlaneSectionKind.HANDLES,
    "Variables": AgentDataPlaneSectionKind.VARIABLES,
    "Memory Index": AgentDataPlaneSectionKind.MEMORY_INDEX,
    "Index": AgentDataPlaneSectionKind.INDEX,
}


def _assembled_current_state(
    state_segment: RetainedStateSegment | None,
    step_index: StepSeq | None,
) -> CurrentState | None:
    """Restore the sections this Step sent, not only the complete baseline.

    `RetainedStateSegment.sections` is always the full non-namespace STATE
    set. Dashboard `data_plane_sections` is `CurrentState.sections`, which
    for CHANGES is the rendered delta. Replaying the full set as `sections`
    would put Instructions and the whole Memory Index back on later Steps.
    """

    if state_segment is None:
        return None
    full_sections = state_segment.sections
    ordinary = (
        state_segment.transcript_presentation
        is TranscriptPresentation.ORDINARY_TRANSCRIPT
    )
    if ordinary:
        # Admitted stored sections are the boundary. Directory titles are not
        # a second catalog that can recreate Functions, Handles, Variables or
        # an index from rendered prose.
        admitted = present_sections(
            full_sections, TranscriptPresentation.ORDINARY_TRANSCRIPT
        )
        rendered_sections = (
            admitted
            if state_segment.form is StateSegmentForm.FULL
            else _sections_from_rendered_state(
                state_segment.rendered_text,
                admitted,
                directory_titles=False,
            )
        )
    elif state_segment.form is StateSegmentForm.FULL:
        rendered_sections = full_sections
    else:
        rendered_sections = _sections_from_rendered_state(
            state_segment.rendered_text,
            full_sections,
        )
    return CurrentState(
        sections=rendered_sections,
        step_index=step_index,
        form=state_segment.form,
        full_sections=full_sections,
    )


def _sections_from_rendered_state(
    rendered_text: str,
    full_sections: tuple[AgentDataPlaneSection, ...],
    *,
    directory_titles: bool = True,
) -> tuple[AgentDataPlaneSection, ...]:
    body = _state_segment_body(rendered_text)
    if not body:
        return ()
    by_title = {section.title: section for section in full_sections}
    if directory_titles:
        titles = tuple(dict.fromkeys((*_STATE_SECTION_TITLES, *by_title)))
    else:
        titles = tuple(by_title)
        if not titles:
            return ()
    splitter = "|".join(re.escape(title) for title in titles)
    chunks = re.split(rf"\n\n(?=\[(?:{splitter})\](?:\n|$))", body)
    parsed: list[AgentDataPlaneSection] = []
    for chunk in chunks:
        if not chunk.startswith("[") or "]" not in chunk:
            continue
        heading_end = chunk.find("]")
        title = chunk[1:heading_end]
        section_body = chunk[heading_end + 1 :]
        if section_body.startswith("\n"):
            section_body = section_body[1:]
        known = by_title.get(title)
        if known is None and not directory_titles:
            continue
        kind = (
            known.kind if known is not None else _STATE_SECTION_TITLES.get(title, title)
        )
        placement = known.placement if known is not None else SectionPlacement.STATE
        parsed.append(
            AgentDataPlaneSection(
                kind=kind,
                title=title,
                body=section_body,
                placement=placement,
            )
        )
    return tuple(parsed)


_STATE_SEGMENT_HEADING = re.compile(r"^\[State(?: Changes)? @ Step \d+\]$")


def _state_segment_body(rendered_text: str) -> str:
    """The section text under a projecting state heading.

    Ordinary Provider text has no `[State]` or `[State Changes]` heading.
    Treating its first paragraph as that heading would drop the first
    admitted section when a later reader reconstructs a CHANGES segment.
    """

    heading, separator, body = rendered_text.partition("\n\n")
    if _STATE_SEGMENT_HEADING.fullmatch(heading):
        return body if separator else ""
    return rendered_text


__all__ = [
    "RecordedHistoryStep",
    "assemble_recorded_prompt",
    "recorded_run_history",
    "state_assembles_prompt",
    "state_prompt_namespace",
]
