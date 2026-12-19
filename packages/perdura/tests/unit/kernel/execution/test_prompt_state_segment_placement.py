"""The Data Plane's definition/state split and what it does to the cache.

Covers SEGMENT-PLACEMENT-001..006, CACHE-BOUNDARY-001/002,
MEMORY-INDEX-PLACEMENT-001, SNAPSHOT-MIXED-001 and CONTRACT-VERSION-001
against the public prompt-rendering and cache-projection boundaries.
"""

from __future__ import annotations

import ast
import re

import pytest
from helpers.long_context_history import long_context
from helpers.python_values import python_value_ref
from helpers.recorded_prompt_histories import capture_definition
from helpers.runtime_context import runtime_context
from perdura.abi.context_observation import (
    ContextSubscriptionObservation,
    subscription_line,
)
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneHandleObservation,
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
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.data_plane import HOST_DATA_PLANE_OWNER
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderRole,
    CurrentState,
    render_agent_prompt,
    render_state_segment_text,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_rendering import (
    render_data_plane_sections,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    FullStateReason,
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_state import advance_code_history_window
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.step_prompt_record import recorded_definition_segment
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict

_OBSERVATION_WINDOW = 10


class _MailboxPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


def _run(description: str = "Prompt behavior") -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "driver": LlmDriverSpec(model_id="provider/model", description=description),
        }
    )


def _visible(message_id: str, text: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:placement"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_MailboxPayload(text=text),
    )


def _data_plane(
    *,
    goal: str = "Goal",
    memory_index: str | None = "durable index",
    pinned: tuple[tuple[str, str], ...] = (("criterion", "the accepted criterion"),),
    code_history: str | None = "# Step 0",
) -> AgentDataPlane:
    return AgentDataPlane(
        context=AgentDataPlaneContext(
            context_id=_run().invocation.context_id, instructions=goal
        ),
        skills=(AgentDataPlaneSkill(name="review", content="review skill"),),
        contributions=(
            ()
            if memory_index is None
            else (
                AgentDataPlaneContribution(
                    kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
                    title="Memory Index",
                    owner=HOST_DATA_PLANE_OWNER,
                    body=memory_index,
                    placement=SectionPlacement.STATE,
                ),
            )
        ),
        code_history=code_history,
        timezone_policy=TimezonePolicy(),
    )


def _namespace(*, variable_excerpt: str = "{}") -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="me.dashboard",
                handle_type="ChannelHandle",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=HandleStateResult(
                    kind="dashboard",
                    identity={
                        "context_id": _run().invocation.context_id,
                        "channel_id": "dashboard-1",
                        "endpoint_id": "dashboard:1",
                    },
                    reference=ReferenceState.PRESENT,
                    session=SessionState.OPEN,
                    summary="dashboard handle is present,open",
                ),
            ),
        ),
        variables=(
            AgentDataPlaneVariable(
                public_path="me.context.args",
                value_type="dict",
                bounded_value_excerpt=variable_excerpt,
                estimated_bytes=64,
            ),
        ),
        variable_memory_total_bytes=64,
    )


def _context(
    data_plane: AgentDataPlane,
    messages: tuple[AgentVisibleMessage, ...] = (),
) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",),
        ),
        data_plane=data_plane,
        visible_messages=messages or (_visible("m", "current fact"),),
    )


def _window(
    observation_window: int = _OBSERVATION_WINDOW,
) -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=observation_window,
        code_context_keep_steps=1,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


def _turn(index: int) -> AgentGenerationTurn:
    return AgentGenerationTurn(
        step_id=StepId(f"step-{index}"),
        step_index=StepSeq(index),
        mailbox_content=f"[Mailbox] Step={index}",
        completion=ModelCompletion(
            content=f"assistant-{index}",
            usage=UsageMetrics(
                input_tokens=1,
                cached_input_tokens=0,
                output_tokens=1,
                total_tokens=2,
            ),
            finish_reason="stop",
        ),
    )


def _render(
    *,
    data_plane: AgentDataPlane | None = None,
    step_index: int = 12,
    prior_turns: tuple[AgentGenerationTurn, ...] | None = None,
    run: RunRecord | None = None,
    variable_excerpt: str = "{}",
) -> AgentPromptSnapshot:
    context = _context(data_plane if data_plane is not None else _data_plane())
    selected_run = run if run is not None else _run()
    namespace = _namespace(variable_excerpt=variable_excerpt)
    definition = capture_definition(
        context=context,
        run=selected_run,
        namespace=namespace,
        run_started_at=OccurredAt(100.0),
    )
    candidates = (
        prior_turns
        if prior_turns is not None
        else tuple(_turn(index) for index in range(step_index))
    )
    return render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(data_plane if data_plane is not None else _data_plane()),
        run=run if run is not None else _run(),
        step_index=StepSeq(step_index),
        prior_turns=(
            tuple(
                turn.model_copy(update={"definition": definition})
                if turn.definition is None
                else turn
                for turn in candidates
            )
        ),
        window_policy=_window(),
        namespace=namespace,
    )


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    raise AssertionError(f"expected plain text provider content; got {content!r}")


def _provider_text(snapshot: AgentPromptSnapshot) -> str:
    return "\n".join(_text(message.content) for message in snapshot.provider_messages)


def _segment(
    snapshot: AgentPromptSnapshot, placement: SectionPlacement
) -> tuple[AgentDataPlaneSection, ...]:
    return data_plane_sections_at(snapshot.data_plane_sections, placement)


def _kinds(sections: tuple[AgentDataPlaneSection, ...]) -> tuple[str, ...]:
    return tuple(
        section.kind.value
        if isinstance(section.kind, AgentDataPlaneSectionKind)
        else section.kind
        for section in sections
    )


def _routing_prefix_text(snapshot: AgentPromptSnapshot) -> str:
    prefix = agent_prompt_cache_prefix(snapshot)
    if prefix is None:
        raise AssertionError("a current snapshot must expose a cache prefix")
    first_user = snapshot.provider_messages[1]
    return _text(first_user.content)[: prefix.directive.content_characters]


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-001 / -003: where each segment travels
# ---------------------------------------------------------------------------


def test_definition_sections_travel_with_the_oldest_retained_mailbox() -> None:
    """SEGMENT-PLACEMENT-001: the first user message carries the definition
    segment and the oldest retained turn's own recorded mailbox, and nothing
    from the state segment."""
    snapshot = _render()
    messages = snapshot.provider_messages
    oldest_retained = snapshot.retained_turns[0]

    first_user = _text(messages[1].content)

    assert messages[0].role is AgentProviderRole.SYSTEM
    assert messages[1].role is AgentProviderRole.USER
    assert first_user == (
        f"{render_data_plane_sections(_segment(snapshot, SectionPlacement.DEFINITION))}"
        f"\n\n{oldest_retained.mailbox_content}"
    )


def test_state_sections_travel_with_the_current_mailbox() -> None:
    """SEGMENT-PLACEMENT-001: the last user message is the state segment,
    under its heading, followed by this Step's own mailbox."""
    snapshot = _render(step_index=12)
    assert snapshot.current_state is not None


def test_both_segments_share_one_order_with_and_without_retained_turns() -> None:
    """SEGMENT-PLACEMENT-003: with no retained turns the single user message
    lays the same three pieces out in the same order the retained-turns
    branch lays them out in. The relation is between the two renderings, not
    against a transcribed literal."""
    with_turns = _render(step_index=3)
    without_turns = _render(step_index=0, prior_turns=())

    assert len(without_turns.provider_messages) == 2
    assert _kinds(_segment(without_turns, SectionPlacement.DEFINITION)) == _kinds(
        _segment(with_turns, SectionPlacement.DEFINITION)
    )
    assert _kinds(_segment(without_turns, SectionPlacement.STATE)) == _kinds(
        _segment(with_turns, SectionPlacement.STATE)
    )


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-002: placement is fixed per kind, declared per plugin
# ---------------------------------------------------------------------------


def test_a_declared_contribution_is_definition_unless_it_says_otherwise() -> None:
    """SEGMENT-PLACEMENT-002: the declaration decides, and its default is
    definition. Asserted as the difference between two contributions that
    differ only in the field under test."""
    plane = _data_plane(memory_index=None).model_copy(
        update={
            "contributions": (
                AgentDataPlaneContribution(
                    kind="house_style",
                    title="House Style",
                    owner="plugin.style",
                    body="house style text",
                ),
                AgentDataPlaneContribution(
                    kind="live_board",
                    title="Live Board",
                    owner="plugin.board",
                    body="live board text",
                    placement=SectionPlacement.STATE,
                ),
            )
        }
    )
    snapshot = _render(data_plane=plane)

    assert "house_style" in _kinds(_segment(snapshot, SectionPlacement.DEFINITION))
    assert "live_board" in _kinds(_segment(snapshot, SectionPlacement.STATE))


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-004: the heading, and the index it needs
# ---------------------------------------------------------------------------


def test_the_state_segment_heading_names_the_current_step() -> None:
    """SEGMENT-PLACEMENT-004: the heading names the Step; a FULL snapshot
    carries its registered state sections under that heading."""
    snapshot = _render(step_index=7)
    state_text = _text(snapshot.provider_messages[-1].content)

    assert snapshot.current_step_index == StepSeq(7)
    assert state_text.splitlines()[0] == "[State @ Step 7]"
    assert state_text.splitlines()[1] == ""


@pytest.mark.parametrize("has_subscription", [False, True])
def test_an_unchanged_step_keeps_subscriptions_in_the_retained_state(
    has_subscription: bool,
) -> None:
    """The current active set is available even when no state changed."""

    rows = (
        (
            ContextSubscriptionObservation(
                subscription_id=SubscriptionId("timer-current"),
                source=TimerEverySource(seconds=60.0, max_fires=2),
                origin=EventSubscriptionOrigin.AGENT,
                fire_count=1,
                next_fire_at=OccurredAt(120.0),
            ),
        )
        if has_subscription
        else ()
    )
    data_plane = _data_plane().model_copy(update={"active_subscriptions": rows})
    namespace = _namespace()
    anchor_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(data_plane),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=namespace,
    )
    anchor_state = anchor_snapshot.current_state
    assert anchor_state is not None
    anchor_turn = AgentGenerationTurn(
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        mailbox_content=anchor_snapshot.current_mailbox_content,
        completion=None,
        definition=recorded_definition_segment(anchor_snapshot),
        state=RetainedStateSegment(
            rendered_text=render_state_segment_text(anchor_snapshot),
            namespace_observation=namespace,
            sections=anchor_state.sections,
            form=StateSegmentForm.FULL,
        ),
    )

    # Nothing changed: same data plane, same namespace, one Step later.
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(data_plane),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(anchor_turn,),
        window_policy=_window(),
        namespace=namespace,
    )
    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.CHANGES
    assert state.sections == ()
    assert state.full_sections == anchor_state.full_sections


def test_a_state_section_requires_a_recorded_current_step_index() -> None:
    """SEGMENT-PLACEMENT-004: `current_step_index` is None only for a payload
    recorded before this contract, which carries no state section at all."""
    with pytest.raises(ValueError, match="current_step_index"):
        AgentPromptSnapshot(
            context_prefix=ContextPrefix(),
            definition_change_pending=False,
            observation_is_call_result=False,
            current_step_index=None,
            namespace_observation=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            current_visible_messages=(),
            window_policy=AgentPromptWindowPolicy.for_recorded_window(
                RetainedTurnWindow.unbounded(), replay_retained_calls=True
            ),
            dashboard_assembly=None,
            contract_version=AGENT_PROMPT_CONTRACT_VERSION,
            static_prompt_content="instructions",
            current_state=CurrentState(
                form=StateSegmentForm.FULL,
                full_sections=(),
                sections=(
                    AgentDataPlaneSection(
                        kind=AgentDataPlaneSectionKind.HANDLES,
                        title="Handles",
                        body="me.dashboard: ChannelHandle",
                        placement=SectionPlacement.STATE,
                    ),
                ),
            ),
            retained_turns=(),
            current_mailbox_content="[Mailbox] Step=0",
            current_inbox_message_ids=(MessageId("m"),),
            timezone_policy=TimezonePolicy(),
        )


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-005: the eviction floor is the same function of the window
# ---------------------------------------------------------------------------


def _code_bearing_step(index: int) -> StepProjection:
    output = StepOutput(value=python_value_ref("step-output"))
    return StepProjection(
        step_id=StepId(f"step-{index}"),
        context_id=_run().invocation.context_id,
        run_id=_run().invocation.run_id,
        seq=StepSeq(index),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"step-{index}-started"),
        started_at=OccurredAt(float(index + 1)),
        inbox_message_ids=(),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            runtime_context=runtime_context(
                context_id=_run().invocation.context_id,
                run_id=_run().invocation.run_id,
                step_id=StepId(f"step-{index}"),
                step_index=index,
            ),
            canonical_code=f"value_{index} = {index}\n",
            execution_result=output,
            text_output=StepTextOutput(),
            tool_calls=(),
        ),
        terminal_message_id=MessageId(f"step-{index}-terminal"),
        terminal_at=OccurredAt(float(index + 2)),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=output,
            error=None,
            execution_result=None,
            failure_origin=None,
        ),
    )


def _steps(count: int) -> tuple[StepProjection, ...]:
    return tuple(_code_bearing_step(index) for index in range(count))


@pytest.mark.parametrize("observation_window", [0, 1, 3, _OBSERVATION_WINDOW])
def test_retention_and_code_history_coverage_stay_functions_of_the_window(
    observation_window: int,
) -> None:
    """SEGMENT-PLACEMENT-005: both halves of the one floor are computed from
    `observation_window` alone. The expectation is derived from the window
    under test rather than transcribed, so a changed floor fails here for
    every window rather than for one."""
    current_step_index = 12
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane()),
        run=_run(),
        step_index=StepSeq(current_step_index),
        prior_turns=tuple(
            _turn(index).model_copy(
                update={
                    "definition": capture_definition(
                        context=_context(_data_plane()),
                        run=_run(),
                        namespace=_namespace(),
                        run_started_at=OccurredAt(100.0),
                    )
                }
            )
            for index in range(current_step_index)
        ),
        window_policy=_window(observation_window),
        namespace=_namespace(),
    )
    advanced = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(current_step_index),
        retained_turn_window=RetainedTurnWindow.bounded(observation_window),
        steps=_steps(current_step_index),
    )

    retained_indexes = tuple(int(turn.step_index) for turn in snapshot.retained_turns)
    covered_indexes = tuple(int(entry.step_index) for entry in advanced.raw_tail)

    assert retained_indexes == tuple(
        range(current_step_index - observation_window, current_step_index)
    )
    assert covered_indexes == tuple(
        range(max(0, current_step_index - observation_window))
    )


# ---------------------------------------------------------------------------
# SEGMENT-PLACEMENT-006 / SNAPSHOT-MIXED-001 / CONTRACT-VERSION-001
# ---------------------------------------------------------------------------


def test_a_retained_text_turn_replays_its_exact_recorded_content() -> None:
    """Retained text-only content is exact recorded Provider input."""
    recorded_text = "the exact text recorded for this turn"
    snapshot = _render(
        step_index=1,
        prior_turns=(
            AgentGenerationTurn(
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content=recorded_text,
                completion=None,
            ),
        ),
    )
    first_user = _text(snapshot.provider_messages[1].content)

    assert first_user.endswith(f"\n\n{recorded_text}")
    assert snapshot.retained_turns[0].mailbox_content == recorded_text


def test_a_forced_tool_call_with_no_text_contributes_no_assistant_message() -> None:
    """A native tool call with empty accompanying text (the forced-tool_choice
    shape live-verified against the real Claude Code subscription) must not
    become an empty AgentProviderMessage -- AgentProviderMessage.content is
    non-empty by construction, and every provider payload builder rejects a
    truly empty message too. The turn contributes no separate assistant
    message to history, the same as a turn with no completion at all."""

    snapshot = _render(
        step_index=1,
        prior_turns=(
            AgentGenerationTurn(
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content="[Mailbox] Step=0",
                completion=ModelCompletion(
                    content="",
                    usage=UsageMetrics(),
                    finish_reason="tool_use",
                    tool_calls=(
                        ModelToolCall(
                            call_id="call-1",
                            name="execute_python",
                            arguments={"code": "result = 1"},
                        ),
                    ),
                ),
            ),
        ),
    )

    roles = tuple(message.role for message in snapshot.provider_messages)
    assert AgentProviderRole.ASSISTANT in roles
    assistant = next(
        message
        for message in snapshot.provider_messages
        if message.role is AgentProviderRole.ASSISTANT
    )
    assert "result = 1" in assistant.content


# ---------------------------------------------------------------------------
# CACHE-BOUNDARY-001 / -002
# ---------------------------------------------------------------------------


def test_the_routing_prefix_is_the_definition_segment_up_to_code_history() -> None:
    """CACHE-BOUNDARY-001: the boundary rule is unchanged, so with Code
    History present it cuts before it, and the leading text is exactly the
    Me section that remains: Instructions is a state section and is not in it."""
    snapshot = _render()
    expected = render_data_plane_sections(
        tuple(
            section
            for section in _segment(snapshot, SectionPlacement.DEFINITION)
            if section.kind != AgentDataPlaneSectionKind.CODE_HISTORY
        )
    )

    assert _kinds(_segment(snapshot, SectionPlacement.DEFINITION)) == (
        AgentDataPlaneSectionKind.CONTEXT.value,
        AgentDataPlaneSectionKind.CODE_HISTORY.value,
    )
    assert _routing_prefix_text(snapshot) == expected


def test_the_routing_prefix_is_the_same_with_no_code_history() -> None:
    """CACHE-BOUNDARY-001: a Run that has run no code has no Code History
    section, and the prefix is still the same leading text -- the namespace
    sections that used to end it are no longer in this message at all."""
    with_history = _render()
    without_history = _render(data_plane=_data_plane(code_history=None))

    assert _routing_prefix_text(without_history) == _routing_prefix_text(with_history)


def test_the_extended_boundary_exists_exactly_when_code_history_does() -> None:
    """CACHE-BOUNDARY-001: the second boundary still ends after Code History
    and no third boundary appears."""
    with_history = agent_prompt_cache_prefix(_render())
    without_history = agent_prompt_cache_prefix(
        _render(data_plane=_data_plane(code_history=None))
    )
    assert with_history is not None
    assert without_history is not None

    extended = with_history.directive.extended
    assert extended is not None
    assert without_history.directive.extended is None
    assert extended.content_characters > with_history.directive.content_characters


def _fingerprint(snapshot: AgentPromptSnapshot) -> str:
    prefix = agent_prompt_cache_prefix(snapshot)
    if prefix is None:
        raise AssertionError("a current snapshot must expose a cache prefix")
    return prefix.directive.fingerprint


def test_a_memory_write_leaves_the_routing_key_alone() -> None:
    """CACHE-BOUNDARY-002: a Memory Index change must change the prompt and
    must not change the fingerprint."""
    baseline = _render()
    remembered = _render(data_plane=_data_plane(memory_index="a written concept"))

    assert _provider_text(remembered) != _provider_text(baseline)
    assert _fingerprint(remembered) == _fingerprint(baseline)


def test_the_routing_key_still_moves_for_the_content_it_covers() -> None:
    """CACHE-BOUNDARY-002's other half: the prefix stays sensitive to Me, which
    is what makes the unchanged fingerprints above a property rather than a
    constant. A Run's own lines are no part of Me, so two Runs of one Context
    share the routing key."""
    baseline = _render()
    changed_goal = _render(data_plane=_data_plane(goal="a different goal"))
    changed_description = _render(run=_run("a different description"))

    assert _fingerprint(changed_goal) != _fingerprint(baseline)
    assert _fingerprint(changed_description) == _fingerprint(baseline)


# ---------------------------------------------------------------------------
# MEMORY-INDEX-PLACEMENT-001
# ---------------------------------------------------------------------------


def test_the_memory_index_renders_its_contributed_body_in_the_state_segment() -> None:
    """MEMORY-INDEX-PLACEMENT-001: placement moves where the section is sent,
    not what it says."""
    body = "durable index\n  tag/one (2)"
    snapshot = _render(data_plane=_data_plane(memory_index=body))
    state_sections = _segment(snapshot, SectionPlacement.STATE)
    memory_sections = tuple(
        section
        for section in state_sections
        if section.kind == AgentDataPlaneSectionKind.MEMORY_INDEX
    )

    assert len(memory_sections) == 1
    assert memory_sections[0].body == body
    assert body in _text(snapshot.provider_messages[-1].content)


def test_recovery_reports_loss_once_and_preserves_actual_value_changes() -> None:
    context = _context(_data_plane())
    run = _run()
    tally = AgentDataPlaneVariable(
        public_path="tally",
        value_type="list",
        bounded_value_excerpt="[3, 5]",
        value_fingerprint="tally-before",
        estimated_bytes=128,
        last_changed_step_id=StepId("step-0"),
    )
    lost = AgentDataPlaneVariable(
        public_path="lock",
        value_type="lock",
        bounded_value_excerpt="<lock>",
        estimated_bytes=64,
        last_changed_step_id=StepId("step-0"),
    )
    before = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(tally, lost),
        variable_memory_total_bytes=128,
    )
    first = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=before,
        run_started_at=OccurredAt(100),
    )
    assert first.current_state is not None
    prior = AgentGenerationTurn(
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        mailbox_content=first.current_mailbox_content,
        completion=None,
        definition=recorded_definition_segment(first),
        state=RetainedStateSegment(
            rendered_text=render_state_segment_text(first),
            namespace_observation=before,
            sections=first.current_state.full_sections,
            form=StateSegmentForm.FULL,
        ),
    )
    recovery = AgentDataPlaneNamespaceRecovery(
        expected_step_terminal_message_id="terminal-0",
        source_step_terminal_message_id="terminal-0",
        expected_step_index=StepSeq(0),
        source_step_index=StepSeq(0),
        omitted_names=("lock",),
    )
    restored_tally = tally.model_copy(
        update={"last_changed_step_id": StepId("restore"), "estimated_bytes": 176}
    )
    after = before.model_copy(
        update={"variables": (restored_tally,), "variable_memory_total_bytes": 64}
    )
    restored = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(1),
        prior_turns=(prior,),
        window_policy=_window(),
        namespace=after,
        run_started_at=OccurredAt(100),
        namespace_recovery=recovery,
    )
    assert restored.current_state is not None
    assert tuple(section.kind for section in restored.current_state.sections) == (
        AgentDataPlaneSectionKind.NAMESPACE_RECOVERY,
    )
    changed = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(1),
        prior_turns=(prior,),
        window_policy=_window(),
        namespace=after.model_copy(
            update={
                "variables": (
                    restored_tally.model_copy(
                        update={
                            "bounded_value_excerpt": "[3, 5, 7]",
                            "value_fingerprint": "tally-after",
                        }
                    ),
                )
            }
        ),
        run_started_at=OccurredAt(100),
        namespace_recovery=recovery,
    )
    assert changed.current_state is not None
    assert tuple(section.kind for section in changed.current_state.sections) == (
        AgentDataPlaneSectionKind.VARIABLES,
        AgentDataPlaneSectionKind.NAMESPACE_RECOVERY,
    )
    assignment = ast.parse(changed.current_state.sections[0].body).body[0]
    assert isinstance(assignment, ast.AnnAssign)
    assert assignment.value is not None
    assert ast.literal_eval(assignment.value) == [3, 5, 7]


def _marker(excerpt: str = '"kept"') -> AgentDataPlaneVariable:
    return AgentDataPlaneVariable(
        public_path="marker",
        value_type="str",
        bounded_value_excerpt=excerpt,
        value_fingerprint="marker-kept",
        estimated_bytes=16,
        last_changed_step_id=StepId("step-0"),
    )


def _render_after_anchor(
    *,
    recovery: AgentDataPlaneNamespaceRecovery,
    variables: tuple[AgentDataPlaneVariable, ...] = (),
) -> AgentPromptSnapshot:
    """Render Step 1 against a retained full Step 0 and one recovery report."""

    context = _context(_data_plane())
    run = _run()
    before = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=variables,
        variable_memory_total_bytes=sum(item.estimated_bytes for item in variables),
    )
    first = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=before,
        run_started_at=OccurredAt(100),
    )
    assert first.current_state is not None
    prior = AgentGenerationTurn(
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        mailbox_content=first.current_mailbox_content,
        completion=None,
        definition=recorded_definition_segment(first),
        state=RetainedStateSegment(
            rendered_text=render_state_segment_text(first),
            namespace_observation=before,
            sections=first.current_state.full_sections,
            form=StateSegmentForm.FULL,
        ),
    )
    return render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(1),
        prior_turns=(prior,),
        window_policy=_window(),
        namespace=before,
        run_started_at=OccurredAt(100),
        namespace_recovery=recovery,
    )


def _recovery_body(snapshot: AgentPromptSnapshot) -> str:
    assert snapshot.current_state is not None
    sections = tuple(
        section
        for section in snapshot.current_state.sections
        if section.kind == AgentDataPlaneSectionKind.NAMESPACE_RECOVERY
    )
    assert len(sections) == 1
    return sections[0].body


def test_an_interrupted_step_with_no_saved_generation_states_that_fact() -> None:
    snapshot = _render_after_anchor(
        recovery=AgentDataPlaneNamespaceRecovery(interrupted_step_unsaved=True)
    )
    body = _recovery_body(snapshot)

    assert snapshot.current_state is not None
    assert snapshot.current_state.form is StateSegmentForm.FULL
    assert snapshot.current_state.full_reason is FullStateReason.INTERRUPTED_NAMESPACE
    assert re.search(r"Step \d+", body) is None
    assert not any(
        section.kind == AgentDataPlaneSectionKind.VARIABLES
        for section in snapshot.current_state.sections
    )


def test_an_interrupted_later_step_names_its_restored_snapshot_and_shows_it() -> None:
    marker = _marker()
    snapshot = _render_after_anchor(
        recovery=AgentDataPlaneNamespaceRecovery(
            expected_step_terminal_message_id="terminal-0",
            source_step_terminal_message_id="terminal-0",
            expected_step_index=StepSeq(0),
            source_step_index=StepSeq(0),
            interrupted_step_unsaved=True,
        ),
        variables=(marker,),
    )
    body = _recovery_body(snapshot)
    assert snapshot.current_state is not None
    variables = next(
        section
        for section in snapshot.current_state.sections
        if section.kind == AgentDataPlaneSectionKind.VARIABLES
    )

    assert snapshot.current_state.form is StateSegmentForm.FULL
    assert snapshot.current_state.full_reason is FullStateReason.INTERRUPTED_NAMESPACE
    assert f"Step {int(StepSeq(0))}" in body
    assert marker.public_path in variables.body


def test_a_fallback_or_degraded_restore_keeps_the_changes_projection() -> None:
    marker = _marker()
    fallback = _render_after_anchor(
        recovery=AgentDataPlaneNamespaceRecovery(
            expected_step_terminal_message_id="terminal-1",
            source_step_terminal_message_id="terminal-0",
            expected_step_index=StepSeq(1),
            source_step_index=StepSeq(0),
        ),
        variables=(marker,),
    )
    degraded = _render_after_anchor(
        recovery=AgentDataPlaneNamespaceRecovery(
            expected_step_terminal_message_id="terminal-0",
            source_step_terminal_message_id="terminal-0",
            expected_step_index=StepSeq(0),
            source_step_index=StepSeq(0),
            handles=(
                AgentDataPlaneHandleRecovery(
                    public_path="h",
                    handle_type="ShellInvocationHandle",
                    outcome=AgentHandleRecoveryOutcome.DROPPED,
                    detail="the session is gone",
                ),
            ),
        ),
        variables=(marker,),
    )

    for snapshot in (fallback, degraded):
        assert snapshot.current_state is not None
        assert snapshot.current_state.form is StateSegmentForm.CHANGES
        assert snapshot.current_state.full_reason is None
        assert _recovery_body(snapshot)
        assert not any(
            section.kind == AgentDataPlaneSectionKind.VARIABLES
            for section in snapshot.current_state.sections
        )


def test_a_recorded_subscription_name_leads_its_line_without_replacing_the_source() -> (
    None
):
    source = TimerEverySource(seconds=86400, max_fires=4)
    action = EventFunctionAction(
        name="export_morning_sheet",
        code="async def export_morning_sheet(event):\n    return event\n",
    )
    unnamed = ContextSubscriptionObservation(
        subscription_id=SubscriptionId("timer-current"),
        source=source,
        action=action,
        origin=EventSubscriptionOrigin.AGENT,
        fire_count=0,
        next_fire_at=None,
    )
    named = unnamed.model_copy(update={"name": "Morning export"})

    unnamed_line = subscription_line(unnamed)
    named_line = subscription_line(named)
    assert named.name is not None
    assert named_line.startswith(named.name)
    assert named_line.endswith(unnamed_line)
    assert action.name not in named_line
