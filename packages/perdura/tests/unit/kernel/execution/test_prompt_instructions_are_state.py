"""Instructions are the first state section, not part of the frozen front.

Covers the specification `instructions-follow-code-history/instructions-are-state`
against the public prompt-rendering boundary: what an activation, a withdrawal, a
jump and an Agent refresh do to the definition segment, the system message and the
state segment of the Steps that follow.
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSkill,
    AgentDataPlaneVariable,
    AgentDefinition,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
    data_plane_sections_at,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.data_plane import HOST_DATA_PLANE_OWNER
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_instruction_entries import ACTIVATED_MARKER
from perdura.kernel.execution.agent_prompt_segments import (
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
    recorded_state_segment,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict

_AGENTS_SOURCE = "context:AGENTS.md"
_AGENTS_TEXT = "Always answer in French."
_REVIEW = AgentDataPlaneSkill(
    name="review",
    content="# Review\n\nRead the diff first.\n\n# Checklist\n\n- tests pass",
)
_REVIEW_ENTRY = f"# skill: review\n{_REVIEW.content}"
_WRITER = AgentDataPlaneSkill(name="writer", content="Write in short sentences.")
_WIDE_WINDOW = AgentPromptWindowPolicy(
    observation_window=32,
    code_context_keep_steps=0,
    retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
    replay_retained_calls=False,
)


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


def _run() -> RunRecord:
    run = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.runs[0]
    return run.model_copy(
        update={
            "driver": LlmDriverSpec(
                model_id="provider/model", description="Instructions run"
            )
        }
    )


def _namespace(*, excerpt: str = "1") -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt=excerpt,
                estimated_bytes=8,
            ),
        ),
        variable_memory_total_bytes=8,
    )


def _context(
    *,
    skills: tuple[AgentDataPlaneSkill, ...] = (),
    agents_text: str | None = _AGENTS_TEXT,
    pinned: bool = True,
    capabilities: tuple[AgentCapability, ...] = (),
) -> AgentContext:
    contributions = (
        ()
        if agents_text is None
        else (
            AgentDataPlaneContribution(
                kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
                title="Instructions",
                owner=HOST_DATA_PLANE_OWNER,
                body=agents_text,
                source=_AGENTS_SOURCE,
                scope="context",
            ),
        )
    )
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",),
            capabilities=capabilities,
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions="Goal"
            ),
            skills=skills,
            contributions=contributions,
            code_history="# Step 0",
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId("m"),
                    name=MESSAGE_POSTED,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:instructions"),
                    ),
                    authority=MessageAuthority.RUNTIME,
                    at="1970-01-01T00:00:01+00:00",
                ),
                data=_Payload(text="current fact"),
            ),
        ),
    )


def _render(
    context: AgentContext,
    step_index: int,
    prior_turns: tuple[AgentGenerationTurn, ...] = (),
    *,
    full_required: FullStateReason | None = None,
    excerpt: str = "1",
) -> AgentPromptSnapshot:
    return render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(step_index),
        prior_turns=prior_turns,
        window_policy=_WIDE_WINDOW,
        namespace=_namespace(excerpt=excerpt),
        full_required=full_required,
    )


def _retained(snapshot: AgentPromptSnapshot) -> AgentGenerationTurn:
    """Retain the exact state and definition projections the Step records."""
    step_index = snapshot.current_step_index
    assert step_index is not None
    step_id = StepId(f"step-{int(step_index)}")
    record = derive_step_prompt_record(snapshot, step_id=step_id)
    return AgentGenerationTurn(
        step_id=step_id,
        step_index=step_index,
        mailbox_content=record.turn.mailbox_content,
        completion=None,
        state=recorded_state_segment(snapshot),
        definition=recorded_definition_segment(snapshot),
    )


def _text(snapshot: AgentPromptSnapshot) -> str:
    return "\n".join(
        message.content
        for message in snapshot.provider_messages
        if isinstance(message.content, str)
    )


def _state_kinds(snapshot: AgentPromptSnapshot) -> tuple[str, ...]:
    state = snapshot.current_state
    assert state is not None
    return tuple(
        section.kind.value
        if isinstance(section.kind, AgentDataPlaneSectionKind)
        else section.kind
        for section in state.sections
    )


def _instructions_body(snapshot: AgentPromptSnapshot) -> str | None:
    state = snapshot.current_state
    assert state is not None
    bodies = tuple(
        section.body
        for section in state.sections
        if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
    )
    assert len(bodies) <= 1
    return bodies[0] if bodies else None


def test_step_zero_states_instructions_first_and_the_front_holds_me_and_code_history() -> (
    None
):
    """INSTRUCTIONS-ARE-FULL-ON-STEP-ZERO: a Run with an AGENTS.md entry and a
    Skill already active opens with both entries under Instructions; the
    definition segment holds no Instructions."""

    snapshot = _render(_context(skills=(_WRITER,)), 0)
    state = snapshot.current_state
    assert state is not None

    assert state.form is StateSegmentForm.FULL
    assert _state_kinds(snapshot)[0] == "instructions"
    assert _instructions_body(snapshot) == (
        f"# {_AGENTS_SOURCE}\n{_AGENTS_TEXT}\n\n# skill: writer\n{_WRITER.content}"
    )
    assert snapshot.context_prefix is not None
    assert tuple(section.title for section in snapshot.context_prefix.sections) == (
        "Me",
        "Code History",
    )
    assert all(
        section.placement is SectionPlacement.STATE
        for section in state.sections
        if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
    )


def test_a_skill_activated_mid_cycle_is_an_added_entry_on_the_next_step() -> None:
    """AN-ACTIVATED-SKILL-APPEARS-IN-THE-NEXT-STEP: the entry is in Step 13's
    state segment, the front is not rewritten for it, and no notice is posted
    for it."""

    step_12 = _render(_context(), 12)
    step_13 = _render(_context(skills=(_REVIEW,)), 13, (_retained(step_12),))
    state = step_13.current_state
    assert state is not None

    assert state.form is StateSegmentForm.CHANGES
    assert _instructions_body(step_13) == (
        f"# skill: review{ACTIVATED_MARKER}\n{_REVIEW.content}"
    )
    assert step_13.static_prompt_content == step_12.static_prompt_content
    assert step_13.context_prefix == step_12.context_prefix
    assert step_13.definition_change_pending is False


def test_the_entry_stays_verbatim_in_its_retained_turn_and_is_repeated_nowhere() -> (
    None
):
    """Step 14 and later Steps add nothing for an entry that has not changed,
    and Step 13's turn keeps the body exactly as it was sent."""

    activated = _context(skills=(_REVIEW,))
    step_12 = _render(_context(), 12)
    step_13 = _render(activated, 13, (_retained(step_12),))
    step_14 = _render(activated, 14, (_retained(step_12), _retained(step_13)))
    step_15 = _render(
        activated, 15, (_retained(step_12), _retained(step_13), _retained(step_14))
    )

    assert _instructions_body(step_14) is None
    assert _instructions_body(step_15) is None
    assert _text(step_15).count(_REVIEW.content) == 1
    assert (
        step_15.provider_messages[: len(step_14.provider_messages) - 1]
        == (step_14.provider_messages[:-1])
    )


def test_a_jump_folds_the_entry_into_the_full_instructions_once() -> None:
    """A-JUMP-FOLDS-THE-ENTRY-INTO-FULL-INSTRUCTIONS: the Step after the
    activation is the jump, so no Changes row ever carried the entry; the
    rebuilt front holds Me and Code History alone."""

    step_19 = _render(_context(), 19)
    jump = _render(_context(skills=(_REVIEW,)), 20)
    state = jump.current_state
    assert state is not None

    assert step_19.current_state is not None
    assert state.form is StateSegmentForm.FULL
    assert _instructions_body(jump) == (
        f"# {_AGENTS_SOURCE}\n{_AGENTS_TEXT}\n\n{_REVIEW_ENTRY}"
    )
    assert _text(jump).count(_REVIEW.content) == 1
    assert jump.definition_change_pending is False
    assert jump.context_prefix is not None
    assert all(
        section.kind is not AgentDataPlaneSectionKind.INSTRUCTIONS
        for section in jump.context_prefix.sections
    )


def test_a_deactivated_skill_is_a_removed_entry() -> None:
    """A-DEACTIVATED-SKILL-IS-A-REMOVED-ENTRY: the row names the Skill and marks
    it removed; a Skill body holding its own headings is one entry, not several."""

    step_12 = _render(_context(skills=(_REVIEW,)), 12)
    step_13 = _render(_context(), 13, (_retained(step_12),))

    assert _instructions_body(step_13) == "# skill: review  # removed"


def test_an_unchanged_entry_holding_headings_produces_no_row() -> None:
    step_12 = _render(_context(skills=(_REVIEW, _WRITER)), 12)
    step_13 = _render(_context(skills=(_REVIEW, _WRITER)), 13, (_retained(step_12),))

    assert _instructions_body(step_13) is None
    assert step_13.current_state is not None
    assert step_13.current_state.form is StateSegmentForm.CHANGES


def test_a_changed_declared_entry_is_rendered_again_in_full() -> None:
    step_12 = _render(_context(), 12)
    step_13 = _render(
        _context(agents_text="Always answer in German."), 13, (_retained(step_12),)
    )

    assert _instructions_body(step_13) == (
        f"# {_AGENTS_SOURCE}\nAlways answer in German."
    )


@pytest.mark.parametrize("remove", [False, True])
def test_native_context_and_run_files_keep_independent_instruction_identity(
    remove: bool,
) -> None:
    context_entry = AgentDataPlaneContribution(
        kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
        title="Instructions",
        owner=HOST_DATA_PLANE_OWNER,
        source="context:AGENTS.md",
        scope="context",
        body="Keep this context guidance.\n\n# Internal context heading\nContext details.",
    )
    run_entry = AgentDataPlaneContribution(
        kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
        title="Instructions",
        owner=HOST_DATA_PLANE_OWNER,
        source="run:NOTES.md",
        scope="run",
        body="Original run guidance.\n\n# Internal run heading\nRun details.",
    )
    before = _context().model_copy(
        update={
            "data_plane": _context().data_plane.model_copy(
                update={"contributions": (context_entry, run_entry)}
            )
        }
    )
    after_entries = (
        (context_entry,)
        if remove
        else (
            context_entry,
            run_entry.model_copy(
                update={
                    "body": "Changed run guidance.\n\n# Internal run heading\nNew details."
                }
            ),
        )
    )
    after = before.model_copy(
        update={
            "data_plane": before.data_plane.model_copy(
                update={"contributions": after_entries}
            )
        }
    )
    anchor = _render(before, 12)
    changed = _render(after, 13, (_retained(anchor),))
    expected = (
        "# run:NOTES.md  # removed"
        if remove
        else "# run:NOTES.md\nChanged run guidance.\n\n# Internal run heading\nNew details."
    )
    assert _instructions_body(changed) == expected
    unchanged = _render(after, 14, (_retained(anchor), _retained(changed)))
    assert _instructions_body(unchanged) is None


def test_a_withdrawn_declared_entry_is_a_removed_entry() -> None:
    step_12 = _render(_context(), 12)
    step_13 = _render(_context(agents_text=None), 13, (_retained(step_12),))

    assert _instructions_body(step_13) == f"# {_AGENTS_SOURCE}  # removed"


def test_the_first_entry_after_none_is_an_added_entry() -> None:
    step_12 = _render(_context(agents_text=None), 12)
    step_13 = _render(
        _context(skills=(_WRITER,), agents_text=None), 13, (_retained(step_12),)
    )

    assert _instructions_body(step_13) == (
        f"# skill: {_WRITER.name}{ACTIVATED_MARKER}\n{_WRITER.content}"
    )


def test_changes_lead_with_instructions_and_do_not_render_pinned_context() -> None:
    """Instructions is the first state section of a Changes segment too, so an
    activation is met before the other changes of the Step."""

    step_12 = _render(_context(pinned=False), 12)
    step_13 = _render(_context(skills=(_WRITER,)), 13, (_retained(step_12),))

    assert _state_kinds(step_13)[0] == "instructions"
    without_pinned = _render(
        _context(skills=(_WRITER,), pinned=False), 13, (_retained(step_12),)
    )
    assert step_13.current_state == without_pinned.current_state


def test_changes_lead_with_instructions_ahead_of_the_namespace_rows() -> None:
    step_12 = _render(_context(), 12)
    step_13 = _render(
        _context(skills=(_WRITER,)), 13, (_retained(step_12),), excerpt="2"
    )

    kinds = _state_kinds(step_13)
    assert kinds[0] == "instructions"
    assert kinds.index("instructions") < kinds.index("variables")


def test_an_instructions_only_change_posts_no_pending_notice_but_a_capability_does() -> (
    None
):
    """PENDING-NOTICE-IS-FOR-CAPABILITIES-AND-ME: the same comparison that stays
    silent for an added Skill still fires when the Capabilities block differs."""

    step_12 = _render(_context(), 12)
    only_instructions = _render(_context(skills=(_REVIEW,)), 13, (_retained(step_12),))
    capability_changed = _render(
        _context(
            capabilities=(
                AgentCapability(
                    kind="module", name="new_plugin", description="Freshly activated."
                ),
            )
        ),
        13,
        (_retained(step_12),),
    )

    assert only_instructions.definition_change_pending is False
    assert capability_changed.definition_change_pending is True


def test_the_routing_prefix_is_independent_of_instructions() -> None:
    """Two Runs that differ only in Instructions share the leading text the
    routing cache key hashes."""

    plain = _render(_context(agents_text=None), 0)
    instructed = _render(_context(skills=(_REVIEW,)), 0)

    plain_prefix = agent_prompt_cache_prefix(plain)
    instructed_prefix = agent_prompt_cache_prefix(instructed)
    assert plain_prefix is not None
    assert instructed_prefix is not None

    assert data_plane_sections_at(
        plain.data_plane_sections, SectionPlacement.DEFINITION
    ) == data_plane_sections_at(
        instructed.data_plane_sections, SectionPlacement.DEFINITION
    )
    assert plain_prefix.directive.fingerprint == instructed_prefix.directive.fingerprint
