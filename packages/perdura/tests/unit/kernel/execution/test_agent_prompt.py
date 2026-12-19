from __future__ import annotations

import itertools

import pytest
from helpers.long_context_history import long_context
from helpers.mock_provider import execute_python_completion
from helpers.recorded_prompt_histories import capture_definition
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentCapabilityMemberKind,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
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
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    MediaRefBlock,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelReasoningContinuity,
    UsageMetrics,
)
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
    ContextPrefix,
    render_agent_prompt,
    render_state_segment_text,
)
from perdura.kernel.execution.agent_prompt_cache import (
    agent_prompt_cache_prefix,
)
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_rendering import (
    render_data_plane_sections,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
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
from perdura.kernel.execution.step_prompt_record import recorded_definition_segment
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
)


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "driver": LlmDriverSpec(model_id="provider/model", description=""),
        }
    )


def _context(
    message_id: str,
    *,
    code_history: str | None = None,
    user_timezone: str | None = None,
    media: tuple[MediaRefBlock, ...] = (),
) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Act on the Context.",),
            capability_instruction="Handle model:\n  Inspect concrete types.",
            capabilities=(
                AgentCapability(
                    kind="module",
                    name="context",
                    description="Persistent Context work.",
                ),
            ),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions="Run"
            ),
            skills=(),
            code_history=code_history,
            timezone_policy=TimezonePolicy(user_timezone=user_timezone),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId(message_id),
                    name=parse_message_name("communication.message_posted"),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:prompt"),
                    ),
                    authority=MessageAuthority.RUNTIME,
                    at="1970-01-01T00:00:01+00:00",
                ),
                data=DurableCommunicationMessageProjection(
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=message_id
                    ),
                    attachments=(),
                    parent_preview=None,
                ),
                guide=("read",),
                media=media,
            ),
        ),
    )


def _media_block(sha256: str = "a" * 64) -> MediaRefBlock:
    return MediaRefBlock(
        resource_id="resource:shown",
        path="/workdir/attachments/report.png",
        filename="report.png",
        media_type="image/png",
        sha256=sha256,
        source_path="/workdir/attachments/report.png",
    )


def _completion(content: str) -> ModelCompletion:
    return ModelCompletion(
        content=content,
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        finish_reason="stop",
    )


def _policy() -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=4,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


# The kind a declared Plugin data-plane surface contributes: the open arm of
# AgentDataPlaneSectionKindValue, which build_data_plane_sections emits verbatim
# for each resolved contribution. A cache-prefix fixture needs one section that
# the boundary set does not name, and this is the only such section a producer
# actually emits -- every built-in kind outside the boundary set is either a
# state-placement section the definition segment never carries or a member no
# renderer constructs at all.
_CONTRIBUTED_SECTION_KIND = "deployment_rules"


def _recorded_front(context: AgentContext | None = None) -> RetainedDefinitionSegment:
    return capture_definition(
        context=_context("recorded-front") if context is None else context,
        run=_run(),
        namespace=_namespace(),
        run_started_at=OccurredAt(100.0),
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _cache_snapshot(
    sections: tuple[AgentDataPlaneSection, ...],
    *,
    contract_version: int = AGENT_PROMPT_CONTRACT_VERSION,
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
        contract_version=contract_version,
        static_prompt_content="system instructions",
        context_prefix=ContextPrefix(
            sections=sections,
        ),
        retained_turns=(),
        current_mailbox_content="live mailbox",
        current_inbox_message_ids=(MessageId("message-1"),),
        timezone_policy=TimezonePolicy(),
    )


def test_cache_prefix_stops_before_code_history_and_ignores_suffix_changes() -> None:
    stable = (
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.CONTEXT,
            title="Context",
            body="resident Context",
            placement=SectionPlacement.DEFINITION,
        ),
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
            title="Instructions",
            body="resident instructions",
            placement=SectionPlacement.DEFINITION,
        ),
    )
    first = _cache_snapshot(
        (
            *stable,
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CODE_HISTORY,
                title="Code History",
                body="history one",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed one",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )
    second = _cache_snapshot(
        (
            *stable,
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CODE_HISTORY,
                title="Code History",
                body="history two",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed two",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    first_prefix = agent_prompt_cache_prefix(first)
    second_prefix = agent_prompt_cache_prefix(second)

    if first_prefix is None or second_prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    stable_text = render_data_plane_sections(stable)
    assert first_prefix.directive.content_characters == len(stable_text)
    assert first_prefix.stable_prompt_characters == len("system instructions") + len(
        stable_text
    )
    assert first_prefix.directive.fingerprint == second_prefix.directive.fingerprint
    assert first.provider_messages[1].content != second.provider_messages[1].content


def test_cache_prefix_without_code_history_stops_before_live_functions() -> None:
    snapshot = _cache_snapshot(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="resident Context",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.FUNCTIONS,
                title="Functions",
                body="live functions",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert prefix.directive.content_characters == len(
        render_data_plane_sections(snapshot.data_plane_sections[:1])
    )


def _context_and_history_snapshot(history_body: str) -> AgentPromptSnapshot:
    return _cache_snapshot(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="resident Context",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CODE_HISTORY,
                title="Code History",
                body=history_body,
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )


def test_cache_prefix_extended_boundary_ends_immediately_after_code_history() -> None:
    context_section = AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.CONTEXT,
        title="Context",
        body="resident Context",
        placement=SectionPlacement.DEFINITION,
    )
    history_section = AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.CODE_HISTORY,
        title="Code History",
        body="history one",
        placement=SectionPlacement.DEFINITION,
    )
    snapshot = _cache_snapshot(
        (
            context_section,
            history_section,
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    expected_extended_text = render_data_plane_sections(
        (context_section, history_section)
    )
    assert prefix.directive.extended is not None
    assert prefix.directive.extended.content_characters == len(expected_extended_text)
    assert prefix.extended_prompt_characters == len("system instructions") + len(
        expected_extended_text
    )
    # The extended boundary never contributes to the routing identity.
    assert prefix.directive.extended.fingerprint != prefix.directive.fingerprint


def test_cache_prefix_without_code_history_has_no_extended_boundary() -> None:
    snapshot = _cache_snapshot(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="resident Context",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.FUNCTIONS,
                title="Functions",
                body="live functions",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind=_CONTRIBUTED_SECTION_KIND,
                title="Deployment Rules",
                body="contributed notes",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert prefix.directive.extended is None
    assert prefix.extended_prompt_characters is None


def test_cache_prefix_treats_a_contributed_section_kind_as_stable_content() -> None:
    """A declared contribution outside volatile kinds stays in the prefix."""

    sections = (
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.CONTEXT,
            title="Context",
            body="resident Context",
            placement=SectionPlacement.DEFINITION,
        ),
        AgentDataPlaneSection(
            kind=_CONTRIBUTED_SECTION_KIND,
            title="Deployment Rules",
            body="a declared contribution's own body",
            placement=SectionPlacement.DEFINITION,
        ),
    )
    snapshot = _cache_snapshot(sections)

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    expected_stable_text = render_data_plane_sections(sections)
    assert prefix.directive.content_characters == len(expected_stable_text)


def test_declared_and_builtin_section_kinds_keep_their_current_identity() -> None:
    contributed = AgentDataPlaneSection.model_validate(
        {
            "kind": "plugin_status",
            "title": "Plugin status",
            "body": "Current status.",
            "placement": SectionPlacement.STATE,
        }
    )
    assert contributed.kind == "plugin_status"
    assert contributed.model_dump(mode="json")["kind"] == "plugin_status"
    assert contributed.placement is SectionPlacement.STATE

    builtin = AgentDataPlaneSection.model_validate(
        {
            "kind": "variables",
            "title": "Variables",
            "body": "rows: list = [1]",
            "placement": SectionPlacement.STATE,
        }
    )
    assert builtin.kind is AgentDataPlaneSectionKind.VARIABLES


@given(
    fragments=st.lists(
        st.text(min_size=1, max_size=12),
        min_size=2,
        max_size=5,
    ),
)
def test_code_history_growth_leaves_the_routing_prefix_unchanged_while_extended_moves(
    fragments: list[str],
) -> None:
    """Appending to Code History must never change the routing prefix, its
    fingerprint, or the key it derives, while the extended fingerprint changes with
    every append."""

    # Cumulative concatenation simulates append-only Code History growth:
    # each body is a strict extension of the previous one.
    bodies = list(itertools.accumulate(fragments))
    prefixes = [
        agent_prompt_cache_prefix(_context_and_history_snapshot(body))
        for body in bodies
    ]
    for prefix in prefixes:
        if prefix is None:
            raise AssertionError("current prompt snapshots must expose a cache prefix")

    routing_fingerprints = {
        prefix.directive.fingerprint for prefix in prefixes if prefix
    }
    routing_characters = {
        prefix.directive.content_characters for prefix in prefixes if prefix
    }
    assert len(routing_fingerprints) == 1
    assert len(routing_characters) == 1

    extended_fingerprints = [
        prefix.directive.extended.fingerprint
        for prefix in prefixes
        if prefix is not None and prefix.directive.extended is not None
    ]
    assert len(extended_fingerprints) == len(bodies)
    # Every distinct body (lengths grow strictly since fragments are non-empty)
    # must project a distinct extended fingerprint.
    assert len(set(extended_fingerprints)) == len(extended_fingerprints)


def test_compaction_changes_the_extended_fingerprint_and_leaves_the_key_unchanged() -> (
    None
):
    """A Compression Step replaces Code History's eligible prefix with a
    range-anchored index rather than appending to it; this must still change
    only the extended fingerprint, never the routing prefix or key."""

    before = _context_and_history_snapshot("step 10 entry\nstep 11 entry")
    after = _context_and_history_snapshot("steps 1-11 compacted; see run log")

    before_prefix = agent_prompt_cache_prefix(before)
    after_prefix = agent_prompt_cache_prefix(after)

    if before_prefix is None or after_prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert before_prefix.directive.fingerprint == after_prefix.directive.fingerprint
    assert (
        before_prefix.directive.content_characters
        == after_prefix.directive.content_characters
    )
    if (
        before_prefix.directive.extended is None
        or after_prefix.directive.extended is None
    ):
        raise AssertionError(
            "code-history-bearing snapshots must expose an extended boundary"
        )
    assert (
        before_prefix.directive.extended.fingerprint
        != after_prefix.directive.extended.fingerprint
    )


def test_prompt_snapshot_records_the_window_it_was_assembled_against() -> None:
    """The window is resolved per Step from execution settings, so a Step must
    keep reporting the window it actually ran under. Recording it beside the
    composition it explains is the only way a later reader can tell; live
    settings answer a different question once they are changed."""

    policy = AgentPromptWindowPolicy(
        observation_window=4,
        code_context_keep_steps=10,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=policy,
        namespace=_namespace(),
    )

    assert snapshot.window_policy == policy


def test_each_step_reports_the_window_it_ran_under_not_the_latest_one() -> None:
    widened = AgentPromptWindowPolicy(
        observation_window=9,
        code_context_keep_steps=20,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )

    earlier = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )
    later = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-2"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=widened,
        namespace=_namespace(),
    )

    assert earlier.window_policy == _policy()
    assert later.window_policy == widened


def test_a_current_snapshot_requires_its_recorded_window_field() -> None:
    recorded = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    ).model_dump(mode="json")
    del recorded["window_policy"]

    with pytest.raises(ValueError):
        AgentPromptSnapshot.model_validate(recorded)


def test_a_retained_floor_requires_its_resolved_recorded_definition() -> None:
    floor = AgentGenerationTurn(
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        mailbox_content="Recorded input.",
        completion=None,
        definition=None,
    )

    with pytest.raises(ValueError, match=r"floor.*definition"):
        render_agent_prompt(
            run_started_at=OccurredAt(100.0),
            context=_context("message-1"),
            run=_run(),
            step_index=StepSeq(1),
            prior_turns=(floor,),
            window_policy=_policy(),
            namespace=_namespace(),
        )


def test_prompt_snapshot_records_the_exact_namespace_observation() -> None:
    namespace = _namespace()

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=namespace,
    )

    assert snapshot.namespace_observation == namespace


def test_mailbox_uses_the_effective_agent_timezone() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1", user_timezone="Asia/Shanghai"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    assert "at=1970-01-01T00:00:01" in snapshot.current_mailbox_content
    assert snapshot.timezone_policy == TimezonePolicy(user_timezone="Asia/Shanghai")


def test_stdout_is_one_observation_and_show_is_a_separate_observation() -> None:
    base = _context("observation-base").visible_messages[0]
    report_meta = base.meta.model_copy(
        update={"name": parse_message_name("step.report")}
    )
    show_meta = base.meta.model_copy(
        update={"name": parse_message_name("plugin.tool-file.shown")}
    )
    observations = tuple(
        AgentVisibleMessage(
            meta=meta.model_copy(update={"message_id": MessageId(message_id)}),
            data={"text": text},
        )
        for meta, message_id, text in (
            (report_meta, "report-one", "one"),
            (report_meta, "report-two", "two"),
            (show_meta, "show-one", "article body"),
        )
    )
    context = _context("observation-context").model_copy(
        update={"visible_messages": observations}
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    assert tuple(item.data for item in observations) == (
        {"text": "one"},
        {"text": "two"},
        {"text": "article body"},
    )
    assert snapshot.current_mailbox_content.count("gist = {}") == len(observations)
    assert snapshot.observations_content.count("[stdout]") == 1
    assert "one\ntwo" in snapshot.observations_content
    assert snapshot.observations_content.count("[show]") == 1
    assert "article body" in snapshot.observations_content
    provider_user = snapshot.provider_messages[-1].content
    assert isinstance(provider_user, str)
    assert snapshot.observations_content in provider_user


def test_text_only_provider_messages_render_the_exact_pre_media_strings() -> None:
    """Byte-identical proof: every message of a Step whose mailbox carries no
    media renders the exact plain `str` content computed today -- never a
    block tuple -- and its value equals the same concatenation formula the
    Provider projection used before media support existed."""

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(
            AgentGenerationTurn(
                definition=_recorded_front(),
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content='[{"text":"message-0"}]',
                completion=execute_python_completion("reasoning", "answer = 1"),
            ),
        ),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    assert snapshot.current_mailbox_media == ()
    for turn in snapshot.retained_turns:
        assert turn.mailbox_media == ()
    for message in snapshot.provider_messages:
        assert isinstance(message.content, str)
    assert snapshot.provider_messages[0].content == snapshot.static_prompt_content
    retained_front = snapshot.retained_turns[0].definition
    assert retained_front is not None
    assert snapshot.provider_messages[1].content == (
        f'{render_data_plane_sections(retained_front.sections)}\n\n[{{"text":"message-0"}}]'
    )
    assert "answer = 1" in snapshot.provider_messages[2].content
    assert '"text": "message-1"' in snapshot.provider_messages[3].content


def test_two_shown_images_sit_beside_their_own_mailbox_text() -> None:
    first = _media_block("a" * 64)
    second = _media_block("b" * 64)
    first_item = _context("image-one", media=(first,)).visible_messages[0]
    second_item = _context("image-two", media=(second,)).visible_messages[0]
    context = _context("image-one").model_copy(
        update={"visible_messages": (first_item, second_item)}
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    content = snapshot.provider_messages[-1].content
    assert isinstance(content, tuple)
    types = tuple(block.get("type") for block in content)
    first_media = types.index("media_ref")
    second_media = types.index("media_ref", first_media + 1)
    assert types[first_media - 1] == "text"
    assert types[second_media - 1] == "text"
    assert content[first_media]["sha256"] == "a" * 64
    assert content[second_media]["sha256"] == "b" * 64
    first_text = content[first_media - 1]["text"]
    second_text = content[second_media - 1]["text"]
    assert isinstance(first_text, str)
    assert isinstance(second_text, str)
    assert "image-one" in first_text
    assert "image-two" in second_text


def test_mailbox_media_collapses_the_current_user_message_into_text_and_media() -> None:
    block = _media_block()

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0", media=(block,)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    assert snapshot.current_mailbox_media == (block,)
    text_only = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )
    assert snapshot.current_mailbox_content == text_only.current_mailbox_content
    assert snapshot.data_plane_content == text_only.data_plane_content
    first_user = snapshot.provider_messages[1].content
    assert isinstance(first_user, tuple)
    assert first_user[0]["type"] == "text"
    media_indexes = [
        index
        for index, part in enumerate(first_user)
        if part.get("type") == "media_ref"
    ]
    assert media_indexes
    media_index = media_indexes[0]
    assert first_user[media_index] == block.model_dump(mode="json")
    assert first_user[media_index - 1]["type"] == "text"
    mailbox_text = first_user[media_index - 1]["text"]
    assert isinstance(mailbox_text, str)
    assert "[Mailbox]" in mailbox_text


def test_media_in_an_omitted_mailbox_row_does_not_enter_the_request() -> None:
    context = _context("message-0")
    ordinary = context.visible_messages[0].model_copy(
        update={
            "meta": context.visible_messages[0].meta.model_copy(
                update={"name": parse_message_name("fixture.ordinary")}
            ),
            "data": {"text": "x" * 1000},
        }
    )
    rows = tuple(
        ordinary.model_copy(
            update={
                "meta": ordinary.meta.model_copy(
                    update={"message_id": MessageId(f"message-{index}")}
                ),
                "media": (_media_block(),) if index == 199 else (),
            }
        )
        for index in range(200)
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context.model_copy(update={"visible_messages": rows}),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    assert len(snapshot.current_mailbox_segments) < len(rows)
    assert snapshot.current_mailbox_media == ()
    assert isinstance(snapshot.provider_messages[-1].content, str)


def test_a_retained_media_turn_requires_its_recorded_segments() -> None:
    turn = AgentGenerationTurn(
        definition=_recorded_front(),
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        mailbox_content="recorded mailbox",
        mailbox_media=(_media_block(),),
        completion=None,
    )
    with pytest.raises(ValueError, match="segments"):
        snapshot = render_agent_prompt(
            run_started_at=OccurredAt(100.0),
            context=_context("message-1"),
            run=_run(),
            step_index=StepSeq(1),
            prior_turns=(turn,),
            window_policy=_policy(),
            namespace=_namespace(),
        )
        _ = snapshot.provider_messages


def test_retained_turn_media_collapses_only_that_turns_own_user_message() -> None:
    block = _media_block()

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(
            AgentGenerationTurn(
                definition=_recorded_front(),
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content='[{"text":"message-0"}]',
                mailbox_media=(block,),
                mailbox_segments=(
                    PromptContentSegment(text='[{"text":"message-0"}]', media=(block,)),
                ),
                completion=_completion("reasoning"),
            ),
        ),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    first_user = snapshot.provider_messages[1].content
    assert isinstance(first_user, tuple)
    assert first_user[-1] == block.model_dump(mode="json")
    retained_front = snapshot.retained_turns[0].definition
    assert retained_front is not None
    assert first_user[0] == {
        "type": "text",
        "text": render_data_plane_sections(retained_front.sections),
    }
    # The current Step's own message carries no media, so it stays plain text.
    assert isinstance(snapshot.provider_messages[3].content, str)


def test_cache_prefix_is_unaffected_by_current_step_media() -> None:
    """Media never precedes the leading text block, so the routing fingerprint
    a Step with media produces is identical to the same Step with none."""

    without_media = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )
    with_media = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0", media=(_media_block(),)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    prefix_without = agent_prompt_cache_prefix(without_media)
    prefix_with = agent_prompt_cache_prefix(with_media)
    if prefix_without is None or prefix_with is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert prefix_without.directive.fingerprint == prefix_with.directive.fingerprint
    assert (
        prefix_without.directive.content_characters
        == prefix_with.directive.content_characters
    )


def _provider_snapshot(content):
    class RecordedProviderSnapshot(AgentPromptSnapshot):
        @property
        def provider_messages(self):
            return (
                AgentProviderMessage(
                    role=AgentProviderRole.SYSTEM, content="system instructions"
                ),
                AgentProviderMessage(role=AgentProviderRole.USER, content=content),
            )

    section = AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.CONTEXT,
        title="Context",
        body="hello",
        placement=SectionPlacement.DEFINITION,
    )
    return RecordedProviderSnapshot.model_validate(
        _cache_snapshot((section,)).model_dump()
    )


def test_cache_prefix_reads_the_leading_text_of_a_multimodal_provider_message() -> None:
    text = render_data_plane_sections(
        (
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CONTEXT,
                title="Context",
                body="hello",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    )
    plain = agent_prompt_cache_prefix(_provider_snapshot(text))
    multimodal = agent_prompt_cache_prefix(
        _provider_snapshot(
            (
                {"type": "text", "text": text},
                {"type": "media_ref", "path": "x"},
            )
        )
    )
    assert plain is not None
    assert plain.directive.content_characters == len(text)
    assert multimodal == plain


@pytest.mark.parametrize("content", [({"type": "media_ref", "path": "x"},), ()])
def test_cache_prefix_refuses_provider_content_without_leading_text(content) -> None:
    with pytest.raises(ValueError):
        agent_prompt_cache_prefix(_provider_snapshot(content))


def test_each_mailbox_item_is_headed_by_the_expression_that_reads_it() -> None:
    """MAILBOX-ITEM-001: each item's first line is the exact expression that
    reads it, so the Step it belongs to is stated by the item itself.

    The standing sentence that named which prior Steps stay addressable was
    byte-identical on every Step it appeared on, so it is a rule and now
    lives in the static instruction rather than in this per-Step rendering.
    """

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-3"),
        run=_run(),
        step_index=StepSeq(3),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    mailbox = snapshot.current_mailbox_content
    assert mailbox.startswith("[Mailbox] Step=3\n\nme.mailbox[3][0]\n")


def test_later_steps_keep_exact_mailbox_and_completion_turns() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(
            AgentGenerationTurn(
                definition=_recorded_front(),
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content='[{"text":"message-0"}]',
                completion=execute_python_completion("reasoning", "answer = 1"),
            ),
        ),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    assert tuple(message.role for message in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
        AgentProviderRole.ASSISTANT,
        AgentProviderRole.USER,
    )
    assert snapshot.provider_messages[1].content.endswith('[{"text":"message-0"}]')
    assert "answer = 1" in snapshot.provider_messages[2].content
    assert '"text": "message-1"' in snapshot.provider_messages[3].content
    assert tuple(turn.step_id for turn in snapshot.retained_turns) == (
        StepId("step-0"),
    )


def test_completion_reasoning_is_not_replayed_on_its_provider_message() -> None:
    continuity = ModelReasoningContinuity(
        model_id="gpt-5-codex",
        items=[{"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}],
    )
    completion_with_continuity = execute_python_completion(
        "reasoning",
        "answer = 1",
    ).model_copy(update={"reasoning_continuity": continuity})

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(
            AgentGenerationTurn(
                definition=_recorded_front(),
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content='[{"text":"message-0"}]',
                completion=completion_with_continuity,
            ),
        ),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    # `provider_messages` is a plain property that re-renders on every access
    # (`render_agent_provider_messages(self)`), so it is read once here and
    # indexed rather than compared across two separate accesses by identity.
    messages = snapshot.provider_messages
    assistant_message = messages[2]
    assert assistant_message.role == AgentProviderRole.ASSISTANT
    assert assistant_message.reasoning_continuity is None
    # Every other message carries none -- the field is additive and specific
    # to the one assistant message its producing completion attached it to.
    assert all(
        message.reasoning_continuity is None
        for index, message in enumerate(messages)
        if index != 2
    )


def test_missing_completion_produces_consecutive_user_messages() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("step-failed-message"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(
            AgentGenerationTurn(
                definition=_recorded_front(),
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content='[{"text":"message-0"}]',
                completion=None,
            ),
        ),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    assert tuple(message.role for message in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
        AgentProviderRole.USER,
    )
    assert '"text": "step-failed-message"' in snapshot.provider_messages[-1].content


def test_data_plane_includes_persisted_code_history_in_canonical_order() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-2", code_history="[step index=0]\nvalue = 1"),
        run=_run(),
        step_index=StepSeq(2),
        prior_turns=(),
        window_policy=_policy(),
        namespace=_namespace(),
    )

    kinds = tuple(str(section.kind) for section in snapshot.data_plane_sections)

    assert kinds.index("code_history") > kinds.index("context")
    assert tuple(
        section.kind
        for section in data_plane_sections_at(
            snapshot.data_plane_sections, SectionPlacement.DEFINITION
        )
    ) == (AgentDataPlaneSectionKind.CONTEXT, AgentDataPlaneSectionKind.CODE_HISTORY)
    assert "[step index=0]\nvalue = 1" in snapshot.data_plane_content


def test_window_eviction_moves_code_to_data_plane_and_retains_newest_turns() -> None:
    context = _context(
        "mailbox-3", code_history="[step index=0 outcome=completed]\nvalue_0 = 0"
    )
    prior_turns = tuple(
        AgentGenerationTurn(
            definition=_recorded_front(context),
            step_id=StepId(f"step-{index}"),
            step_index=StepSeq(index),
            mailbox_content=f'[{{"text":"mailbox-{index}"}}]',
            completion=_completion(f"completion-{index}"),
        )
        for index in range(3)
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(3),
        prior_turns=prior_turns,
        window_policy=AgentPromptWindowPolicy(
            observation_window=2,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    contents = tuple(message.content for message in snapshot.provider_messages)
    assert tuple(turn.step_id for turn in snapshot.retained_turns) == (
        StepId("step-1"),
        StepId("step-2"),
    )
    assert "[step index=0 outcome=completed]" in snapshot.data_plane_content
    retained_front = snapshot.retained_turns[0].definition
    assert retained_front is not None
    assert contents[1].startswith(
        f"{render_data_plane_sections(retained_front.sections)}\n\n"
    )
    assert "mailbox-1" in contents[1]
    assert contents[2] == "completion-1"
    assert "mailbox-2" in contents[3]
    assert contents[4] == "completion-2"
    assert "mailbox-3" in contents[5]
    assert snapshot.retained_turns == prior_turns[1:]


def test_no_code_failure_stays_as_retained_mailbox_without_code_history() -> None:
    prior_turns = (
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            mailbox_content='[{"text":"initial-request"}]',
            completion=_completion("completion-without-python"),
        ),
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId("step-1"),
            step_index=StepSeq(1),
            mailbox_content='[{"name":"step.failed","error":"missing Python"}]',
            completion=_completion("completion-1"),
        ),
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId("step-2"),
            step_index=StepSeq(2),
            mailbox_content='[{"text":"mailbox-2"}]',
            completion=_completion("completion-2"),
        ),
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("mailbox-3"),
        run=_run(),
        step_index=StepSeq(3),
        prior_turns=prior_turns,
        window_policy=AgentPromptWindowPolicy(
            observation_window=2,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    contents = tuple(message.content for message in snapshot.provider_messages)
    assert tuple(turn.step_id for turn in snapshot.retained_turns) == (
        StepId("step-1"),
        StepId("step-2"),
    )
    assert tuple(
        section.kind
        for section in data_plane_sections_at(
            snapshot.data_plane_sections, SectionPlacement.DEFINITION
        )
    ) == (AgentDataPlaneSectionKind.CONTEXT,)
    retained_front = snapshot.retained_turns[0].definition
    assert retained_front is not None
    assert contents[1].startswith(
        f"{render_data_plane_sections(retained_front.sections)}\n\n"
    )
    assert '"name":"step.failed"' in contents[1]
    assert "missing Python" in contents[1]
    assert sum('"name":"step.failed"' in content for content in contents) == 1
    assert snapshot.retained_turns == prior_turns[1:]


# ---------------------------------------------------------------------------
# The state segment is stated once, then what changed (PROMPT-TAIL-007/009/010)
# ---------------------------------------------------------------------------


def _handle_state(*, session: SessionState) -> HandleStateResult:
    return HandleStateResult(
        kind="ShellSessionHandle",
        identity={},
        reference=ReferenceState.PRESENT,
        session=session,
        summary="",
    )


def _full_generation_turn(snapshot: AgentPromptSnapshot) -> AgentGenerationTurn:
    """Wrap a FULL-form snapshot into the retained turn it would later carry.

    Mirrors what `step_prompt_record` does with a
    committed decision's own recorded FULL snapshot (PROMPT-TAIL-010). For a
    FULL segment, `sections` already is the complete current STATE sections,
    so it doubles as `RetainedStateSegment`'s always-full baseline.
    """

    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.FULL
    assert snapshot.namespace_observation is not None
    step_index = snapshot.current_step_index
    assert step_index is not None
    return AgentGenerationTurn(
        definition=recorded_definition_segment(snapshot),
        step_id=StepId(f"step-{int(step_index)}"),
        step_index=step_index,
        mailbox_content=snapshot.current_mailbox_content,
        completion=None,
        state=RetainedStateSegment(
            rendered_text=render_state_segment_text(snapshot),
            namespace_observation=snapshot.namespace_observation,
            sections=state.sections,
            form=StateSegmentForm.FULL,
        ),
    )


def _changes_generation_turn(snapshot: AgentPromptSnapshot) -> AgentGenerationTurn:
    """Wrap a CHANGES-form snapshot into the retained turn it would later
    carry (APPEND-001): `sections` here is `full_sections` -- the complete
    current STATE sections this Step computed, not the filtered rows its own
    CHANGES segment rendered -- mirroring `step_prompt_record`'s CHANGES branch."""

    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.CHANGES
    assert snapshot.namespace_observation is not None
    step_index = snapshot.current_step_index
    assert step_index is not None
    return AgentGenerationTurn(
        definition=recorded_definition_segment(snapshot),
        step_id=StepId(f"step-{int(step_index)}"),
        step_index=step_index,
        mailbox_content=snapshot.current_mailbox_content,
        completion=None,
        state=RetainedStateSegment(
            rendered_text=render_state_segment_text(snapshot),
            namespace_observation=snapshot.namespace_observation,
            sections=state.full_sections,
            form=StateSegmentForm.CHANGES,
        ),
    )


def _many_variables(count: int, *, step_id: str) -> tuple[AgentDataPlaneVariable, ...]:
    """A namespace-sized Variable set, large enough that a CHANGES segment
    with a handful of changed rows plus its index is genuinely shorter than
    restating every row in full -- the plan's own through-case (an anchor
    holding 40 Variables and 6 Functions)."""

    return tuple(
        AgentDataPlaneVariable(
            public_path=f"v{i}",
            value_type="int",
            bounded_value_excerpt=str(i),
            estimated_bytes=8,
            last_changed_step_id=StepId(step_id),
        )
        for i in range(count)
    )


def _many_functions(count: int, *, step_id: str) -> tuple[AgentDataPlaneFunction, ...]:
    return tuple(
        AgentDataPlaneFunction(
            public_path=f"helper_{i}",
            signature="(x: int) -> int",
            documentation_summary=f"Helper number {i}.",
            is_coroutine=False,
            created_step_id=StepId(step_id),
            last_modified_step_id=StepId(step_id),
        )
        for i in range(count)
    )


def test_one_assignment_renders_changes_with_no_index() -> None:
    """state-changes-since-the-previous-step scenario `one_assignment_one_row`:
    an anchor holding 40 Variables and 6 Functions, one Variable assigned
    since -- the segment is CHANGES, names no index of every current name
    (APPEND-008/009: deleted along with the cumulative-from-anchor shape),
    and the Variables section holds exactly the one assigned row."""

    anchor_namespace = AgentDataPlaneNamespaceObservation(
        functions=_many_functions(6, step_id="step-0"),
        handles=(),
        variables=_many_variables(40, step_id="step-0"),
        variable_memory_total_bytes=40 * 8,
    )
    anchor_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=anchor_namespace,
    )
    anchor_turn = _full_generation_turn(anchor_snapshot)

    changed_namespace = anchor_namespace.model_copy(
        update={
            "variables": tuple(
                AgentDataPlaneVariable(
                    public_path=f"v{i}",
                    value_type="int",
                    bounded_value_excerpt="99" if i == 2 else str(i),
                    estimated_bytes=8,
                    last_changed_step_id=StepId("step-1" if i == 2 else "step-0"),
                )
                for i in range(40)
            )
        }
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(anchor_turn,),
        window_policy=_policy(),
        namespace=changed_namespace,
    )

    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.CHANGES
    text = render_state_segment_text(snapshot)
    assert text.startswith("[State Changes @ Step 1]\n\n")
    assert tuple(
        section.body
        for section in state.sections
        if section.kind is AgentDataPlaneSectionKind.VARIABLES
    ) == ("v2: int = 99",)
    assert all(
        section.kind is not AgentDataPlaneSectionKind.FUNCTIONS
        for section in state.sections
    )


def test_removed_and_externally_changed_rows_are_caught_without_agent_code() -> None:
    kept_variables = _many_variables(40, step_id="step-0")
    anchor_namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="shell",
                handle_type="ShellSessionHandle",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=_handle_state(session=SessionState.OPEN),
            ),
        ),
        variables=(
            *kept_variables,
            AgentDataPlaneVariable(
                public_path="gone",
                value_type="int",
                bounded_value_excerpt="1",
                estimated_bytes=8,
                last_changed_step_id=StepId("step-0"),
            ),
        ),
        variable_memory_total_bytes=8 * (len(kept_variables) + 1),
    )
    anchor_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=anchor_namespace,
    )
    anchor_turn = _full_generation_turn(anchor_snapshot)

    # The shell session died while the Run was parked -- no Agent code ran
    # -- and "gone" was never touched this Step either; both changes are
    # caught by comparing two observations, not a log of Agent writes.
    current_namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="shell",
                handle_type="ShellSessionHandle",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=_handle_state(session=SessionState.CLOSED),
            ),
        ),
        variables=kept_variables,
        variable_memory_total_bytes=8 * len(kept_variables),
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(anchor_turn,),
        window_policy=_policy(),
        namespace=current_namespace,
    )

    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.CHANGES
    text = render_state_segment_text(snapshot)
    assert "gone  # removed" in text
    handles_body = text.split("[Handles]")[1].split("[Variables]")[0]
    (shell_row,) = (
        row for row in handles_body.splitlines() if row.startswith("shell:")
    )
    declaration, _, comment = shell_row.partition("  # ")
    assert declaration == "shell: ShellSessionHandle"
    assert comment.split() == [
        "reference=present",
        f"session={SessionState.CLOSED.value}",
    ]


def test_unchanged_function_emits_no_functions_change_section() -> None:
    unchanged_function = AgentDataPlaneFunction(
        public_path="load_rows",
        signature="() -> list",
        documentation_summary="Load rows.",
        is_coroutine=False,
        created_step_id=StepId("step-2"),
        last_modified_step_id=StepId("step-2"),
    )
    kept_variables = _many_variables(40, step_id="step-2")
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(unchanged_function,),
        handles=(),
        variables=(
            *kept_variables,
            AgentDataPlaneVariable(
                public_path="counter",
                value_type="int",
                bounded_value_excerpt="0",
                estimated_bytes=8,
                last_changed_step_id=StepId("step-2"),
            ),
        ),
        variable_memory_total_bytes=8 * (len(kept_variables) + 1),
    )
    anchor_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=namespace,
    )
    anchor_turn = _full_generation_turn(anchor_snapshot)

    changed_namespace = namespace.model_copy(
        update={
            "variables": (
                *kept_variables,
                AgentDataPlaneVariable(
                    public_path="counter",
                    value_type="int",
                    bounded_value_excerpt="1",
                    estimated_bytes=8,
                    last_changed_step_id=StepId("step-1"),
                ),
            )
        }
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(anchor_turn,),
        window_policy=_policy(),
        namespace=changed_namespace,
    )

    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.CHANGES
    text = render_state_segment_text(snapshot)
    assert all(
        section.kind is not AgentDataPlaneSectionKind.FUNCTIONS
        for section in state.sections
    )
    assert "counter: int = 1" in text.split("[Variables]")[1]


@pytest.mark.parametrize(
    "reason",
    (FullStateReason.NO_ANCHOR,),
)
def test_admission_full_required_overrides_the_renderers_own_choice(
    reason: FullStateReason,
) -> None:
    kept_variables = _many_variables(40, step_id="step-0")
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            *kept_variables,
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt="1",
                estimated_bytes=8,
                last_changed_step_id=StepId("step-0"),
            ),
        ),
        variable_memory_total_bytes=8 * (len(kept_variables) + 1),
    )
    anchor_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=namespace,
    )
    anchor_turn = _full_generation_turn(anchor_snapshot)
    changed_namespace = namespace.model_copy(
        update={
            "variables": (
                *kept_variables,
                AgentDataPlaneVariable(
                    public_path="x",
                    value_type="int",
                    bounded_value_excerpt="2",
                    estimated_bytes=8,
                    last_changed_step_id=StepId("step-1"),
                ),
            )
        }
    )

    # Absent full_required, this Step's own anchor would render CHANGES --
    # confirm that first, so the override below is a real override.
    baseline = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(anchor_turn,),
        window_policy=_policy(),
        namespace=changed_namespace,
    )
    baseline_state = baseline.current_state
    assert baseline_state is not None
    assert baseline_state.form is StateSegmentForm.CHANGES

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(anchor_turn,),
        window_policy=_policy(),
        namespace=changed_namespace,
        full_required=reason,
    )

    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.FULL
    assert state.full_reason is reason


def test_a_single_tiny_change_still_renders_changes_not_full() -> None:
    """FRONT-004 (the-static-front-earns-its-permanence): `build_current_state`
    no longer renders `full_text` or compares it against `changes_text` once
    an anchor and a previous turn exist -- it always returns CHANGES.
    `CHANGES_NOT_SHORTER` is deleted as a *live* selection; this replaces
    `test_changes_form_not_shorter_than_full_falls_back_to_full`, which
    asserted the retired fallback branch on exactly this namespace (a single
    tiny changed Variable, where the index overhead alone used to make the
    CHANGES text at least as long as the FULL text)."""
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt="1",
                estimated_bytes=8,
                last_changed_step_id=StepId("step-0"),
            ),
        ),
        variable_memory_total_bytes=8,
    )
    anchor_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=namespace,
    )
    anchor_turn = _full_generation_turn(anchor_snapshot)

    changed_namespace = namespace.model_copy(
        update={
            "variables": (
                AgentDataPlaneVariable(
                    public_path="x",
                    value_type="int",
                    bounded_value_excerpt="2",
                    estimated_bytes=8,
                    last_changed_step_id=StepId("step-1"),
                ),
            )
        }
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(anchor_turn,),
        window_policy=_policy(),
        namespace=changed_namespace,
    )

    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.CHANGES
    assert state.full_reason is None


def test_jump_evicts_the_anchor_from_the_window_and_forces_full_again() -> None:
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt="1",
                estimated_bytes=8,
                last_changed_step_id=StepId("step-0"),
            ),
        ),
        variable_memory_total_bytes=8,
    )
    anchor_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=namespace,
    )
    anchor_turn = _full_generation_turn(anchor_snapshot)
    later_turn = AgentGenerationTurn(
        definition=_recorded_front(),
        step_id=StepId("step-1"),
        step_index=StepSeq(1),
        mailbox_content='[{"text":"mailbox-1"}]',
        completion=_completion("done"),
    )
    jumped_policy = AgentPromptWindowPolicy(
        observation_window=1,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.JUMPING,
        ceiling=1,
        floor=1,
        replay_retained_calls=False,
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-2"),
        run=_run(),
        step_index=StepSeq(2),
        prior_turns=(anchor_turn, later_turn),
        window_policy=jumped_policy,
        namespace=namespace,
    )

    assert tuple(turn.step_id for turn in snapshot.retained_turns) == (
        StepId("step-1"),
    )
    state = snapshot.current_state
    assert state is not None
    assert state.form is StateSegmentForm.FULL
    assert state.full_reason is FullStateReason.NO_ANCHOR


def _hand_turn(
    step_index: int,
    *,
    form: StateSegmentForm,
    excerpt: str,
) -> AgentGenerationTurn:
    """A retained turn carrying a minimal but real state segment, without a
    full `render_agent_prompt` round trip -- namespace/sections content only
    matters to distinguish one turn's text from another's here."""

    namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt=excerpt,
                estimated_bytes=8,
                last_changed_step_id=StepId(f"step-{step_index}"),
            ),
        ),
        variable_memory_total_bytes=8,
    )
    heading = (
        f"[State @ Step {step_index}]"
        if form is StateSegmentForm.FULL
        else f"[State Changes @ Step {step_index}]"
    )
    return AgentGenerationTurn(
        definition=_recorded_front(),
        step_id=StepId(f"step-{step_index}"),
        step_index=StepSeq(step_index),
        mailbox_content=f'[{{"text":"mailbox-{step_index}"}}]',
        completion=_completion(f"assistant-{step_index}"),
        state=RetainedStateSegment(
            rendered_text=f"{heading}\n\n[Variables]\nx: int = {excerpt}",
            namespace_observation=namespace,
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.VARIABLES,
                    title="Variables",
                    body=f"x: int = {excerpt}",
                    placement=SectionPlacement.STATE,
                ),
            ),
            form=form,
        ),
    )


@pytest.mark.parametrize("window", (0, 1, 2, 4))
@pytest.mark.parametrize("jumping", (False, True))
def test_raw_history_projects_the_same_provider_request_as_live_admission(
    window: int,
    jumping: bool,
) -> None:
    turns = tuple(
        _hand_turn(
            index,
            form=(
                StateSegmentForm.FULL if index in (0, 2) else StateSegmentForm.CHANGES
            ),
            excerpt=str(index),
        )
        for index in range(4)
    )
    live = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-4"),
        run=_run(),
        step_index=StepSeq(4),
        prior_turns=turns,
        window_policy=AgentPromptWindowPolicy(
            observation_window=window,
            code_context_keep_steps=0,
            retained_turn_window_mode=(
                RetainedTurnWindowMode.JUMPING
                if jumping
                else RetainedTurnWindowMode.BOUNDED
            ),
            ceiling=4 if jumping else None,
            floor=1 if jumping else None,
            replay_retained_calls=False,
        ),
        namespace=_namespace_with_x("3", "step-3"),
    )
    raw = live.model_copy(update={"retained_turns": turns})

    assert raw.provider_messages == live.provider_messages
    assert raw.retained_turns == turns


def test_a_changes_turn_newer_than_a_full_turn_is_never_the_anchor() -> None:
    """scenario `a_changes_turn_is_not_an_anchor`: a retained FULL turn at
    Step 3 and a retained CHANGES turn at Step 4, both carrying segments --
    the anchor is Step 3, full_required is not NO_ANCHOR, and both turns
    keep their own recorded segment verbatim in Step 5's snapshot."""

    full_turn = _hand_turn(3, form=StateSegmentForm.FULL, excerpt="3")
    changes_turn = _hand_turn(4, form=StateSegmentForm.CHANGES, excerpt="4")

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-5"),
        run=_run(),
        step_index=StepSeq(5),
        prior_turns=(full_turn, changes_turn),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    state = snapshot.current_state
    assert state is not None
    assert state.full_reason is not FullStateReason.NO_ANCHOR
    assert snapshot.retained_turns[0].step_index == StepSeq(3)
    assert snapshot.retained_turns[0].state is not None
    assert (
        snapshot.retained_turns[0].state.rendered_text == full_turn.state.rendered_text
    )
    assert snapshot.retained_turns[1].step_index == StepSeq(4)
    assert snapshot.retained_turns[1].state is not None
    assert (
        snapshot.retained_turns[1].state.rendered_text
        == changes_turn.state.rendered_text
    )


def _namespace_with_x(excerpt: str, step_id: str) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt=excerpt,
                estimated_bytes=8,
                last_changed_step_id=StepId(step_id),
            ),
        ),
        variable_memory_total_bytes=8,
    )


def test_a_mid_cycle_full_becomes_the_new_anchor() -> None:
    """scenario `a_mid_cycle_full_becomes_the_new_anchor`: no jump between
    Steps 20 and 26, and Step 24 rendered FULL (hand-built here; a live
    render can no longer reach FULL this way once an anchor and a previous
    turn exist -- FRONT-004, the-static-front-earns-its-permanence, deleted
    that live comparison) -- Step 26's admission clears Steps 20-23 and keeps
    24 and 25 verbatim, a direct consequence of the one anchor-by-form rule
    rather than a second mechanism for a full state landing mid-cycle."""

    turns = (
        _hand_turn(20, form=StateSegmentForm.FULL, excerpt="20"),
        _hand_turn(21, form=StateSegmentForm.CHANGES, excerpt="21"),
        _hand_turn(22, form=StateSegmentForm.CHANGES, excerpt="22"),
        _hand_turn(23, form=StateSegmentForm.CHANGES, excerpt="23"),
        _hand_turn(24, form=StateSegmentForm.FULL, excerpt="24"),
        _hand_turn(25, form=StateSegmentForm.CHANGES, excerpt="25"),
    )
    wide_window = AgentPromptWindowPolicy(
        observation_window=16,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )

    # x is unchanged since Step 25: the segment is genuinely CHANGES, always
    # the live outcome now that build_current_state performs no comparison.
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-26"),
        run=_run(),
        step_index=StepSeq(26),
        prior_turns=turns,
        window_policy=wide_window,
        namespace=_namespace_with_x("25", "step-25"),
    )

    cleared = snapshot.retained_turns[:4]
    kept = snapshot.retained_turns[4:]
    assert tuple(int(turn.step_index) for turn in cleared) == (20, 21, 22, 23)
    assert all(turn.state is None for turn in cleared)
    assert tuple(int(turn.step_index) for turn in kept) == (24, 25)
    assert kept[0].state is not None
    assert kept[0].state.rendered_text == turns[4].state.rendered_text
    assert kept[1].state is not None
    assert kept[1].state.rendered_text == turns[5].state.rendered_text
    state = snapshot.current_state
    assert state is not None
    assert state.full_reason is not FullStateReason.NO_ANCHOR


def test_clearing_persists_across_a_later_step_with_no_new_jump() -> None:
    """scenario `clearing_persists_across_later_steps`: two Steps after the
    mid-cycle full state above, with no new jump, Steps 20-23 are still
    cleared in that later Step's own snapshot -- recomputed fresh from its
    own window and anchor scan, not from any fact recorded when Step 24
    first cleared them (APPEND-002's central adversarial case: a clearing
    act performed only once, at the Step that first calls for it, would
    silently un-clear on this very re-derivation)."""

    turns = (
        _hand_turn(20, form=StateSegmentForm.FULL, excerpt="20"),
        _hand_turn(21, form=StateSegmentForm.CHANGES, excerpt="21"),
        _hand_turn(22, form=StateSegmentForm.CHANGES, excerpt="22"),
        _hand_turn(23, form=StateSegmentForm.CHANGES, excerpt="23"),
        _hand_turn(24, form=StateSegmentForm.FULL, excerpt="24"),
        _hand_turn(25, form=StateSegmentForm.CHANGES, excerpt="25"),
    )
    wide_window = AgentPromptWindowPolicy(
        observation_window=16,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )
    step_26_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-26"),
        run=_run(),
        step_index=StepSeq(26),
        prior_turns=turns,
        window_policy=wide_window,
        namespace=_namespace_with_x("25", "step-25"),
    )
    step_26_state = step_26_snapshot.current_state
    assert step_26_state is not None
    assert step_26_state.form is StateSegmentForm.CHANGES
    turn_26 = _changes_generation_turn(step_26_snapshot)

    # Step 27: one further ordinary Step, no jump, appended after Step 26.
    later_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-27"),
        run=_run(),
        step_index=StepSeq(27),
        prior_turns=(*turns, turn_26),
        window_policy=wide_window,
        namespace=_namespace_with_x("25", "step-25"),
    )

    cleared = later_snapshot.retained_turns[:4]
    kept = later_snapshot.retained_turns[4:]
    assert tuple(int(turn.step_index) for turn in cleared) == (20, 21, 22, 23)
    assert all(turn.state is None for turn in cleared)
    assert tuple(int(turn.step_index) for turn in kept) == (24, 25, 26)
    assert all(turn.state is not None for turn in kept)


def _provider_text(snapshot: AgentPromptSnapshot) -> str:
    return "\n\n".join(
        content
        for message in snapshot.provider_messages
        for content in (message.content,)
        if isinstance(content, str)
    )


def test_every_retained_turns_own_segment_renders_verbatim_whatever_its_form() -> None:
    """APPEND-001/scenario `a_changes_turn_is_retained_verbatim`: a retained
    CHANGES turn keeps its own recorded state text exactly as its own turn
    with no jump between them, and both remain a byte prefix relationship --
    unlike before this change, where only a FULL turn's segment survived."""

    kept_variables = _many_variables(40, step_id="step-0")
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            *kept_variables,
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt="1",
                estimated_bytes=8,
                last_changed_step_id=StepId("step-0"),
            ),
        ),
        variable_memory_total_bytes=8 * (len(kept_variables) + 1),
    )
    full_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-0"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_policy(),
        namespace=namespace,
    )
    full_turn = _full_generation_turn(full_snapshot)

    changed_namespace = namespace.model_copy(
        update={
            "variables": (
                *kept_variables,
                AgentDataPlaneVariable(
                    public_path="x",
                    value_type="int",
                    bounded_value_excerpt="2",
                    estimated_bytes=8,
                    last_changed_step_id=StepId("step-1"),
                ),
            )
        }
    )
    step_one_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(full_turn,),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=changed_namespace,
    )
    step_one_state = step_one_snapshot.current_state
    assert step_one_state is not None
    assert step_one_state.form is StateSegmentForm.CHANGES
    changes_turn = _changes_generation_turn(step_one_snapshot)

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-2"),
        run=_run(),
        step_index=StepSeq(2),
        prior_turns=(full_turn, changes_turn),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=changed_namespace,
    )

    provider_text = _provider_text(snapshot)
    assert full_turn.state is not None
    assert full_turn.state.rendered_text in provider_text
    assert changes_turn.state is not None
    assert changes_turn.state.rendered_text in provider_text
    assert provider_text.count("[State @ Step 0]") == 1
    assert provider_text.count("[State Changes @ Step 1]") == 1

    # No jump between Step 1 and Step 2: Step 1's complete Provider message
    # list is a byte prefix of Step 2's (APPEND-004).
    earlier = step_one_snapshot.provider_messages
    later = snapshot.provider_messages
    assert later[: len(earlier)] == earlier


def _namespace_with_one_variable() -> AgentDataPlaneNamespaceObservation:
    """A namespace whose FULL state segment renders non-empty text, needed
    wherever a fixture wraps its snapshot into a retained turn via
    `_full_generation_turn` (`RetainedStateSegment.rendered_text` forbids an
    empty string, which `_namespace()`'s genuinely empty state would produce
    here, unlike in a test that never wraps the snapshot into a turn)."""

    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            AgentDataPlaneVariable(
                public_path="x",
                value_type="int",
                bounded_value_excerpt="1",
                estimated_bytes=8,
                last_changed_step_id=StepId("step-12"),
            ),
        ),
        variable_memory_total_bytes=8,
    )


def _definition_generation_turn(snapshot: AgentPromptSnapshot) -> AgentGenerationTurn:
    """Wrap a rendered snapshot into the retained turn it would later carry,
    including its front (APPEND-012), mirroring `step_prompt_record.recorded_definition_segment` alongside `_full_generation_turn`'s or
    `_changes_generation_turn`'s own `.state` -- whichever form this Step's
    own segment actually had."""

    state = snapshot.current_state
    assert state is not None
    turn = (
        _full_generation_turn(snapshot)
        if state.form is StateSegmentForm.FULL
        else _changes_generation_turn(snapshot)
    )
    assert snapshot.context_prefix is not None
    return turn.model_copy(
        update={
            "definition": RetainedDefinitionSegment(
                static_prompt_content=snapshot.static_prompt_content,
                capability_instruction=snapshot.capability_instruction,
                capabilities=snapshot.capabilities,
                sections=snapshot.context_prefix.sections,
            )
        }
    )


def test_a_capability_activated_mid_cycle_does_not_move_the_front() -> None:
    """scenario `a_skill_activated_mid_cycle_does_not_move_the_front`: no
    floor advance between Steps 12 and 13, and a capability (as a Plugin
    activation would add) arrives during Step 12 -- Step 13's system message
    and definition segment are byte-identical to Step 12's rather than
    picking up the new capability, because the front is only rebuilt at a
    floor advance (APPEND-012)."""

    namespace = _namespace_with_one_variable()
    baseline_context = _context("message-12")
    step_12 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=baseline_context,
        run=_run(),
        step_index=StepSeq(12),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )
    turn_12 = _definition_generation_turn(step_12)

    activated_context = baseline_context.model_copy(
        update={
            "definition": baseline_context.definition.model_copy(
                update={
                    "capabilities": (
                        *baseline_context.definition.capabilities,
                        AgentCapability(
                            kind="module",
                            name="new_plugin",
                            description="Freshly activated.",
                        ),
                    )
                }
            )
        }
    )
    step_13 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=activated_context,
        run=_run(),
        step_index=StepSeq(13),
        prior_turns=(turn_12,),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )

    assert step_13.static_prompt_content == step_12.static_prompt_content
    assert step_13.capabilities == step_12.capabilities
    assert step_13.context_prefix is not None
    assert step_12.context_prefix is not None
    assert step_13.context_prefix.sections == step_12.context_prefix.sections
    earlier = step_12.provider_messages
    later = step_13.provider_messages
    assert later[: len(earlier)] == earlier


def test_a_dropped_signed_contract_leaves_the_capabilities_block() -> None:
    """A signed tool the admitted catalog drops is not taught by the retained
    front. This admission renders the capabilities block from the live catalog
    and does not append a second copy. A module that remains keeps its signed
    methods."""

    namespace = _namespace_with_one_variable()
    window = AgentPromptWindowPolicy(
        observation_window=32,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )
    create = AgentCapabilityMember(
        kind=AgentCapabilityMemberKind.TOOL,
        name="create",
        signature="async def agents.create(goal: str) -> AgentHandle",
        description="Create a child.",
        catalog_signed=True,
    )
    result = AgentCapabilityMember(
        kind=AgentCapabilityMemberKind.METHOD,
        name="result",
        signature="async def result(self) -> str",
        description="Read the goal value.",
        catalog_signed=True,
    )
    shown_agents = AgentCapability(
        kind="module",
        name="agents",
        description="Coordinate Agents.",
        members=(
            create,
            AgentCapabilityMember(
                kind=AgentCapabilityMemberKind.HANDLE,
                name="AgentHandle",
                members=(result,),
            ),
        ),
    )
    hidden_agents = shown_agents.model_copy(
        update={"members": shown_agents.members[1:]}
    )
    baseline = _context("message-12")
    shown_context = baseline.model_copy(
        update={
            "definition": baseline.definition.model_copy(
                update={
                    "capabilities": (
                        *baseline.definition.capabilities,
                        shown_agents,
                    )
                }
            )
        }
    )
    shown = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=shown_context,
        run=_run(),
        step_index=StepSeq(12),
        prior_turns=(),
        window_policy=window,
        namespace=namespace,
    )
    hidden_context = shown_context.model_copy(
        update={
            "definition": shown_context.definition.model_copy(
                update={
                    "capabilities": tuple(
                        hidden_agents if item.name == "agents" else item
                        for item in shown_context.definition.capabilities
                    )
                }
            )
        }
    )
    hidden = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=hidden_context,
        run=_run(),
        step_index=StepSeq(13),
        prior_turns=(_definition_generation_turn(shown),),
        window_policy=window,
        namespace=namespace,
    )

    assert "async def agents.create(goal: str)" in shown.static_prompt_content
    assert "agents.create" not in hidden.static_prompt_content
    assert "async def result(self)" in hidden.static_prompt_content
    assert hidden.definition_change_pending is False
    assert hidden.provider_messages[0].content == hidden.static_prompt_content
    assert "Definition Changes" not in "".join(
        message.content for message in hidden.provider_messages
    )


def test_the_front_absorbs_a_mid_cycle_change_only_at_the_jump() -> None:
    """scenario `the_front_absorbs_it_at_the_jump`: the capability that
    arrived mid-cycle above is picked up once the floor advances -- a jump
    is modeled by starting the next Step's retained turns empty, exactly as
    an evicting window would leave them."""

    namespace = _namespace_with_one_variable()
    baseline_context = _context("message-12")
    step_12 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=baseline_context,
        run=_run(),
        step_index=StepSeq(12),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )
    turn_12 = _definition_generation_turn(step_12)
    activated_context = baseline_context.model_copy(
        update={
            "definition": baseline_context.definition.model_copy(
                update={
                    "capabilities": (
                        *baseline_context.definition.capabilities,
                        AgentCapability(
                            kind="module",
                            name="new_plugin",
                            description="Freshly activated.",
                        ),
                    )
                }
            )
        }
    )
    step_13 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=activated_context,
        run=_run(),
        step_index=StepSeq(13),
        prior_turns=(turn_12,),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )
    assert step_13.capabilities == step_12.capabilities
    # scenario `a_skill_activated_mid_cycle_does_not_move_the_front`'s other
    # half (APPEND-012, relaxed timing): Step 13 -- the Step after the one
    # the capability landed on -- carries one coarse pending-change notice,
    # naming no field-level detail.
    assert step_13.definition_change_pending is True

    # Step 20: a jump. No prior turns survive, so the front rebuilds fresh
    # from the now-live capability set and absorbs it.
    step_20 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=activated_context,
        run=_run(),
        step_index=StepSeq(20),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )
    assert step_20.capabilities == activated_context.definition.capabilities
    # scenario `the_front_absorbs_it_at_the_jump`: the rebuild already
    # carries the change, so no separate notice is posted.
    assert step_20.definition_change_pending is False


def test_an_unchanged_front_posts_no_pending_notice() -> None:
    """scenario `a_matching_front_posts_nothing`: no contribution, Skill,
    Plugin or mount change between Steps 12 and 13 -- the freshly
    recomputed front matches the retained recording exactly, and Step 13
    posts nothing, even though the comparison runs on every Step that
    reuses the front."""

    namespace = _namespace_with_one_variable()
    context = _context("message-12")
    step_12 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(12),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )
    turn_12 = _definition_generation_turn(step_12)

    step_13 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-13"),
        run=_run(),
        step_index=StepSeq(13),
        prior_turns=(turn_12,),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )

    assert step_13.definition_change_pending is False
    assert step_13.static_prompt_content == step_12.static_prompt_content


def test_a_model_change_is_not_repeated_or_reported_as_removed() -> None:
    """A model-change notice is neither repeated nor reported as removed."""

    namespace = _namespace_with_one_variable()
    context = _context("message-12")
    step_12 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(12),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
        invocation=InvocationBoundary(
            trigger=InvocationTrigger(kind=InvocationTriggerKind.CALLER),
            model="model-b",
            previous_model="model-a",
        ),
    )
    turn_12 = _definition_generation_turn(step_12)

    step_13 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-13"),
        run=_run(),
        step_index=StepSeq(13),
        prior_turns=(turn_12,),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )

    assert step_13.definition_change_pending is False
    assert step_13.static_prompt_content == step_12.static_prompt_content
    # [Invocation] is a notice about the boundary Step: the next Step's
    # state segment neither restates it nor reports it removed.
    assert step_13.current_state is not None
    assert step_13.current_state.sections == ()
    assert AgentDataPlaneSectionKind.INVOCATION not in {
        section.kind for section in step_13.current_state.sections
    }


def test_a_pending_notice_repeats_while_the_drift_persists() -> None:
    """The comparison is recomputed fresh on every admission, from the
    retained recording alone -- not a one-time fact -- so a drift that is
    still unresolved two Steps after it landed is still reported, exactly
    as the state-segment clearing rule (APPEND-002) is recomputed rather
    than performed once."""

    namespace = _namespace_with_one_variable()
    baseline_context = _context("message-12")
    step_12 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=baseline_context,
        run=_run(),
        step_index=StepSeq(12),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=32,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
    )
    turn_12 = _definition_generation_turn(step_12)
    activated_context = baseline_context.model_copy(
        update={
            "definition": baseline_context.definition.model_copy(
                update={
                    "capabilities": (
                        *baseline_context.definition.capabilities,
                        AgentCapability(
                            kind="module",
                            name="new_plugin",
                            description="Freshly activated.",
                        ),
                    )
                }
            )
        }
    )
    wide_window = AgentPromptWindowPolicy(
        observation_window=32,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )
    step_13 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=activated_context,
        run=_run(),
        step_index=StepSeq(13),
        prior_turns=(turn_12,),
        window_policy=wide_window,
        namespace=namespace,
    )
    assert step_13.definition_change_pending is True
    turn_13 = _definition_generation_turn(step_13)

    step_14 = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=activated_context,
        run=_run(),
        step_index=StepSeq(14),
        prior_turns=(turn_12, turn_13),
        window_policy=wide_window,
        namespace=namespace,
    )
    assert step_14.definition_change_pending is True
    assert step_14.static_prompt_content == step_12.static_prompt_content


@pytest.mark.parametrize("offset", (-1, 1))
def test_another_prompt_contract_is_refused(offset: int) -> None:
    snapshot = _cache_snapshot(())
    payload = snapshot.model_dump(mode="json")
    payload["contract_version"] = snapshot.contract_version + offset
    with pytest.raises(ValueError):
        AgentPromptSnapshot.model_validate(payload)
