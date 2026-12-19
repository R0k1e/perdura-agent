"""Ordinary Provider text keeps required facts and withholds hidden state.

The checks drive `render_agent_prompt`. They compare an ordinary transcript
with the projecting presentation of the same facts, and they reload a segment
recorded before presentation existed.
"""

from __future__ import annotations

from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneHandleRecovery,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneNamespaceRecovery,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSkill,
    AgentDataPlaneVariable,
    AgentDefinition,
    AgentHandleRecoveryOutcome,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
    TranscriptPresentation,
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
from perdura.kernel.execution.agent_capability_block import render_static_prompt
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_segments import (
    FullStateReason,
    RetainedDefinitionSegment,
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.invocation_boundary import (
    InvocationBoundary,
    InvocationTrigger,
    InvocationTriggerKind,
)
from perdura.kernel.execution.step_prompt_record import (
    definition_segment_digest,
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

_LEDGER = "plugin-ledger-secret"
_NOTES = "notes-changes-secret"
_VARIABLE = "runtime-only-value"
_HISTORY = "history-index-secret"
_NORMATIVE = "normative-brief-kept"
_MAILBOX = "mailbox-payload-token"
_OUTPUT = "explicit-output-kept"
_OMITTED = "omitted_secret"
_REPLAYED = "from-rendered-text"
_REPLAYED_WRAPPER = "[State @ Step 99]"
_SKILL = "Read the diff first."
_OLD_GOAL = "Ship the draft"
_NEW_GOAL = "Ship the release"
_OLD_SURFACE = "draft_surface"
_NEW_SURFACE = "release_surface"
_OLD_MODEL = "provider/draft"
_NEW_MODEL = "provider/release"
_HANDLE_DETAIL = "session was replaced before its result was read"
_SOURCE_STEP = 41
_EXPECTED_STEP = 47
_STATE_WRAPPERS = ("[State @ Step", "[State Changes @ Step")


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    marker: str


def _run() -> RunRecord:
    run = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.runs[0]
    return run.model_copy(
        update={
            "driver": LlmDriverSpec(
                model_id="provider/model", description="Ordinary transcript"
            )
        }
    )


def _window(presentation: TranscriptPresentation) -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=0,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.UNBOUNDED,
        replay_retained_calls=False,
        transcript_presentation=presentation,
    )


def _capability(name: str) -> AgentCapability:
    return AgentCapability(kind="module", name=name, description="Callable surface.")


def _contribution(
    kind: str,
    title: str,
    body: str,
    placement: SectionPlacement,
) -> AgentDataPlaneContribution:
    return AgentDataPlaneContribution(
        kind=kind,
        title=title,
        owner=HOST_DATA_PLANE_OWNER,
        body=body,
        placement=placement,
    )


def _context(
    *,
    goal: str,
    capabilities: tuple[AgentCapability, ...],
    skills: tuple[AgentDataPlaneSkill, ...] = (),
) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",),
            capabilities=capabilities,
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id,
                instructions=goal,
            ),
            skills=skills,
            contributions=(
                _contribution(
                    "normative_brief",
                    "Normative Brief",
                    _NORMATIVE,
                    SectionPlacement.DEFINITION,
                ),
                _contribution(
                    "custom_ledger",
                    "Ledger",
                    _LEDGER,
                    SectionPlacement.STATE,
                ),
                _contribution(
                    "notes_changes",
                    "Notes Changes",
                    _NOTES,
                    SectionPlacement.STATE,
                ),
            ),
            code_history=_HISTORY,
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
                        component_id=RuntimeComponentId("test:ordinary"),
                    ),
                    authority=MessageAuthority.RUNTIME,
                    at="1970-01-01T00:00:01+00:00",
                ),
                data=_Payload(marker=_MAILBOX),
            ),
        ),
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            AgentDataPlaneVariable(
                public_path="held",
                value_type="str",
                bounded_value_excerpt=_VARIABLE,
                estimated_bytes=8,
            ),
        ),
        variable_memory_total_bytes=8,
    )


def _recovery() -> AgentDataPlaneNamespaceRecovery:
    return AgentDataPlaneNamespaceRecovery(
        expected_step_terminal_message_id="expected-terminal",
        source_step_terminal_message_id="source-terminal",
        expected_step_index=StepSeq(_EXPECTED_STEP),
        source_step_index=StepSeq(_SOURCE_STEP),
        omitted_names=(_OMITTED,),
        interrupted_step_unsaved=True,
        environment_replaced=True,
        handles=(
            AgentDataPlaneHandleRecovery(
                public_path="job",
                handle_type="ShellSession",
                outcome=AgentHandleRecoveryOutcome.DROPPED,
                detail=_HANDLE_DETAIL,
            ),
        ),
    )


def _render(
    context: AgentContext,
    step_index: int,
    prior_turns: tuple[AgentGenerationTurn, ...] = (),
    *,
    presentation: TranscriptPresentation,
    recovery: AgentDataPlaneNamespaceRecovery | None = None,
    invocation: InvocationBoundary | None = None,
) -> AgentPromptSnapshot:
    return render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(step_index),
        prior_turns=prior_turns,
        window_policy=_window(presentation),
        namespace=_namespace(),
        namespace_recovery=recovery,
        invocation=invocation,
    )


def _retained(snapshot: AgentPromptSnapshot) -> AgentGenerationTurn:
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


def _provider_text(snapshot: AgentPromptSnapshot) -> str:
    parts: list[str] = []
    for message in snapshot.provider_messages:
        if not isinstance(message.content, str):
            raise AssertionError(
                f"expected plain text provider content; got {message.content!r}"
            )
        parts.append(message.content)
    return "\n".join(parts)


def _kind(section: AgentDataPlaneSection) -> str:
    kind = section.kind
    if isinstance(kind, AgentDataPlaneSectionKind):
        return kind.value
    return kind


def _body(snapshot: AgentPromptSnapshot, kind: str) -> str:
    bodies = tuple(
        section.body
        for section in snapshot.data_plane_sections
        if _kind(section) == kind
    )
    assert len(bodies) == 1
    return bodies[0]


def _assert_no_state_wrapper(text: str) -> None:
    for wrapper in _STATE_WRAPPERS:
        assert wrapper not in text


def _opening(presentation: TranscriptPresentation) -> AgentPromptSnapshot:
    return _render(
        _context(goal=_OLD_GOAL, capabilities=(_capability(_OLD_SURFACE),)),
        0,
        presentation=presentation,
    )


def test_ordinary_withholds_custom_state_and_state_wrappers() -> None:
    """A plugin state kind and a `*_changes` kind stay out of ordinary text.

    The projecting request of the same facts still carries them, under the
    state heading. The normative definition contribution stays in both.
    """

    ordinary = _opening(TranscriptPresentation.ORDINARY_TRANSCRIPT)
    projecting = _opening(TranscriptPresentation.STATE_PROJECTING)
    ordinary_text = _provider_text(ordinary)
    projecting_text = _provider_text(projecting)

    assert ordinary.current_state is not None
    assert ordinary.current_state.form is StateSegmentForm.FULL
    assert _NORMATIVE in ordinary_text
    assert _NORMATIVE in projecting_text
    assert _OLD_GOAL in ordinary_text
    assert _MAILBOX in ordinary_text
    for hidden in (_LEDGER, _NOTES, _VARIABLE, _HISTORY):
        assert hidden in projecting_text
        assert hidden not in ordinary_text
    assert "[State @ Step" in projecting_text
    _assert_no_state_wrapper(ordinary_text)


def _changed_context() -> AgentContext:
    return _context(
        goal=_NEW_GOAL,
        capabilities=(_capability(_OLD_SURFACE), _capability(_NEW_SURFACE)),
        skills=(AgentDataPlaneSkill(name="release", content=_SKILL),),
    )


def _invocation() -> InvocationBoundary:
    return InvocationBoundary(
        trigger=InvocationTrigger(kind=InvocationTriggerKind.CALLER),
        model=_NEW_MODEL,
        previous_model=_OLD_MODEL,
    )


def _legacy_segment(segment: RetainedStateSegment) -> RetainedStateSegment:
    """A state segment as a record written before presentation existed."""

    payload = segment.model_dump(mode="json")
    payload.pop("transcript_presentation", None)
    payload["rendered_text"] = f"{_REPLAYED_WRAPPER}\n{_REPLAYED}"
    loaded = RetainedStateSegment.model_validate(payload)
    assert loaded.transcript_presentation is TranscriptPresentation.STATE_PROJECTING
    return loaded


def _legacy_definition(
    definition: RetainedDefinitionSegment,
) -> RetainedDefinitionSegment:
    """A definition segment as a record written before presentation existed."""

    payload = definition.model_dump(mode="json")
    payload.pop("transcript_presentation", None)
    loaded = RetainedDefinitionSegment.model_validate(payload)
    assert loaded.transcript_presentation is TranscriptPresentation.STATE_PROJECTING
    return loaded


def test_a_missing_presentation_stays_out_of_the_projecting_digest() -> None:
    """A projecting segment serializes as it did before the field existed."""

    opening = _opening(TranscriptPresentation.STATE_PROJECTING)
    definition = recorded_definition_segment(opening)
    state = recorded_state_segment(opening)
    assert state is not None
    dumped_definition = definition.model_dump(mode="json")
    dumped_state = state.model_dump(mode="json")
    assert "transcript_presentation" not in dumped_definition
    assert "transcript_presentation" not in dumped_state
    reloaded_definition = RetainedDefinitionSegment.model_validate(dumped_definition)
    reloaded_state = RetainedStateSegment.model_validate(dumped_state)
    assert (
        reloaded_definition.transcript_presentation
        is TranscriptPresentation.STATE_PROJECTING
    )
    assert (
        reloaded_state.transcript_presentation
        is TranscriptPresentation.STATE_PROJECTING
    )
    assert definition_segment_digest(reloaded_definition) == definition_segment_digest(
        definition
    )
    ordinary = definition.model_copy(
        update={"transcript_presentation": TranscriptPresentation.ORDINARY_TRANSCRIPT}
    )
    assert (
        ordinary.model_dump(mode="json")["transcript_presentation"]
        == TranscriptPresentation.ORDINARY_TRANSCRIPT.value
    )


def test_later_ordinary_step_keeps_current_facts_without_the_inventory() -> None:
    """A legacy projecting notice is withheld, and this Step's facts stay current.

    The missing presentation is state-projecting, so the ordinary request
    withholds that turn's recorded state text and replaces its front with the
    live definition. Goal, callable surface, model and Skill come from this
    Step's typed inputs. Recovery keeps the source and expected Steps and the
    handle effect. The omitted name stays on the projecting recovery. The
    following ordinary Step replays the ordinary notice it recorded and sends
    no state heading when nothing further changed.
    """

    opening = _opening(TranscriptPresentation.ORDINARY_TRANSCRIPT)
    retained = _retained(opening)
    assert retained.state is not None
    assert retained.definition is not None
    legacy_definition = _legacy_definition(retained.definition)
    floor = retained.model_copy(
        update={
            "observations_content": _OUTPUT,
            "state": _legacy_segment(retained.state),
            "definition": legacy_definition,
        }
    )
    changed_context = _changed_context()
    ordinary = _render(
        changed_context,
        1,
        (floor,),
        presentation=TranscriptPresentation.ORDINARY_TRANSCRIPT,
        recovery=_recovery(),
        invocation=_invocation(),
    )
    projecting = _render(
        changed_context,
        1,
        (floor,),
        presentation=TranscriptPresentation.STATE_PROJECTING,
        recovery=_recovery(),
        invocation=_invocation(),
    )
    ordinary_text = _provider_text(ordinary)
    projecting_text = _provider_text(projecting)
    ordinary_recovery = _body(ordinary, "namespace_recovery")
    projecting_recovery = _body(projecting, "namespace_recovery")
    live = render_static_prompt(
        changed_context.definition, data_plane=changed_context.data_plane
    )

    assert ordinary.current_state is not None
    assert ordinary.current_state.form is StateSegmentForm.FULL
    assert ordinary.current_state.full_reason is FullStateReason.INTERRUPTED_NAMESPACE
    assert ordinary.definition_change_pending is False
    assert ordinary.provider_messages[0].content == live
    assert projecting.provider_messages[0].content == (
        legacy_definition.static_prompt_content
    )
    for fact in (
        str(_SOURCE_STEP),
        str(_EXPECTED_STEP),
        _HANDLE_DETAIL,
    ):
        assert fact in ordinary_recovery
        assert fact in projecting_recovery
    assert _OMITTED not in ordinary_recovery
    assert _OMITTED in projecting_recovery
    quiet = _recovery().model_copy(update={"environment_replaced": False})
    settled = _recovery().model_copy(update={"interrupted_step_unsaved": False})
    assert ordinary_recovery != _body(
        _render(
            changed_context,
            1,
            (floor,),
            presentation=TranscriptPresentation.ORDINARY_TRANSCRIPT,
            recovery=quiet,
            invocation=_invocation(),
        ),
        "namespace_recovery",
    )
    assert ordinary_recovery != _body(
        _render(
            changed_context,
            1,
            (floor,),
            presentation=TranscriptPresentation.ORDINARY_TRANSCRIPT,
            recovery=settled,
            invocation=_invocation(),
        ),
        "namespace_recovery",
    )
    for fact in (
        _NEW_GOAL,
        _NEW_SURFACE,
        _OLD_MODEL,
        _NEW_MODEL,
        _SKILL,
        _OUTPUT,
        _MAILBOX,
        _NORMATIVE,
    ):
        assert fact in ordinary_text
    for hidden in (_OMITTED, _LEDGER, _NOTES, _VARIABLE, _HISTORY, _REPLAYED):
        assert hidden not in ordinary_text
    for disclosed in (
        _OMITTED,
        _LEDGER,
        _NOTES,
        _VARIABLE,
        _HISTORY,
        _REPLAYED,
        _REPLAYED_WRAPPER,
    ):
        assert disclosed in projecting_text
    _assert_no_state_wrapper(ordinary_text)

    follow = _render(
        changed_context,
        2,
        (floor, _retained(ordinary)),
        presentation=TranscriptPresentation.ORDINARY_TRANSCRIPT,
    )
    follow_text = _provider_text(follow)
    assert follow.current_state is not None
    assert follow.current_state.form is StateSegmentForm.CHANGES
    assert follow.current_state.sections == ()
    for fact in (
        _NEW_GOAL,
        _NEW_SURFACE,
        _SKILL,
        _OLD_MODEL,
        _NEW_MODEL,
        str(_SOURCE_STEP),
        str(_EXPECTED_STEP),
        _HANDLE_DETAIL,
        _OUTPUT,
    ):
        assert fact in follow_text
    for hidden in (_OMITTED, _LEDGER, _NOTES, _VARIABLE, _HISTORY, _REPLAYED):
        assert hidden not in follow_text
    _assert_no_state_wrapper(follow_text)


def test_an_ordinary_front_stays_frozen_while_typed_changes_stay_current() -> None:
    """A front recorded as ordinary stays frozen.

    Goal, callable surface, Skill and model changes are built from this Step's
    typed sections. The recorded state text of that ordinary turn is what the
    next request replays.
    """

    opening = _opening(TranscriptPresentation.ORDINARY_TRANSCRIPT)
    retained = _retained(opening)
    assert retained.definition is not None
    assert retained.state is not None
    assert (
        retained.definition.transcript_presentation
        is TranscriptPresentation.ORDINARY_TRANSCRIPT
    )
    floor = retained.model_copy(update={"observations_content": _OUTPUT})
    changed_context = _changed_context()
    ordinary = _render(
        changed_context,
        1,
        (floor,),
        presentation=TranscriptPresentation.ORDINARY_TRANSCRIPT,
        invocation=_invocation(),
    )
    text = _provider_text(ordinary)
    assert ordinary.provider_messages[0].content == (
        retained.definition.static_prompt_content
    )
    for fact in (
        _NEW_GOAL,
        _NEW_SURFACE,
        _SKILL,
        _OLD_MODEL,
        _NEW_MODEL,
        _OUTPUT,
        _MAILBOX,
        _NORMATIVE,
    ):
        assert fact in text
    for hidden in (_LEDGER, _NOTES, _VARIABLE, _HISTORY):
        assert hidden not in text
    _assert_no_state_wrapper(text)
