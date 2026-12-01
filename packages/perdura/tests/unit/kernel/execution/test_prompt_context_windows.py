"""Mailbox projection budget, media pressure, and stable-prefix behavior.

Covers AGENT-PROMPT-SALVAGE-007, -008 and -017 against the current public
Prompt, Message-projection and compaction boundaries.
"""

from __future__ import annotations

import ast

from helpers.long_context_history import long_context
from helpers.recorded_prompt_histories import capture_definition
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSectionKindValue,
    AgentDataPlaneSkill,
    AgentDataPlaneVariable,
    AgentDefinition,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.data_plane import HOST_DATA_PLANE_OWNER
from perdura.abi.plugin.media_models import MediaDisplayIntent, MediaInputRef
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import (
    CommunicationMessagePresentation,
    DurableCommunicationMessageProjection,
    communication_message_guide,
)
from perdura.kernel.context.change import CONTEXT_CHANGED, ContextChanged
from perdura.kernel.context.change_transform import ContextChangedPresentation
from perdura.kernel.context.work.messages import WORK_COMPLETED, WORK_STARTED
from perdura.kernel.context.work.models import WorkCompleted, WorkStarted
from perdura.kernel.context.work.transform import work_change_lines
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_variables_section,
)
from perdura.kernel.execution.code_history import CodeHistoryEntry, CodeHistoryState
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionRequest,
)
from perdura.kernel.execution.code_history_state import (
    code_history_compactable_source,
)
from perdura.kernel.execution.compactable_prefix import (
    build_compaction_request,
    plan_compactable_prefix,
)
from perdura.kernel.execution.invocation_boundary import (
    InvocationBoundary,
    InvocationTrigger,
    InvocationTriggerKind,
)
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.execution.variable_memory import OVERSIZED_RESIDENT_VARIABLE_BYTES
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict

# Sections are identified by `kind`, never by their rendered header: a
# contribution's rendered title is its declared title alone (no owner). The
# tuple is ordered definition sections first, so the segment a section lands
# in and the position it renders at are one fact rather than two.
_DEFINITION_SECTIONS = (
    AgentDataPlaneSectionKind.CONTEXT,
    AgentDataPlaneSectionKind.CODE_HISTORY,
)
_STATE_SECTIONS = (
    AgentDataPlaneSectionKind.INSTRUCTIONS,
    AgentDataPlaneSectionKind.MEMORY_INDEX,
    AgentDataPlaneSectionKind.HANDLES,
    AgentDataPlaneSectionKind.FUNCTIONS,
    AgentDataPlaneSectionKind.VARIABLES,
)
_DECLARED_SECTION_ORDER = (*_DEFINITION_SECTIONS, *_STATE_SECTIONS)
_CALLER_BOUNDARY = InvocationBoundary(
    trigger=InvocationTrigger(kind=InvocationTriggerKind.CALLER)
)


class _MailboxPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


def _run(
    description: str = "Prompt behavior",
) -> RunRecord:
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
                component_id=RuntimeComponentId("test:window"),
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
    variable_excerpt: str = "{}",
    code_history: str | None = None,
    arguments_excerpt: str | None = None,
    return_shape_excerpt: str | None = None,
) -> AgentDataPlane:
    return AgentDataPlane(
        context=AgentDataPlaneContext(
            context_id=_run().invocation.context_id,
            goal=goal,
            arguments_excerpt=arguments_excerpt,
            return_shape_excerpt=return_shape_excerpt,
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
                    # The placement the host's own declaration states, so this
                    # fixture exercises the segment production puts it in.
                    placement=SectionPlacement.STATE,
                ),
            )
        ),
        code_history=code_history,
        timezone_policy=TimezonePolicy(),
    )


def _namespace(
    *,
    handle_session: SessionState = SessionState.OPEN,
    variable_excerpt: str = "{}",
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="me.dashboard",
                handle_type="UserChannelHandle",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=HandleStateResult(
                    kind="dashboard",
                    identity={
                        "context_id": _run().invocation.context_id,
                        "channel_id": "dashboard-1",
                        "endpoint_id": "dashboard:1",
                    },
                    reference=ReferenceState.PRESENT,
                    session=handle_session,
                    summary=f"dashboard handle is present,{handle_session.value}",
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
    messages: tuple[AgentVisibleMessage, ...],
) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",),
        ),
        data_plane=data_plane,
        visible_messages=messages,
    )


def _window(observation_window: int = 10) -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=observation_window,
        code_context_keep_steps=1,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


def _posted(message_id: str, text: str, *, sender: str, channel: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:mailbox"),
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId(channel),
            sender_endpoint_id=EndpointId(sender),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=(),
        ),
    )


def _work_message(message_id: str, work_item_id: str, *, started: bool) -> Message:
    name = WORK_STARTED if started else WORK_COMPLETED
    data: BaseModel = (
        WorkStarted(work_item_id=WorkItemId(work_item_id))
        if started
        else WorkCompleted(work_item_id=WorkItemId(work_item_id))
    )
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:work"),
            ),
            at=OccurredAt(1.0),
        ),
        data=data,
    )


def _view(messages: tuple[Message, ...]) -> AgentViewContext:
    del messages
    return AgentViewContext()


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-007: mailbox structured projection and budget
# ---------------------------------------------------------------------------


def test_mailbox_projection_preserves_identity_order_and_typed_portions() -> None:
    messages = (
        _posted("m-1", "first", sender="context:context-a", channel="chan-1"),
        _posted("m-2", "second", sender="context:context-b", channel="chan-1"),
    )
    transform = CommunicationMessagePresentation()
    view = _view(messages)
    guides = tuple(communication_message_guide(message, view) for message in messages)
    visible = tuple(transform(message, view) for message in messages)

    assert tuple(projected.data["content"]["text"] for projected in visible) == (
        "first",
        "second",
    )
    for projected, source in zip(visible, messages, strict=True):
        typed = DurableCommunicationMessageProjection.model_validate(projected.data)
        posted = MessagePosted.model_validate(source.data)
        assert typed.content == posted.content
        assert typed.attachments == ()
        assert typed.parent_preview is None
    assert guides == ((), ())


def test_mailbox_projection_keeps_internal_transport_state_out_of_agent_content() -> (
    None
):
    messages = (_posted("m-1", "hello", sender="context:context-a", channel="chan-1"),)
    transform = CommunicationMessagePresentation()
    view = _view(messages)
    visible = transform(messages[0], view)

    projected = DurableCommunicationMessageProjection.model_validate(visible.data)
    assert projected.content == TextMessageContent(
        kind=MessageContentKind.TEXT, text="hello"
    )
    assert projected.attachments == ()
    assert projected.parent_preview is None
    posted = MessagePosted.model_validate(messages[0].data)
    transport_identities = (
        str(messages[0].meta.id),
        str(posted.channel_id),
        str(posted.sender_endpoint_id),
    )
    assert all(identity not in str(visible.data) for identity in transport_identities)


def _rendered_mailbox(messages: tuple[AgentVisibleMessage, ...]) -> str:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), messages),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    return snapshot.current_mailbox_content


def _joined_text_content(messages: tuple[AgentProviderMessage, ...]) -> str:
    """Join provider message text content.

    These fixtures never attach media, so ``AgentProviderMessage.content`` is
    always the plain-text collapse rather than the block-tuple form; the
    assertion documents that assumption instead of silently dropping a
    non-text message if one ever appears.
    """
    contents = tuple(message.content for message in messages)
    assert all(isinstance(content, str) for content in contents)
    return "\n".join(content for content in contents if isinstance(content, str))


def test_mailbox_section_defers_overflow_items_with_explicit_truncation() -> None:
    bodies = tuple(f"BODY{index:03d}" + "y" * 12_000 for index in range(64))
    messages = tuple(_visible(f"m-{index}", body) for index, body in enumerate(bodies))

    within_budget = _rendered_mailbox(messages[:1])
    assert bodies[0][:64] in within_budget
    assert bodies[0][-64:] in within_budget

    rendered = _rendered_mailbox(messages)
    present = tuple(
        index
        for index in range(len(bodies))
        if f"me.mailbox[0][{index}]" in rendered.splitlines()
    )
    assert 0 < len(present) < len(bodies)
    assert len(rendered) <= 48_000

    omission_line = rendered.splitlines()[-1]
    first_omitted = next(i for i in range(len(bodies)) if i not in present)
    assert omission_line.startswith("# ")
    assert f"me.mailbox[0][{first_omitted}]" in omission_line


def test_mailbox_projection_keeps_independent_data_and_allows_empty_object() -> None:
    state = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    work = state.work.items[0]
    messages = (
        _work_message("g-1", str(work.work_item_id), started=True),
        _work_message("g-2", str(work.work_item_id), started=False),
    )
    transform = ContextChangedPresentation()
    visible = tuple(
        transform(
            Message(
                meta=message.meta.model_copy(update={"name": CONTEXT_CHANGED}),
                data=ContextChanged(lines=work_change_lines((message,), state.work)),
            ),
            AgentViewContext(),
        )
        for message in messages
    )

    assert tuple(item.data["lines"][0]["goal"] for item in visible) == (
        work.goal,
        work.goal,
    )
    assert tuple(item.data["lines"][0]["transition"] for item in visible) == (
        "started",
        "completed",
    )
    empty = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("empty"),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:mailbox"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={},
    )
    assert empty.data == {}
    assert empty.guide == ()


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-008: media redaction and context pressure
# ---------------------------------------------------------------------------


def test_a_media_input_reference_carries_metadata_not_bytes() -> None:
    reference = MediaInputRef(
        path="workspace/scan.pdf",
        filename="scan.pdf",
        media_type="application/pdf",
        sha256="a" * 64,
        source_path="workspace/scan.pdf",
        page=2,
        page_count=7,
        display_intent=MediaDisplayIntent.AUTO,
    )
    assert reference.page == 2
    assert reference.page_count == 7
    assert reference.path == "workspace/scan.pdf"
    assert reference.sha256 == "a" * 64
    with_embedded_body = MediaInputRef.model_validate(
        {**reference.model_dump(mode="python"), "bytes": b"embedded media payload"}
    )
    assert with_embedded_body.model_dump(mode="json") == reference.model_dump(
        mode="json"
    )


def test_evicted_turns_contribute_no_retained_media_content() -> None:
    prior = tuple(
        AgentGenerationTurn(
            definition=capture_definition(
                context=_context(_data_plane(), (_visible("recorded", "recorded"),)),
                run=_run(),
                namespace=_namespace(),
                run_started_at=OccurredAt(100.0),
            ),
            step_id=StepId(f"step-{index}"),
            step_index=StepSeq(index),
            mailbox_content=f"media_ref://evicted-{index}",
            completion=None,
        )
        for index in range(3)
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("current", "current mailbox"),)),
        run=_run(),
        step_index=StepSeq(3),
        prior_turns=prior,
        window_policy=_window(observation_window=1),
        namespace=_namespace(),
    )

    joined = _joined_text_content(snapshot.provider_messages)
    evicted_media = tuple(turn.mailbox_content for turn in prior[:-1])
    assert all(content not in joined for content in evicted_media)
    assert prior[-1].mailbox_content in joined
    assert tuple(turn.step_id for turn in snapshot.retained_turns) == (
        StepId("step-2"),
    )


def _code_history_state(entries: int) -> CodeHistoryState:
    return CodeHistoryState(
        raw_tail=tuple(
            CodeHistoryEntry(
                step_id=StepId(f"code-{index}"),
                step_index=StepSeq(index),
                canonical_code=f"value_{index} = {'9' * 400}\n",
                terminal_outcome=StepTerminalKind.COMPLETED,
            )
            for index in range(entries)
        )
    )


def test_control_plane_eviction_preserves_whole_turns_and_selects_one_prefix() -> None:
    prior = tuple(
        AgentGenerationTurn(
            definition=capture_definition(
                context=_context(_data_plane(), (_visible("recorded", "recorded"),)),
                run=_run(),
                namespace=_namespace(),
                run_started_at=OccurredAt(100.0),
            ),
            step_id=StepId(f"step-{index}"),
            step_index=StepSeq(index),
            mailbox_content=f"complete-mailbox-{index}",
            completion=ModelCompletion(
                content=f"assistant-{index}",
                usage=UsageMetrics(),
                finish_reason="stop",
            ),
        )
        for index in range(4)
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("current", "now"),)),
        run=_run(),
        step_index=StepSeq(4),
        prior_turns=prior,
        window_policy=_window(observation_window=2),
        namespace=_namespace(),
    )

    assert snapshot.retained_turns == prior[-2:]
    assert all(
        turn.mailbox_content == f"complete-mailbox-{int(turn.step_index)}"
        for turn in snapshot.retained_turns
    )

    request = _compaction_request(_code_history_state(4))
    assert isinstance(request, CodeHistoryCompactionRequest)
    assert int(request.plan.source_step_range.end_step_index) == 2


def _compaction_request(state: CodeHistoryState) -> CodeHistoryCompactionRequest:
    source = code_history_compactable_source(state)
    plan = plan_compactable_prefix(source, keep_steps=1)
    assert plan is not None
    return build_compaction_request(source, plan=plan)


def test_compression_request_uses_the_ordinary_prompt_pipeline() -> None:
    request = _compaction_request(_code_history_state(4))
    assert request is not None
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            _data_plane(code_history="evicted code history"),
            (_visible("current", "unrelated mailbox fact"),),
        ),
        run=_run(),
        step_index=StepSeq(4),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    provider_text = _joined_text_content(snapshot.provider_messages)

    assert "[Code History]" in provider_text
    assert request.plan.source_step_range.start_step_index == StepSeq(0)
    assert snapshot.static_prompt_content == ("Follow the committed context.")
    assert tuple(message.role for message in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
    )


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-017: stable prefix properties
# ---------------------------------------------------------------------------


def _section_kinds(
    snapshot: AgentPromptSnapshot,
) -> tuple[AgentDataPlaneSectionKindValue, ...]:
    return tuple(
        section.kind
        for section in snapshot.data_plane_sections
        if section.kind in _DECLARED_SECTION_ORDER
    )


@settings(max_examples=25)
@given(
    handle_session=st.sampled_from(tuple(SessionState)),
    variable_excerpt=st.text(min_size=1, max_size=16),
)
def test_definition_sections_never_sort_after_state_sections(
    handle_session: SessionState,
    variable_excerpt: str,
) -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            _data_plane(variable_excerpt=variable_excerpt),
            (_visible("m", "tail"),),
        ),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(handle_session=handle_session),
    )
    sections = _section_kinds(snapshot)

    declared_positions = tuple(_DECLARED_SECTION_ORDER.index(kind) for kind in sections)
    assert declared_positions == tuple(sorted(declared_positions))
    assert len(sections) == len(set(sections))
    definition_indexes = [
        index for index, kind in enumerate(sections) if kind in _DEFINITION_SECTIONS
    ]
    state_indexes = [
        index for index, kind in enumerate(sections) if kind in _STATE_SECTIONS
    ]
    assert definition_indexes and state_indexes
    assert max(definition_indexes) < min(state_indexes)


@settings(max_examples=25)
@given(
    variable_excerpt=st.text(min_size=1, max_size=16),
    tail=st.text(min_size=1, max_size=16),
)
def test_stable_prefix_is_byte_identical_across_volatile_only_changes(
    variable_excerpt: str,
    tail: str,
) -> None:
    baseline = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("m0", "base"),)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    changed = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            _data_plane(variable_excerpt=variable_excerpt),
            (_visible("m1", tail),),
        ),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert baseline.static_prompt_content == changed.static_prompt_content
    baseline_prefix = agent_prompt_cache_prefix(baseline)
    changed_prefix = agent_prompt_cache_prefix(changed)
    if baseline_prefix is None or changed_prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert baseline_prefix.directive.fingerprint == changed_prefix.directive.fingerprint
    baseline_user = baseline.provider_messages[1].content
    changed_user = changed.provider_messages[1].content
    assert isinstance(baseline_user, str)
    assert isinstance(changed_user, str)
    assert (
        baseline_user[: baseline_prefix.directive.content_characters]
        == (changed_user[: changed_prefix.directive.content_characters])
    )


def test_prefix_identity_changes_when_stable_content_actually_changes() -> None:
    baseline = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("m", "tail"),)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    changed_goal = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            _data_plane(goal="a different goal"), (_visible("m", "tail"),)
        ),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    changed_run = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("m", "tail"),)),
        run=_run(description="a different description"),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    baseline_cache_prefix = agent_prompt_cache_prefix(baseline)
    changed_goal_prefix = agent_prompt_cache_prefix(changed_goal)
    changed_run_prefix = agent_prompt_cache_prefix(changed_run)
    if any(
        prefix is None
        for prefix in (
            baseline_cache_prefix,
            changed_goal_prefix,
            changed_run_prefix,
        )
    ):
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert baseline_cache_prefix is not None
    assert changed_goal_prefix is not None
    assert changed_run_prefix is not None
    assert (
        changed_goal_prefix.directive.fingerprint
        != baseline_cache_prefix.directive.fingerprint
    )
    # A Run's own lines are no part of the Context prefix: two Runs of one
    # Context route to the same prompt cache entry.
    assert (
        changed_run_prefix.directive.fingerprint
        == baseline_cache_prefix.directive.fingerprint
    )


def test_cache_metadata_does_not_make_prompt_content_or_model_selection_stale() -> None:
    def turn(cached_tokens: int) -> AgentGenerationTurn:
        return AgentGenerationTurn(
            definition=capture_definition(
                context=_context(_data_plane(), (_visible("recorded", "recorded"),)),
                run=_run(),
                namespace=_namespace(),
                run_started_at=OccurredAt(100.0),
            ),
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            mailbox_content="mailbox-0",
            completion=ModelCompletion(
                content="assistant-0",
                usage=UsageMetrics(
                    input_tokens=100,
                    cached_input_tokens=cached_tokens,
                    output_tokens=1,
                    total_tokens=101,
                ),
                finish_reason="stop",
            ),
        )

    cold = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("m", "tail"),)),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(turn(0),),
        window_policy=_window(),
        namespace=_namespace(),
    )
    warm = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("m", "tail"),)),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(turn(90),),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert cold.static_prompt_content == warm.static_prompt_content
    assert cold.data_plane_content == warm.data_plane_content
    assert cold.current_mailbox_content == warm.current_mailbox_content
    assert tuple(message.content for message in cold.provider_messages) == tuple(
        message.content for message in warm.provider_messages
    )


def test_unspecified_language_and_timezone_add_no_run_lines() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("m", "tail"),)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    rendered_settings_paths = tuple(
        line.split(" = ")[0]
        for line in snapshot.data_plane_content.splitlines()
        if line.startswith("me.settings.")
    )
    assert rendered_settings_paths == ()
    assert snapshot.timezone_policy.user_timezone is None


def test_boundary_states_the_contexts_recorded_arguments_excerpt() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(
            _data_plane(
                arguments_excerpt="{'since': '2026-08-13'}",
                return_shape_excerpt="list[str]",
            ),
            (_visible("m", "tail"),),
        ),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
        invocation=_CALLER_BOUNDARY,
    )
    me = next(
        section
        for section in snapshot.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.CONTEXT
    )
    assignments = {
        ast.unparse(node.targets[0]): node.value
        for node in ast.parse(me.body).body
        if isinstance(node, ast.Assign)
    }
    assert ast.literal_eval(assignments["me.context.args"]) == {"since": "2026-08-13"}
    assert ast.unparse(assignments["me.context.returns"]) == "list[str]"


def test_contributed_section_title_carries_no_owner() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(_data_plane(), (_visible("m", "tail"),)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    memory_index_sections = tuple(
        section
        for section in snapshot.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.MEMORY_INDEX
    )

    assert len(memory_index_sections) == 1
    assert memory_index_sections[0].title == "Memory Index"
    assert HOST_DATA_PLANE_OWNER not in memory_index_sections[0].title


def test_mailbox_omission_states_the_count_it_dropped() -> None:
    """RULE-MIGRATION-001: how to recover an omitted item is the same on every
    Step, so it is a rule and lives in the static instruction. The per-Step
    omission line states only the one fact that varies -- how many complete
    items the bounded section could not fit."""

    bodies = tuple(f"BODY{index:03d}" + "y" * 12_000 for index in range(64))
    messages = tuple(_visible(f"m-{index}", body) for index, body in enumerate(bodies))

    rendered = _rendered_mailbox(messages)
    present = sum(
        f"me.mailbox[0][{index}]" in rendered.splitlines()
        for index in range(len(bodies))
    )
    omission_line = rendered.splitlines()[-1]

    assert 0 < present < len(bodies)
    assert omission_line.startswith(f"# {len(bodies) - present} ")


def test_control_guidance_survives_large_observation_bodies() -> None:
    observations = tuple(
        _visible(f"m-{index}", "body" + "x" * 12_000) for index in range(64)
    )
    failure = observations[-1].model_copy(update={"guide": ("suspend()",)})

    rendered = _rendered_mailbox((*observations[:-1], failure))

    assert "me.mailbox[0][63]" in rendered.splitlines()
    assert "suspend()" in rendered
    assert "me.mailbox[0][0].gist" in rendered
    assert len(rendered) <= 48_000


def _variable(
    public_path: str,
    *,
    excerpt: str,
    estimated_bytes: int = 64,
    value_type: str = "str",
) -> AgentDataPlaneVariable:
    return AgentDataPlaneVariable(
        public_path=public_path,
        value_type=value_type,
        bounded_value_excerpt=excerpt,
        estimated_bytes=estimated_bytes,
    )


def test_render_variables_section_has_no_aggregate_byte_lines() -> None:
    """VARS-NOISE-001, kept: no aggregate byte line precedes a variable row.
    NAMESPACE-FLAT-002 additionally fixes the row's own shape as PEP 526."""

    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(_variable("me.context.args", excerpt="{}", value_type="dict"),),
        variable_memory_total_bytes=64,
    )

    rendered = render_variables_section(observation)

    assert rendered == "me.context.args: dict = {}"


def test_render_variables_section_marks_the_oversized_variable() -> None:
    """NAMESPACE-FLAT-003: an over-limit resident value carries the marker
    `# over soft limit` and no advice, at the same threshold
    (OVERSIZED_RESIDENT_VARIABLE_BYTES); a variable below the threshold
    carries no marker. What to do about it is the same on every occurrence,
    so it is a rule and lives in the static instruction."""

    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(
            _variable(
                "report_text",
                excerpt="<...>",
                estimated_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES,
            ),
            _variable(
                "cursor",
                excerpt="200",
                estimated_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES - 1,
            ),
        ),
        variable_memory_total_bytes=2 * OVERSIZED_RESIDENT_VARIABLE_BYTES,
    )

    rendered = render_variables_section(observation)
    lines = rendered.splitlines()

    assert lines[0] == "report_text: str = <...>  # over soft limit"
    assert lines[1] == "cursor: str = 200"
