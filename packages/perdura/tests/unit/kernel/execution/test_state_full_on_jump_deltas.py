"""STATE-DELTA-001: Full on jump/Step 0; whole-body Memory Index; pin deltas.

Pinned Context is identified by pin name. Each Memory Index section is
compared and restated whole.
"""

from __future__ import annotations

from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneVariable,
    SectionPlacement,
)
from perdura.kernel.execution.agent_prompt_segments import (
    FullStateReason,
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.agent_prompt_state_form import (
    build_current_state,
)
from perdura.primitive.identities import StepId, StepSeq


def _namespace(
    *,
    variables: tuple[AgentDataPlaneVariable, ...] = (),
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=variables,
        variable_memory_total_bytes=sum(
            variable.estimated_bytes for variable in variables
        ),
    )


def _memory_section(
    body: str, *, title: str = "Job Memory Index"
) -> AgentDataPlaneSection:
    return AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
        title=title,
        body=body,
        placement=SectionPlacement.STATE,
    )


def _previous(
    *,
    sections: tuple[AgentDataPlaneSection, ...],
    namespace: AgentDataPlaneNamespaceObservation | None = None,
) -> RetainedStateSegment:
    return RetainedStateSegment(
        rendered_text="[State @ Step 0]",
        namespace_observation=namespace if namespace is not None else _namespace(),
        sections=sections,
        form=StateSegmentForm.FULL,
    )


def _section_body(
    sections: tuple[AgentDataPlaneSection, ...], kind: AgentDataPlaneSectionKind
) -> str:
    matches = tuple(section for section in sections if section.kind is kind)
    assert len(matches) == 1
    return matches[0].body


_ALPHA = "* [Alpha](notes/alpha.md) - first insight"
_BETA = "* [Beta](notes/beta.md) - second insight"
_GAMMA = "* [Gamma](notes/gamma.md) - third insight"
_INDEX = f"{_ALPHA}\n{_BETA}"
_INDEX_WITH_GAMMA = f"{_ALPHA}\n{_BETA}\n{_GAMMA}"


def test_step_zero_is_full_and_carries_the_memory_index_as_recorded() -> None:
    """Step 0 (NO_ANCHOR) is FULL; the Index body is the recorded text."""

    concept_body_reserved_for_memory_read = (
        "the stored body of alpha that wiki.read returns"
    )
    state = build_current_state(
        step_index=StepSeq(0),
        sections=(_memory_section(_INDEX),),
        namespace=_namespace(),
        anchor_found=False,
        previous=None,
        full_required=None,
    )

    assert state.form is StateSegmentForm.FULL
    assert state.full_reason is FullStateReason.NO_ANCHOR
    memory = tuple(
        section
        for section in state.sections
        if section.kind is AgentDataPlaneSectionKind.MEMORY_INDEX
    )
    assert len(memory) == 1
    assert memory[0].placement is SectionPlacement.STATE
    assert memory[0].body == _INDEX
    assert concept_body_reserved_for_memory_read not in memory[0].body


def test_mid_cycle_a_changed_index_is_restated_whole() -> None:
    """A changed Memory Index section is emitted as the current body."""

    state = build_current_state(
        step_index=StepSeq(1),
        sections=(_memory_section(_INDEX_WITH_GAMMA),),
        namespace=_namespace(),
        anchor_found=True,
        previous=_previous(sections=(_memory_section(_INDEX),)),
        full_required=None,
    )

    assert state.form is StateSegmentForm.CHANGES
    assert state.full_reason is None
    assert (
        _section_body(state.sections, AgentDataPlaneSectionKind.MEMORY_INDEX)
        == _INDEX_WITH_GAMMA
    )


def test_mid_cycle_an_unchanged_index_is_omitted() -> None:
    state = build_current_state(
        step_index=StepSeq(1),
        sections=(_memory_section(_INDEX),),
        namespace=_namespace(),
        anchor_found=True,
        previous=_previous(sections=(_memory_section(_INDEX),)),
        full_required=None,
    )

    assert state.form is StateSegmentForm.CHANGES
    assert AgentDataPlaneSectionKind.MEMORY_INDEX not in {
        section.kind for section in state.sections
    }


def test_jump_without_anchor_restates_the_memory_index() -> None:
    """A jump that left no FULL turn (NO_ANCHOR) restates Index, not pins."""

    state = build_current_state(
        step_index=StepSeq(8),
        sections=(_memory_section(_INDEX),),
        namespace=_namespace(),
        anchor_found=False,
        previous=None,
        full_required=None,
    )

    assert state.form is StateSegmentForm.FULL
    assert state.full_reason is FullStateReason.NO_ANCHOR
    assert (
        _section_body(state.sections, AgentDataPlaneSectionKind.MEMORY_INDEX) == _INDEX
    )


def test_namespace_row_diffs_are_kept_beside_a_restated_index() -> None:
    previous_variable = AgentDataPlaneVariable(
        public_path="counter",
        value_type="int",
        bounded_value_excerpt="0",
        estimated_bytes=8,
        last_changed_step_id=StepId("step-0"),
    )
    current_variable = previous_variable.model_copy(
        update={
            "bounded_value_excerpt": "1",
            "last_changed_step_id": StepId("step-1"),
        }
    )
    state = build_current_state(
        step_index=StepSeq(1),
        sections=(_memory_section(_INDEX_WITH_GAMMA),),
        namespace=_namespace(variables=(current_variable,)),
        anchor_found=True,
        previous=_previous(
            sections=(_memory_section(_INDEX),),
            namespace=_namespace(variables=(previous_variable,)),
        ),
        full_required=None,
    )

    assert state.form is StateSegmentForm.CHANGES
    kinds = tuple(section.kind for section in state.sections)
    assert AgentDataPlaneSectionKind.VARIABLES in kinds
    assert AgentDataPlaneSectionKind.MEMORY_INDEX in kinds
    variables_body = _section_body(state.sections, AgentDataPlaneSectionKind.VARIABLES)
    assert "counter: int = 1" in variables_body
    assert (
        _section_body(state.sections, AgentDataPlaneSectionKind.MEMORY_INDEX)
        == _INDEX_WITH_GAMMA
    )
