from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderMessage,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.prompt_composition import (
    ControlPlaneTurnSize,
    control_plane_breakdown,
    estimated_prompt_block_tokens,
    estimated_provider_message_tokens,
    prompt_composition_deltas,
    prompt_composition_texts,
    provider_message_breakdown,
    provider_messages_size_delta,
    rendered_prompt_characters,
)
from perdura.primitive.identities import MessageId, StepId, StepSeq
from perdura.primitive.json import JsonObject


def _completion(content: str) -> ModelCompletion:
    return ModelCompletion(
        content=content,
        finish_reason="stop",
        usage=UsageMetrics(
            input_tokens=1,
            cached_input_tokens=0,
            output_tokens=1,
            total_tokens=2,
        ),
    )


def _snapshot(
    *,
    static_prompt: str,
    data_plane: str,
    mailbox: str,
    retained: tuple[tuple[str, str | None], ...] = (),
) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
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
        static_prompt_content=static_prompt,
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Task",
                    body=data_plane,
                    placement=SectionPlacement.DEFINITION,
                ),
            ),
        ),
        retained_turns=tuple(
            AgentGenerationTurn(
                step_id=StepId(f"step-{index}"),
                step_index=StepSeq(index),
                mailbox_content=mailbox_content,
                completion=(None if completion is None else _completion(completion)),
            )
            for index, (mailbox_content, completion) in enumerate(retained)
        ),
        current_mailbox_content=mailbox,
        current_inbox_message_ids=(MessageId("input-1"),),
        timezone_policy=TimezonePolicy(),
    )


def _joined_text_content(messages: tuple[AgentProviderMessage, ...]) -> str:
    """Join provider message text content.

    Every fixture built by ``_snapshot`` carries no media, so
    ``AgentProviderMessage.content`` is always the plain-text collapse rather
    than the block-tuple form; the assertion documents that assumption
    instead of silently dropping a non-text message if it ever appears.
    """
    contents = tuple(message.content for message in messages)
    assert all(isinstance(content, str) for content in contents)
    return "\n".join(content for content in contents if isinstance(content, str))


def _text_field(part: JsonObject) -> str:
    """Read one text content block's ``text`` field as plain text.

    ``JsonObject`` types every field as ``JsonValue``, but the block-tuple
    contract guarantees ``{"type": "text", "text": <str>}`` for a text block;
    the isinstance check narrows that domain guarantee for the
    type checker without widening to ``Any``.
    """
    value = part.get("text", "")
    return value if isinstance(value, str) else ""


def test_prompt_block_sizes_measure_the_blocks_the_snapshot_stores() -> None:
    snapshot = _snapshot(
        static_prompt="instructions",
        data_plane="plane",
        mailbox="mail",
        retained=(("earlier", "answered"),),
    )

    deltas = prompt_composition_deltas(snapshot, None)

    assert deltas.static_prompt.current.characters == len("instructions")
    assert deltas.data_plane.current.characters == len(snapshot.data_plane_content)
    assert deltas.retained_history.current.characters == len("earlier\nanswered")
    assert deltas.current_mailbox.current.characters == len("mail")
    assert deltas.control_plane.current.characters == len("earlier\nanswered\nmail")


def test_rendered_prompt_characters_sizes_the_exact_provider_text() -> None:
    """TOKEN-RATIO-001/TOKEN-BUDGET-001's shared reader: the same figure the
    ratio folds against recorded input_tokens and the estimate starts from --
    exactly the text `provider_messages_size_delta` already sizes for
    observability, read through the new public name."""
    snapshot = _snapshot(
        static_prompt="instructions", data_plane="plane", mailbox="mail"
    )

    assert rendered_prompt_characters(snapshot) == (
        provider_messages_size_delta(snapshot, None).current.characters
    )
    assert rendered_prompt_characters(None) == 0


def test_estimated_tokens_are_none_together_with_no_measured_total() -> None:
    """TOKEN-ATTRIBUTION-001: absence of a measurement is never a zero."""
    snapshot = _snapshot(
        static_prompt="instructions", data_plane="plane", mailbox="mail"
    )
    deltas = prompt_composition_deltas(snapshot, None)

    estimated = estimated_prompt_block_tokens(
        deltas, ratio=4.0, measured_input_tokens=None
    )

    assert estimated == (None, None, None)


def test_estimated_tokens_sum_exactly_to_the_measured_total() -> None:
    """The blocks' estimated tokens sum to exactly the Step's own recorded
    input_tokens, not merely approximately (TOKEN-ATTRIBUTION-001)."""
    snapshot = _snapshot(
        static_prompt="x" * 37,
        data_plane="y" * 53,
        mailbox="z" * 11,
    )
    deltas = prompt_composition_deltas(snapshot, None)

    estimated = estimated_prompt_block_tokens(
        deltas, ratio=3.0, measured_input_tokens=101
    )

    # `measured_input_tokens` was given, so every block's share is stated
    # (see `estimated_prompt_block_tokens`'s contract); narrow each field
    # explicitly rather than coercing an impossible None to 0.
    static_tokens = estimated.static_prompt
    data_plane_tokens = estimated.data_plane
    control_plane_tokens = estimated.control_plane
    assert static_tokens is not None
    assert data_plane_tokens is not None
    assert control_plane_tokens is not None
    assert sum((static_tokens, data_plane_tokens, control_plane_tokens)) == 101
    # Proportional to characters: the largest block gets the largest share.
    assert data_plane_tokens >= static_tokens >= control_plane_tokens


@given(
    static_chars=st.integers(min_value=1, max_value=500),
    data_plane_chars=st.integers(min_value=1, max_value=500),
    mailbox_chars=st.integers(min_value=1, max_value=500),
    measured_input_tokens=st.integers(min_value=0, max_value=100_000),
    ratio=st.floats(min_value=0.1, max_value=20.0),
)
def test_estimated_tokens_always_sum_to_the_measured_total(
    static_chars: int,
    data_plane_chars: int,
    mailbox_chars: int,
    measured_input_tokens: int,
    ratio: float,
) -> None:
    snapshot = _snapshot(
        static_prompt="a" * static_chars,
        data_plane="b" * data_plane_chars,
        mailbox="c" * mailbox_chars,
    )
    deltas = prompt_composition_deltas(snapshot, None)

    estimated = estimated_prompt_block_tokens(
        deltas, ratio=ratio, measured_input_tokens=measured_input_tokens
    )

    # `measured_input_tokens` is always an int here (the strategy never draws
    # None), so `estimated_prompt_block_tokens` never falls back to its
    # all-None branch; narrow each field explicitly instead of assuming it.
    static_tokens = estimated.static_prompt
    data_plane_tokens = estimated.data_plane
    control_plane_tokens = estimated.control_plane
    assert static_tokens is not None
    assert data_plane_tokens is not None
    assert control_plane_tokens is not None
    values = (static_tokens, data_plane_tokens, control_plane_tokens)
    assert sum(values) == measured_input_tokens
    assert all(value >= 0 for value in values)


def test_prompt_block_sizes_move_against_the_previous_step() -> None:
    previous = _snapshot(static_prompt="ab", data_plane="plane", mailbox="mail")
    current = _snapshot(static_prompt="abcd", data_plane="plane", mailbox="mail")

    deltas = prompt_composition_deltas(current, previous)

    assert deltas.static_prompt.character_delta == 2
    assert deltas.data_plane.character_delta == 0


def test_the_provider_conversation_size_marks_media_instead_of_sizing_it() -> None:
    """Each media block contributes one short constant-width marker, never its
    bytes; this is an observability-only proxy and must never claim to size
    the media actually sent to the provider."""

    block = MediaRefBlock(
        resource_id="resource:shown",
        path="/workdir/attachments/report.png",
        filename="report.png",
        media_type="image/png",
        sha256="ab" * 32,
        source_path="/workdir/attachments/report.png",
    )
    snapshot = AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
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
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Task",
                    body="plane",
                    placement=SectionPlacement.DEFINITION,
                ),
            ),
        ),
        retained_turns=(),
        current_mailbox_content="mail",
        current_mailbox_media=(block,),
        current_mailbox_segments=(PromptContentSegment(text="mail", media=(block,)),),
        current_inbox_message_ids=(MessageId("input-1"),),
        timezone_policy=TimezonePolicy(),
    )

    rendered = "\n".join(
        (
            message.content
            if isinstance(message.content, str)
            else "".join(
                _text_field(part)
                if part.get("type") == "text"
                else f"[media {part['sha256'][:12]}]"
                for part in message.content
            )
        )
        for message in snapshot.provider_messages
    )

    delta = provider_messages_size_delta(snapshot, None)

    assert "[media ab" in rendered
    assert delta.current.characters == len(rendered)


def test_the_provider_conversation_size_is_asked_for_by_name() -> None:
    """The one caller that wants the whole rendered conversation asks for it
    here; every other caller pays nothing for it."""

    snapshot = _snapshot(
        static_prompt="instructions",
        data_plane="plane",
        mailbox="mail",
        retained=(("earlier", "answered"),),
    )
    rendered = _joined_text_content(snapshot.provider_messages)

    delta = provider_messages_size_delta(snapshot, None)

    assert delta.current.characters == len(rendered)
    assert delta.character_delta == len(rendered)


def test_provider_message_breakdown_is_mutually_exclusive_and_complete() -> None:
    snapshot = _snapshot(
        static_prompt="instructions",
        data_plane="plane",
        mailbox="mail",
        retained=(("earlier", "answered"), ("silent", None)),
    )

    breakdown = provider_message_breakdown(snapshot)

    assert breakdown.system == len("instructions")
    assert breakdown.retained_assistant == len("answered")
    assert breakdown.separators == len(snapshot.provider_messages) - 1
    assert breakdown.total == rendered_prompt_characters(snapshot)


@given(measured_input_tokens=st.integers(min_value=0, max_value=100_000))
def test_provider_message_token_shares_sum_to_the_measurement(
    measured_input_tokens: int,
) -> None:
    snapshot = _snapshot(
        static_prompt="instructions",
        data_plane="plane",
        mailbox="mail",
        retained=(("earlier", "answered"),),
    )

    estimated = estimated_provider_message_tokens(
        provider_message_breakdown(snapshot),
        ratio=4.0,
        measured_input_tokens=measured_input_tokens,
    )

    assert all(value is not None for value in estimated)
    assert (
        sum(value for value in estimated if value is not None) == measured_input_tokens
    )


def test_the_provider_conversation_size_moves_against_the_previous_step() -> None:
    previous = _snapshot(static_prompt="ab", data_plane="plane", mailbox="mail")
    current = _snapshot(static_prompt="abcd", data_plane="plane", mailbox="mail")
    previous_rendered = _joined_text_content(previous.provider_messages)
    current_rendered = _joined_text_content(current.provider_messages)

    delta = provider_messages_size_delta(current, previous)

    assert delta.current.characters == len(current_rendered)
    assert delta.character_delta == len(current_rendered) - len(previous_rendered)


def test_the_control_plane_breakdown_reads_each_turn_s_own_recorded_fields() -> None:
    """Every figure is `len()` of one recorded field, so a turn that answered
    nothing states `None` rather than a completion of zero length."""

    snapshot = _snapshot(
        static_prompt="instructions",
        data_plane="plane",
        mailbox="mail",
        retained=(("earlier", "answered"), ("silent", None)),
    )

    breakdown = control_plane_breakdown(snapshot)

    assert breakdown.turns == (
        ControlPlaneTurnSize(
            step_index=StepSeq(0),
            mailbox_characters=len("earlier"),
            completion_characters=len("answered"),
        ),
        ControlPlaneTurnSize(
            step_index=StepSeq(1),
            mailbox_characters=len("silent"),
            completion_characters=None,
        ),
    )
    assert breakdown.current_mailbox_characters == len("mail")


def test_a_step_that_retained_nothing_breaks_down_into_its_mailbox_alone() -> None:
    """No turns is not an absent breakdown: the mailbox is the whole block, and
    a block that passed through no join is charged for no separator."""

    snapshot = _snapshot(static_prompt="instructions", data_plane="plane", mailbox="m")

    breakdown = control_plane_breakdown(snapshot)

    assert breakdown.turns == ()
    assert breakdown.current_mailbox_characters == 1
    assert breakdown.separator_characters == 0


@given(
    retained=st.lists(
        st.tuples(
            st.text(min_size=1, max_size=8),
            st.one_of(st.none(), st.text(min_size=1, max_size=8)),
        ),
        max_size=6,
    ),
    mailbox=st.text(min_size=1, max_size=8),
)
def test_the_breakdown_plus_the_separators_is_the_control_plane_exactly(
    retained: list[tuple[str, str | None]],
    mailbox: str,
) -> None:
    """The invariant the bar's arithmetic rests on, and the one that breaks
    first if the join rule moves: the pieces plus what the joins spend are the
    block, with nothing left over and nothing counted twice."""

    snapshot = _snapshot(
        static_prompt="instructions",
        data_plane="plane",
        mailbox=mailbox,
        retained=tuple(retained),
    )

    breakdown = control_plane_breakdown(snapshot)
    control_plane = prompt_composition_texts(snapshot).control_plane

    parts = sum(
        turn.mailbox_characters
        + (0 if turn.completion_characters is None else turn.completion_characters)
        for turn in breakdown.turns
    )
    assert (
        parts + breakdown.current_mailbox_characters + breakdown.separator_characters
        == len(control_plane)
    )
