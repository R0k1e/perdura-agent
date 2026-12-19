"""Behavior contracts for the pure Agent Prompt projection.

These tests intentionally exercise the structured Prompt snapshot and the
provider-message projection.  They do not reach the runtime, provider, or
Step/restart boundaries.
"""

from __future__ import annotations

from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneFilesystem,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneSkill,
    AgentDefinition,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentVisibleMessage,
    AgentVisibleMessageMemoryHit,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import (
    DurableCommunicationMessageProjection,
    DurableProjectedAttachment,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderRole,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
    DashboardSkillAssembly,
    DashboardWorkItem,
    DashboardWorkItemAssembly,
)
from perdura.kernel.execution.agent_prompt_rendering import (
    render_agent_visible_message_sections,
)
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)

_MEMORY_HIT = AgentVisibleMessageMemoryHit(
    context_id=long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.record.context_id,
    path="work/projects/perdura/okf-gaps.md",
    title="perdura memory diverges from OKF v0.2",
    excerpt="Requiring six frontmatter keys rejects conformant bundles.",
    score=0.767,
    tags=("okf", "memory"),
)

_RENDERED_MEMORY_SECTION = (
    "# memory\n"
    "path=work/projects/perdura/okf-gaps.md "
    "score=0.77 "
    "title=perdura memory diverges from OKF v0.2 "
    "tags=okf,memory "
    "excerpt=Requiring six frontmatter keys rejects conformant bundles."
)


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(update={"name": "Run"}),
            "driver": LlmDriverSpec(model_id="provider/model", description=""),
        }
    )


def _context(
    message_id: str,
    *,
    goal: str = "Run",
    memory: tuple[AgentVisibleMessageMemoryHit, ...] = (),
) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the task contract.",),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions=goal
            ),
            skills=(),
            code_history=None,
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId(message_id),
                    name=parse_message_name("runtime.output"),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("runtime:test"),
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
                guide=("Continue from the current result.",),
                memory=memory,
            ),
        ),
    )


_ABSOLUTE_ATTACHMENT_PATH = "/context-private/attachments/resource-1/report.txt"


def _context_with_attachment(message_id: str) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the task contract.",),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions="Run"
            ),
            skills=(),
            filesystem=AgentDataPlaneFilesystem(shared="/context-private"),
            code_history=None,
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId(message_id),
                    name=MESSAGE_POSTED,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("runtime:test"),
                    ),
                    authority=MessageAuthority.RUNTIME,
                    at="1970-01-01T00:00:01+00:00",
                ),
                data=DurableCommunicationMessageProjection(
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=message_id
                    ),
                    attachments=(
                        DurableProjectedAttachment(
                            name="report.txt",
                            path="attachments/resource-1/report.txt",
                        ),
                    ),
                    parent_preview=None,
                ),
                guide=("Open the attachment.",),
            ),
        ),
    )


def _completion(content: str) -> ModelCompletion:
    return ModelCompletion(
        content=content,
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        finish_reason="stop",
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def test_prompt_snapshot_is_the_only_provider_projection() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-1"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert snapshot.contract_version == AGENT_PROMPT_CONTRACT_VERSION
    assert tuple(item.role for item in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
    )
    assert snapshot.provider_messages[0].content == snapshot.static_prompt_content
    request = snapshot.provider_messages[1].content

    assert '"text": "message-1"' in request


def test_prompt_data_plane_is_stable_when_only_current_mailbox_changes() -> None:
    first = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-a"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=2,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )
    second = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-b"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=2,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert first.static_prompt_content == second.static_prompt_content
    assert first.data_plane_content == second.data_plane_content
    assert first.current_mailbox_content != second.current_mailbox_content
    assert first.current_inbox_message_ids == (MessageId("message-a"),)
    assert second.current_inbox_message_ids == (MessageId("message-b"),)


def test_structured_visible_messages_agree_with_the_flattened_mailbox_text() -> None:
    """The Dashboard's structured Mailbox card must never diverge
    from the flattened text Full Context shows for the same recorded Step —
    both read from this one snapshot, and both format each message through
    the same underlying render helpers, so every structured section must
    appear verbatim inside the flattened mailbox text."""

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-consistent", memory=(_MEMORY_HIT,)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert snapshot.current_visible_messages is not None
    assert len(snapshot.current_visible_messages) > 0
    for message in snapshot.current_visible_messages:
        sections = render_agent_visible_message_sections(
            message,
            policy=snapshot.timezone_policy,
        )
        assert sections.meta in snapshot.current_mailbox_content
        assert sections.data in snapshot.current_mailbox_content
        assert sections.guide in snapshot.current_mailbox_content
        assert sections.memory == _RENDERED_MEMORY_SECTION
        assert sections.memory in snapshot.current_mailbox_content
        # MESSAGE-AUTHORITY-001/003: the rendered meta comment states the
        # item's own authority beside its name and provenance.
        assert f"authority={message.meta.authority.value}" in sections.meta


def test_current_visible_messages_stores_the_durable_form_while_the_prompt_stays_absolute() -> (
    None
):
    """The Agent-facing Step prompt keeps the absolute capability path;
    the durable
    ``current_visible_messages`` record must not freeze a value keyed on a
    private root the store does not own, so it carries the location-
    independent suffix instead."""

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context_with_attachment("message-attachment"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    # The Agent reads the absolute path directly out of the rendered prompt.
    assert _ABSOLUTE_ATTACHMENT_PATH in snapshot.current_mailbox_content

    # The durable record carries the location-independent suffix instead.
    assert snapshot.current_visible_messages is not None
    assert len(snapshot.current_visible_messages) == 1
    durable_projection = DurableCommunicationMessageProjection.model_validate(
        snapshot.current_visible_messages[0].data
    )
    assert durable_projection.attachments == (
        DurableProjectedAttachment(
            name="report.txt",
            path="attachments/resource-1/report.txt",
        ),
    )
    serialized_snapshot = snapshot.model_dump(mode="json")
    assert _ABSOLUTE_ATTACHMENT_PATH not in str(
        serialized_snapshot["current_visible_messages"]
    )


def test_a_recall_hit_renders_as_one_line_carrying_its_tags() -> None:
    """One hit is one line under a `# memory` comment, in a fixed field order:
    the concept is named by `path`, the score is rounded to two places, and
    `tags` is the comma-joined tag list."""

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-recall", memory=(_MEMORY_HIT,)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert _RENDERED_MEMORY_SECTION in snapshot.current_mailbox_content


def test_a_recall_hit_states_its_markers_between_its_tags_and_its_excerpt() -> None:
    """A concept the Agent should not take at face value says so on the line
    that hands it over: each marker is one bracketed item after the tags."""

    marked = _MEMORY_HIT.model_copy(
        update={"markers": ("deprecated", "stale since 2026-01-01")}
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-recall-marked", memory=(marked,)),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert (
        "# memory\n"
        "path=work/projects/perdura/okf-gaps.md "
        "score=0.77 "
        "title=perdura memory diverges from OKF v0.2 "
        "tags=okf,memory [deprecated] [stale since 2026-01-01] "
        "excerpt=Requiring six frontmatter keys rejects conformant bundles."
    ) in snapshot.current_mailbox_content


def test_a_message_without_recall_hits_renders_no_memory_section() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-no-recall"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert snapshot.current_visible_messages is not None
    assert snapshot.current_visible_messages[0].memory == ()
    sections = render_agent_visible_message_sections(
        snapshot.current_visible_messages[0],
        policy=snapshot.timezone_policy,
    )
    assert sections.memory == ""


def test_dashboard_assembly_agrees_with_the_flattened_data_plane_text() -> None:
    """The Dashboard's structured Work/Skill cards must never
    diverge from the flattened text the Data Plane card falls back to for a
    historical snapshot without them — both describe the same assembly-time
    fact, just through different fields on the one persisted snapshot."""

    work_item = DashboardWorkItem(
        goal="Ship the report",
        done_when=["Report is emailed."],
        phase="active",
        active_wait=None,
    )
    skill = AgentDataPlaneSkill(name="drafting", content="# Drafting\nWrite it up.")
    context = AgentContext(
        definition=AgentDefinition(base_instructions=("Follow the task contract.",)),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions="Run"
            ),
            skills=(skill,),
            code_history=None,
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(),
    )
    dashboard_assembly = DashboardAssemblyFacts(
        work_items=(
            DashboardWorkItemAssembly(
                work_item_id=WorkItemId("work:ship-report:context-1"), item=work_item
            ),
        ),
        skills=(DashboardSkillAssembly(plugin_name="writer-plugin", skill=skill),),
        instruction_files=(),
        code_history=CodeHistoryState(),
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
        dashboard_assembly=dashboard_assembly,
    )

    assert snapshot.dashboard_assembly is dashboard_assembly
    for work_assembly in snapshot.dashboard_assembly.work_items:
        assert work_assembly.item.goal not in snapshot.data_plane_content
    for skill_assembly in snapshot.dashboard_assembly.skills:
        assert skill_assembly.skill.content in snapshot.data_plane_content


def test_observation_window_zero_drops_prior_turns_but_keeps_current_mailbox() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context("message-current"),
        run=_run(),
        step_index=StepSeq(2),
        prior_turns=(
            AgentGenerationTurn(
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content='[{"text":"old"}]',
                completion=_completion("old completion"),
            ),
        ),
        window_policy=AgentPromptWindowPolicy(
            observation_window=0,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert snapshot.retained_turns == ()
    assert tuple(item.role for item in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
    )
    request = snapshot.provider_messages[-1].content
    assert '"text": "message-current"' in request
    evicted_completion = "old completion"
    evicted_mailbox = '[{"text":"old"}]'
    assert evicted_completion not in request
    assert evicted_mailbox not in request


_DECLARED_INSTRUCTION = "Follow house style."
_SKILL_BODY = "# Drafting\nWrite it up."


def _resident_snapshot(*, memory_index_body: str) -> AgentPromptSnapshot:
    """One Step's assembly with a pinned Skill and two host contributions,
    the same declaration order `register_host_data_plane_declarations` uses:
    Instructions first, then Memory Index."""

    skill = AgentDataPlaneSkill(name="drafting", content=_SKILL_BODY)
    instructions = AgentDataPlaneContribution(
        kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
        title="Instructions",
        owner="host",
        body=_DECLARED_INSTRUCTION,
    )
    memory_index = AgentDataPlaneContribution(
        kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
        title="Memory Index",
        owner="host",
        body=memory_index_body,
        placement=SectionPlacement.STATE,
    )
    context = AgentContext(
        definition=AgentDefinition(base_instructions=("Follow the task contract.",)),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions="Run"
            ),
            contributions=(instructions, memory_index),
            skills=(skill,),
            code_history=None,
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(),
    )
    return render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=4,
            code_context_keep_steps=0,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )


def _section_kind(section: AgentDataPlaneSection) -> str:
    kind = section.kind
    return kind.value if isinstance(kind, AgentDataPlaneSectionKind) else kind


def test_declared_entries_precede_active_skills_inside_instructions() -> None:
    """INSTRUCTION-ORDER-001: declared AGENTS.md content is the standing frame
    for every Run in its Context, so it is read before a Skill body activated
    for this one."""

    snapshot = _resident_snapshot(memory_index_body="- concept-a")

    kinds = [_section_kind(section) for section in snapshot.data_plane_sections]
    instructions_index = kinds.index(AgentDataPlaneSectionKind.INSTRUCTIONS.value)
    memory_index_index = kinds.index(AgentDataPlaneSectionKind.MEMORY_INDEX.value)

    assert instructions_index < memory_index_index
    instructions = snapshot.data_plane_sections[instructions_index].body
    assert instructions.index(_DECLARED_INSTRUCTION) < instructions.index(_SKILL_BODY)


def test_a_memory_write_leaves_the_routing_key_and_instructions_alone() -> None:
    """A memory write rebuilds Memory Index while the attributed Instructions
    section is untouched; both are state sections, so the routing fingerprint
    stays identical."""

    before = _resident_snapshot(memory_index_body="- concept-a")
    after = _resident_snapshot(memory_index_body="- concept-a\n- concept-b")

    def _section_body(
        snapshot: AgentPromptSnapshot, kind: AgentDataPlaneSectionKind
    ) -> str:
        for section in snapshot.data_plane_sections:
            if _section_kind(section) == kind.value:
                return section.body
        raise AssertionError(f"no {kind.value} section in assembled Data Plane")

    assert _section_body(
        before, AgentDataPlaneSectionKind.INSTRUCTIONS
    ) == _section_body(after, AgentDataPlaneSectionKind.INSTRUCTIONS)
    assert _section_body(
        before, AgentDataPlaneSectionKind.MEMORY_INDEX
    ) != _section_body(after, AgentDataPlaneSectionKind.MEMORY_INDEX)

    before_prefix = agent_prompt_cache_prefix(before)
    after_prefix = agent_prompt_cache_prefix(after)
    if before_prefix is None or after_prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert before_prefix.directive.fingerprint == after_prefix.directive.fingerprint
