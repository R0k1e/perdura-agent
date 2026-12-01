from __future__ import annotations

import json

import pytest
from helpers.context_definitions import context_commands
from helpers.context_execution import read_responsible
from helpers.long_context_history import long_context
from helpers.python_values import python_value_ref
from helpers.recorded_prompt_histories import capture_definition
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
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
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageDefinitionNotFoundError,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    WakeAlways,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.data_plane import HOST_DATA_PLANE_OWNER
from perdura.abi.plugin.provider import CostBasis, ModelCompletion, UsageMetrics
from perdura.abi.plugin.tool_result import (
    PluginToolResultAgentView,
    PluginToolResultPayload,
    PluginToolResultPresentation,
    build_plugin_tool_result_definition,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.app.recorded_step_decision import recorded_step_input_from_operation
from perdura.kernel.agent.notice.agent_context_assembler import assemble_agent_context
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import MediaMessageContent, MessageContentKind
from perdura.kernel.communication.transform import (
    CommunicationMessagePresentation,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    context_changed_message_definition,
)
from perdura.kernel.context.change_transform import (
    ContextChangedPresentation,
    ContextChangedProjection,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.goal import ContextGoalReturned, ContextGoalSignature
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_COMPLETED, WORK_STARTED
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkStarted,
    WorkState,
)
from perdura.kernel.context.work.transform import work_change_lines
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderRole,
    ContextPrefix,
    render_agent_prompt,
    render_state_segment_text,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    RetainedDefinitionSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.execution.step_report_transform import StepReportPresentation
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunReturn,
    StartRun,
    StartStep,
)
from perdura.kernel.run.messages import STEP_EXIT_RECORDED
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    ResourceId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict


class _VisiblePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


class _CanonicalPromptPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    private_trace: str


class _ProjectedPromptPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


class _SinglePromptPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        payload = message.data
        if not isinstance(payload, _CanonicalPromptPayload):
            raise ValueError("prompt transform requires its canonical payload")
        return AgentVisibleMessageProjection(
            data=_ProjectedPromptPayload(text=payload.text)
        )


def _guide_registry() -> MessageGuideContributionRegistry:
    registry = MessageGuideContributionRegistry()
    registry.register(
        MessageGuideContribution(
            target=parse_message_name("runtime.prompt_fact"),
            contributor_id="prompt",
            contributor=lambda message, context: ("Use the projected fact.",),
            injection_rule=(
                "Runs when runtime.prompt_fact is projected to the Agent; adds "
                "the deterministic projected-fact guidance."
            ),
        ),
        owner="test",
    )
    return registry


def _prompt_projection_definition(
    transform: _SinglePromptPresentation,
) -> MessageDefinition:
    def reduce(state: BaseModel, message: Message) -> BaseModel:
        del message
        return state

    return MessageDefinition(
        name=parse_message_name("runtime.prompt_fact"),
        scope=MessageScope.CONTEXT,
        payload=_CanonicalPromptPayload,
        schema_version=SchemaVersion(1),
        reducer=reduce,
    )


def _prompt_projection_registry(
    transform: _SinglePromptPresentation,
) -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.register(_prompt_projection_definition(transform))
    registry.register_presentation(
        parse_message_name("runtime.prompt_fact"),
        MessagePresentation(projector=transform),
        owner="test",
        visibility=MessageVisibility(
            audience=ContextBroadcastAudience(), wake=WakeAlways()
        ),
    )
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return effective


def _prompt_projection_message(message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("runtime.prompt_fact"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:prompt-transform"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_CanonicalPromptPayload(
            text=f"public-{message_id}",
            private_trace=f"private-{message_id}",
        ),
    )


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={"name": "Prompt run", "goal": "Prompt invocation goal"}
            ),
            "driver": LlmDriverSpec(
                model_id="provider/model", description="Prompt behavior"
            ),
        }
    )


def _memory_contribution(body: str) -> tuple[AgentDataPlaneContribution, ...]:
    """The Memory index as it now arrives: one host-owned contribution."""

    if not body:
        return ()
    return (
        AgentDataPlaneContribution(
            kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
            title="Memory Index",
            owner=HOST_DATA_PLANE_OWNER,
            body=body,
            placement=SectionPlacement.STATE,
        ),
    )


def _section(
    snapshot: AgentPromptSnapshot,
    kind: AgentDataPlaneSectionKind,
) -> tuple[str, ...]:
    return tuple(
        section.body for section in snapshot.data_plane_sections if section.kind == kind
    )


def _context(
    *,
    text: str,
    memory: str = "",
    message_id: str = "mailbox-prompt",
) -> AgentContext:
    message = AgentVisibleMessage(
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
        data=_VisiblePayload(text=text),
        guide=(),
    )
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, goal="Goal"
            ),
            skills=(),
            contributions=_memory_contribution(memory),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(message,),
    )


def _recorded_front(context: AgentContext | None = None) -> RetainedDefinitionSegment:
    return capture_definition(
        context=_context(text="recorded") if context is None else context,
        run=_run(),
        namespace=_namespace(),
        run_started_at=OccurredAt(100.0),
    )


def _window(observation_window: int = 10) -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=observation_window,
        code_context_keep_steps=10,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def test_prompt_boundary_orders_committed_turns_and_current_mailbox() -> None:
    prior = (
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            mailbox_content="mailbox-0",
            completion=None,
        ),
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId("step-1"),
            step_index=StepSeq(1),
            mailbox_content="mailbox-1",
            completion=None,
        ),
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(2),
        prior_turns=prior,
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert tuple(message.role for message in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
        AgentProviderRole.USER,
        AgentProviderRole.USER,
    )
    contents = tuple(message.content for message in snapshot.provider_messages)
    assert contents[1].endswith("mailbox-0")
    assert contents[2] == "mailbox-1"
    assert contents[3].startswith(render_state_segment_text(snapshot))
    assert contents[3].endswith(snapshot.current_mailbox_content)


def test_prompt_boundary_freezes_recall_and_visible_context() -> None:
    context = _context(text="selected", memory="recall: durable fact")
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    replayed = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert "recall: durable fact" in snapshot.data_plane_content
    assert "selected" in snapshot.current_mailbox_content
    assert snapshot.provider_messages == replayed.provider_messages


def test_prompt_abbreviates_execution_text_without_mutating_mailbox_data() -> None:
    """A gist over the Mailbox bound is folded for display; its data is whole."""

    complete_text = "a" * 3000 + "middle" + "z" * 3000
    context = _context(text=complete_text)
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    assert complete_text[:2_000] in snapshot.current_mailbox_content
    assert complete_text[-2_000:] in snapshot.current_mailbox_content
    assert len(snapshot.current_mailbox_content) < len(complete_text)
    assert context.visible_messages[0].data["text"] == complete_text

    report = StepReport(
        context_id=_run().invocation.context_id,
        run_id=_run().invocation.run_id,
        step_id=StepId("step-0"),
        index=StepSeq(0),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.COMPLETED,
        text_output=complete_text,
    )
    report_message = Message(
        meta=MessageMeta(
            id=MessageId("step-report"),
            name=STEP_REPORT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:prompt"),
            ),
            at=OccurredAt(1),
        ),
        data=report,
    )
    projected = StepReportPresentation()(report_message, AgentViewContext())
    execution_message = context.visible_messages[0].model_copy(
        update={
            "meta": context.visible_messages[0].meta.model_copy(
                update={"name": STEP_REPORT}
            ),
            "data": projected.data,
        }
    )
    execution_context = context.model_copy(
        update={"visible_messages": (execution_message,)}
    )
    execution_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100),
        context=execution_context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    assert complete_text in execution_snapshot.observations_content
    assert complete_text[:2_000] not in execution_snapshot.current_mailbox_content
    assert execution_context.visible_messages[0].data["text"] == complete_text
    assert report.text_output == complete_text


def test_prompt_boundary_rejects_stale_or_duplicate_prior_steps() -> None:
    duplicate = (
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            mailbox_content="one",
            completion=None,
        ),
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId("step-0"),
            step_index=StepSeq(0),
            mailbox_content="two",
            completion=None,
        ),
    )
    with pytest.raises(ValueError, match="strictly ordered"):
        render_agent_prompt(
            run_started_at=OccurredAt(100.0),
            context=_context(text="current"),
            run=_run(),
            step_index=StepSeq(1),
            prior_turns=duplicate,
            window_policy=_window(),
            namespace=_namespace(),
        )


def test_prompt_boundary_uses_latest_step_window_after_restart() -> None:
    prior = tuple(
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId(f"step-{index}"),
            step_index=StepSeq(index),
            mailbox_content=f"mailbox-{index}",
            completion=None,
        )
        for index in range(3)
    )
    restarted = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="latest mailbox"),
        run=_run(),
        step_index=StepSeq(3),
        prior_turns=prior,
        window_policy=_window(observation_window=1),
        namespace=_namespace(),
    )

    contents = tuple(message.content for message in restarted.provider_messages)
    text_contents = tuple(content for content in contents if isinstance(content, str))
    assert len(text_contents) == len(contents)  # no media in this fixture
    assert "mailbox-2" in contents[1]
    assert "latest mailbox" in contents[-1]


def test_prompt_boundary_captures_inference_freshness_at_the_current_step() -> None:
    first = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="first"),
        run=_run(),
        step_index=StepSeq(4),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    later = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="later", message_id="mailbox-later"),
        run=_run(),
        step_index=StepSeq(5),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert first.current_inbox_message_ids != later.current_inbox_message_ids
    assert first.current_mailbox_content != later.current_mailbox_content
    assert "first" in first.current_mailbox_content


def test_prompt_boundary_freezes_mailbox_at_step_start() -> None:
    started = _context(text="at step start", message_id="start")
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=started,
        run=_run(),
        step_index=StepSeq(7),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    after_message_commits = _context(text="committed later", message_id="later")

    assert "at step start" in snapshot.current_mailbox_content
    assert snapshot.current_inbox_message_ids == (MessageId("start"),)
    assert after_message_commits.visible_messages[0].meta.message_id == MessageId(
        "later"
    )


def test_prompt_boundary_projects_each_data_plane_fact_once() -> None:
    base = _context(text="one fact")
    data_plane = AgentDataPlane(
        context=base.data_plane.context,
        skills=(AgentDataPlaneSkill(name="review", content="review skill"),),
        contributions=_memory_contribution("recall fact"),
        timezone_policy=base.data_plane.timezone_policy,
    )
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(
            AgentDataPlaneFunction(
                public_path="parse_data",
                signature="(x)",
                documentation_summary="Parse raw rows.",
                is_coroutine=False,
                created_step_id=StepId("step-1"),
                last_modified_step_id=StepId("step-1"),
            ),
        ),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="project_handoff",
                handle_type="WorkItemHandle",
                lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                state=HandleStateResult(
                    kind="work_item",
                    identity={"work_item_id": "work:handoff"},
                    reference=ReferenceState.PRESENT,
                    summary="work_item handle is present",
                    details={
                        "phase": "ready",
                        "availability": "ready",
                        "goal": "Prepare the project handoff.",
                    },
                ),
            ),
        ),
        variables=(
            AgentDataPlaneVariable(
                public_path="x",
                value_type="dict",
                bounded_value_excerpt="{}",
                estimated_bytes=64,
            ),
        ),
        variable_memory_total_bytes=64,
    )
    context = base.model_copy(update={"data_plane": data_plane})
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=namespace,
    )

    kinds = (
        AgentDataPlaneSectionKind.CONTEXT,
        AgentDataPlaneSectionKind.INSTRUCTIONS,
        AgentDataPlaneSectionKind.MEMORY_INDEX,
        AgentDataPlaneSectionKind.HANDLES,
        AgentDataPlaneSectionKind.FUNCTIONS,
        AgentDataPlaneSectionKind.VARIABLES,
    )
    content = snapshot.data_plane_content
    rendered = tuple(section.kind for section in snapshot.data_plane_sections)
    assert all(rendered.count(kind) == 1 for kind in kinds)
    assert all(
        content.count(f"[{section.title}]\n") == 1
        for section in snapshot.data_plane_sections
    )
    assert snapshot.current_inbox_message_ids == (MessageId("mailbox-prompt"),)
    # Live-namespace sections render as PEP 526 declarations, not JSON, and a
    # Handle's projected state is a trailing comment rather than a value.
    assert (
        "project_handoff: WorkItemHandle  # phase=ready availability=ready "
        'goal="Prepare the project handoff."' in content
    )
    assert "parse_data(x)  # Parse raw rows." in content
    assert "x: dict = {}" in content
    assert "[Handles]" in content
    assert "[Functions]" in content
    assert "[Variables]" in content
    assert content.count('goal="Prepare the project handoff."') == 1
    # [Me] states each Context-scoped Agent-facing field at the me path that
    # reads it, including its own Context identity. A Run's own lines are
    # [Invocation]'s on a boundary Step.
    me_paths = tuple(
        line.split(" = ")[0]
        for line in content.split("[Me]\n")[1].split("\n\n")[0].splitlines()
        if " = " in line
    )
    assert me_paths == ("me.goal",)


def test_skills_and_instruction_contributions_share_one_attributed_section() -> None:
    """The one loop that replaced the per-capability branches keeps declaration order.

    Declared AGENTS.md entries precede activated Skill bodies inside the one
    section (INSTRUCTION-ORDER-001): the first is standing instruction for
    every Run in its Context, the second a procedure activated for this one.
    Other contributions keep their declaration order within their own segment.
    """

    base = _context(text="ordered facts")
    data_plane = base.data_plane.model_copy(
        update={
            "skills": (AgentDataPlaneSkill(name="review", content="review skill"),),
            "contributions": (
                AgentDataPlaneContribution(
                    kind=AgentDataPlaneSectionKind.INSTRUCTIONS,
                    title="Instructions",
                    owner=HOST_DATA_PLANE_OWNER,
                    body="Always answer in French.",
                ),
                *_memory_contribution("recall fact"),
                AgentDataPlaneContribution(
                    kind="deployment_rules",
                    title="Deployment Rules",
                    owner="deploy-rules",
                    body="Promote only on green.",
                ),
            ),
        }
    )
    context = base.model_copy(update={"data_plane": data_plane})
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=context,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    kinds = tuple(section.kind for section in snapshot.data_plane_sections)
    # Definition sections precede state sections, and Instructions leads the
    # state sections: a definition-placed contribution therefore sits ahead of
    # it, and the Memory Index (a state contribution) after it.
    assert (
        kinds.index(AgentDataPlaneSectionKind.CONTEXT)
        < kinds.index("deployment_rules")
        < kinds.index(AgentDataPlaneSectionKind.INSTRUCTIONS)
        < kinds.index(AgentDataPlaneSectionKind.MEMORY_INDEX)
    )
    content = snapshot.data_plane_content
    declaration = data_plane.contributions[0].body
    skill = data_plane.skills[0].content
    deployment = data_plane.contributions[-1].body
    assert content.index(declaration) < content.index(skill)
    assert deployment in content


def test_a_contribution_section_title_is_its_declared_title() -> None:
    base = _context(text="attribution")
    data_plane = base.data_plane.model_copy(
        update={
            "contributions": (
                AgentDataPlaneContribution(
                    kind="deployment_rules",
                    title="Deployment Rules",
                    owner="deploy-rules",
                    body="Promote only on green.",
                ),
            )
        }
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=base.model_copy(update={"data_plane": data_plane}),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    section = next(
        item for item in snapshot.data_plane_sections if item.kind == "deployment_rules"
    )
    assert section.title == "Deployment Rules"
    assert f"[{section.title}]" in snapshot.data_plane_content


def test_two_contributions_sharing_one_kind_both_render_in_declaration_order() -> None:
    """A kind says what a section is, not who contributed it.

    Two Plugins may both contribute deployment rules; neither is deduplicated
    nor refused, and identity within the Step is position, not kind.
    """

    base = _context(text="shared kind")
    data_plane = base.data_plane.model_copy(
        update={
            "contributions": (
                AgentDataPlaneContribution(
                    kind="deployment_rules",
                    title="Deployment Rules",
                    owner="deploy-rules",
                    body="Promote only on green.",
                ),
                AgentDataPlaneContribution(
                    kind="deployment_rules",
                    title="Deployment Rules",
                    owner="release-guard",
                    body="Never promote on a Friday.",
                ),
            )
        }
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=base.model_copy(update={"data_plane": data_plane}),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert _section(snapshot, "deployment_rules") == (
        "Promote only on green.",
        "Never promote on a Friday.",
    )
    content = snapshot.data_plane_content
    assert content.index("Promote only on green.") < content.index(
        "Never promote on a Friday."
    )


def test_a_plugin_declared_kind_outside_the_builtin_enum_survives_the_snapshot() -> (
    None
):
    """The persisted vocabulary is open: an unknown kind is text, not a failure."""

    base = _context(text="open kind")
    data_plane = base.data_plane.model_copy(
        update={
            "contributions": (
                AgentDataPlaneContribution(
                    kind="deployment_rules",
                    title="Deployment Rules",
                    owner="deploy-rules",
                    body="Promote only on green.",
                ),
            )
        }
    )
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=base.model_copy(update={"data_plane": data_plane}),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    restored = AgentPromptSnapshot.model_validate(snapshot.model_dump(mode="json"))
    assert _section(restored, "deployment_rules") == ("Promote only on green.",)
    assert restored.data_plane_content == snapshot.data_plane_content


def test_no_contribution_renders_no_contributed_section() -> None:
    """A declaration that resolves to nothing behaves as an undeclared surface."""

    base = _context(text="no overlay")
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=base,
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert base.data_plane.contributions == ()
    assert _section(snapshot, AgentDataPlaneSectionKind.INSTRUCTIONS) == ()
    assert _section(snapshot, AgentDataPlaneSectionKind.MEMORY_INDEX) == ()


def test_prompt_boundary_has_one_message_transform_owner_per_source_fact() -> None:
    base = _context(text="transform input")
    first = _prompt_projection_message("source-1")
    second = _prompt_projection_message("source-2")
    context = assemble_agent_context(
        base.definition,
        base.data_plane,
        ((SchemaVersion(1), first), (SchemaVersion(1), second)),
        _prompt_projection_registry(_SinglePromptPresentation()),
        _guide_registry(),
        AgentViewContext(),
    )

    assert tuple(visible.meta.message_id for visible in context.visible_messages) == (
        MessageId("source-1"),
        MessageId("source-2"),
    )
    projected_texts = [
        _ProjectedPromptPayload.model_validate(visible.data).text
        for visible in context.visible_messages
    ]
    assert tuple(projected_texts) == ("public-source-1", "public-source-2")
    private_source_values = tuple(
        _CanonicalPromptPayload.model_validate(message.data).private_trace
        for message in (first, second)
    )
    serialized = json.dumps(context.model_dump(mode="json"))
    assert all(value not in serialized for value in private_source_values)


def test_prompt_boundary_rejects_duplicate_message_transform_owner() -> None:
    registry = MessageDefinitionRegistry()
    registry.register(_prompt_projection_definition(_SinglePromptPresentation()))
    registry.register(_prompt_projection_definition(_SinglePromptPresentation()))

    with pytest.raises(DefinitionRegistryError, match="duplicate Message"):
        registry.close()


def test_prompt_boundary_fork_and_restart_reconstruct_the_same_context_once() -> None:
    original = _context(text="durable context", message_id="durable")
    reconstructed = original.model_copy(deep=True)
    original_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=original,
        run=_run(),
        step_index=StepSeq(2),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    reconstructed_snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=reconstructed,
        run=_run(),
        step_index=StepSeq(2),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert (
        original_snapshot.provider_messages == reconstructed_snapshot.provider_messages
    )
    assert original_snapshot.current_inbox_message_ids == (MessageId("durable"),)
    with pytest.raises(ValueError, match="identity tuple must be unique"):
        AgentPromptSnapshot(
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
            static_prompt_content=original_snapshot.static_prompt_content,
            context_prefix=ContextPrefix(
                sections=original_snapshot.data_plane_sections,
            ),
            retained_turns=(),
            current_mailbox_content=original_snapshot.current_mailbox_content,
            current_inbox_message_ids=(MessageId("durable"), MessageId("durable")),
            timezone_policy=TimezonePolicy(),
        )


def test_prompt_boundary_keeps_stable_prefix_bytes_when_only_mailbox_changes() -> None:
    first = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="tail-one", message_id="one"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )
    second = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="tail-two", message_id="two"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    assert first.static_prompt_content == second.static_prompt_content
    assert first.data_plane_content == second.data_plane_content
    first_tail = first.provider_messages[1].content.removeprefix(
        first.data_plane_content
    )
    second_tail = second.provider_messages[1].content.removeprefix(
        second.data_plane_content
    )
    assert first_tail != second_tail


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-015 / -014: single-writer and agent-visible projection
# ---------------------------------------------------------------------------


def _keep_state(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _work_state() -> WorkState:
    state = long_context(
        runs=2,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    return WorkState(
        items=tuple(
            item.model_copy(
                update={"work_item_id": WorkItemId(f"item-{index + 1}"), "goal": goal}
            )
            for index, (item, goal) in enumerate(
                zip(
                    state.work.items,
                    ("Ship the digest", "Publish the report"),
                    strict=True,
                )
            )
        )
    )


def _work_change_message(
    message_id: str, work_item_id: str, *, started: bool
) -> Message:
    source = Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=WORK_STARTED if started else WORK_COMPLETED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:work"),
            ),
            at=OccurredAt(1.0),
        ),
        data=WorkStarted(work_item_id=WorkItemId(work_item_id))
        if started
        else WorkCompleted(work_item_id=WorkItemId(work_item_id)),
    )
    return Message(
        meta=source.meta.model_copy(update={"name": CONTEXT_CHANGED}),
        data=ContextChanged(lines=work_change_lines((source,), _work_state())),
    )


def _hidden_definition() -> MessageDefinition:
    return MessageDefinition(
        name=parse_message_name("runtime.hidden_fact"),
        scope=MessageScope.CONTEXT,
        payload=_CanonicalPromptPayload,
        schema_version=SchemaVersion(1),
        reducer=_keep_state,
    )


def _hidden_message(message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("runtime.hidden_fact"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:hidden"),
            ),
            at=OccurredAt(2.0),
        ),
        data=_CanonicalPromptPayload(text="public", private_trace="private"),
    )


def _change_registry(*, hidden: bool = False) -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.register(context_changed_message_definition(_keep_state))
    registry.register_presentation(
        CONTEXT_CHANGED,
        MessagePresentation(projector=ContextChangedPresentation()),
        owner="test",
        visibility=MessageVisibility(
            audience=ContextBroadcastAudience(), wake=WakeAlways()
        ),
    )
    if hidden:
        registry.register(_hidden_definition())
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return effective


def _plugin_tool_result_message(
    message_id: str,
    *,
    plugin: str,
    tool_name: str,
    failed: bool,
) -> Message:
    payload = PluginToolResultPayload(
        operation_id=OperationId(f"op-{message_id}"),
        tool_name=tool_name,
        result=None if failed else SyscallResult(value={"ok": True}),
        error=(
            SyscallError(
                category=SyscallErrorCategory.VALIDATION,
                code=SyscallErrorCode("rejected"),
                developer=DeveloperDiagnostic(summary="the call was rejected"),
                agent_sentence="the call was rejected",
                details=None,
            )
            if failed
            else None
        ),
    )
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name(f"plugin.{plugin}.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:plugin"),
            ),
            at=OccurredAt(3.0),
        ),
        data=payload,
    )


def _empty_data_plane() -> AgentDataPlane:
    return _context(text="unused").data_plane


def test_agent_context_projects_every_visible_source_fact_exactly_once() -> None:
    frames: tuple[tuple[SchemaVersion, Message], ...] = (
        (SchemaVersion(1), _work_change_message("work-a", "item-1", started=True)),
        (SchemaVersion(1), _hidden_message("hidden-a")),
        (SchemaVersion(1), _work_change_message("work-b", "item-2", started=True)),
    )
    context = assemble_agent_context(
        AgentDefinition(base_instructions=("Act.",)),
        _empty_data_plane(),
        frames,
        _change_registry(hidden=True),
        _guide_registry(),
        AgentViewContext(),
    )

    projected_ids = tuple(
        visible.meta.message_id for visible in context.visible_messages
    )
    assert projected_ids == (MessageId("work-a"), MessageId("work-b"))
    assert len(projected_ids) == len(set(projected_ids))
    committed_ids = tuple(message.meta.id for _version, message in frames)
    assert MessageId("hidden-a") in committed_ids
    assert MessageId("hidden-a") not in projected_ids


def test_message_projection_preserves_order_without_merging_identity() -> None:
    frames = (
        (SchemaVersion(1), _work_change_message("first", "item-1", started=True)),
        (SchemaVersion(1), _work_change_message("second", "item-1", started=False)),
        (SchemaVersion(1), _work_change_message("third", "item-2", started=True)),
    )
    context = assemble_agent_context(
        AgentDefinition(base_instructions=("Act.",)),
        _empty_data_plane(),
        frames,
        _change_registry(),
        _guide_registry(),
        AgentViewContext(),
    )

    assert tuple(visible.meta.message_id for visible in context.visible_messages) == (
        MessageId("first"),
        MessageId("second"),
        MessageId("third"),
    )
    # IDENTIFIER-POLICY-003: the goal is what addresses a WorkItem for the
    # Agent; the id it replaced has no Agent-visible address.
    assert tuple(
        item.data["lines"][0]["goal"] for item in context.visible_messages
    ) == (
        "Ship the digest",
        "Ship the digest",
        "Publish the report",
    )
    assert all(item.guide == () for item in context.visible_messages)


def test_media_message_attachment_path_survives_message_projection() -> None:
    message = Message(
        meta=MessageMeta(
            id=MessageId("media-1"),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:media"),
            ),
            at=OccurredAt(4.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=EndpointId("context:long-context"),
            content=MediaMessageContent(
                kind=MessageContentKind.MEDIA,
                caption="scan of page 2",
                media_type="image/png",
            ),
            attachments=(
                ResourceAttachment(
                    resource_id=ResourceId("resource-media-1"),
                    name="page-2.png",
                ),
            ),
        ),
    )
    transform = CommunicationMessagePresentation()
    view = AgentViewContext()
    visible = transform(message, view)

    projected = visible.data
    assert projected["content"] == {
        "kind": "media",
        "caption": "scan of page 2",
        "media_type": "image/png",
    }
    assert projected["attachments"] == [
        {
            "name": "page-2.png",
            "path": "attachments/resource-media-1/page-2.png",
        }
    ]


def test_unknown_or_invalid_message_payloads_fail_before_projection() -> None:
    registry = _change_registry()
    with pytest.raises(MessageDefinitionNotFoundError, match="definition not found"):
        registry.resolve(parse_message_name("work.invented"), SchemaVersion(1))
    with pytest.raises(ValueError):
        registry.validate_payload(
            CONTEXT_CHANGED,
            SchemaVersion(1),
            _CanonicalPromptPayload(text="x", private_trace="y"),
        )
    foreign = _plugin_tool_result_message(
        "foreign",
        plugin="other",
        tool_name="shell.exec",
        failed=False,
    )
    transform = PluginToolResultPresentation(name=PluginName("acme"))
    with pytest.raises(ValueError, match="another Plugin Message"):
        transform(foreign, AgentViewContext())


def test_message_payload_validation_precedes_group_guide_and_project() -> None:
    registry = _change_registry()
    invalid = Message(
        meta=MessageMeta(
            id=MessageId("invalid"),
            name=CONTEXT_CHANGED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:work"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_CanonicalPromptPayload(text="x", private_trace="y"),
    )
    with pytest.raises(ValueError):
        assemble_agent_context(
            AgentDefinition(base_instructions=("Act.",)),
            _empty_data_plane(),
            ((SchemaVersion(1), invalid),),
            registry,
            _guide_registry(),
            AgentViewContext(),
        )


def test_exactly_one_transform_owns_projection_per_visible_message_name() -> None:
    names = (
        parse_message_name("runtime.prompt_fact"),
        parse_message_name("runtime.other_prompt_fact"),
    )
    for shared in (True, False):
        registry = MessageDefinitionRegistry()
        first = _SinglePromptPresentation()
        presentations = tuple(
            MessagePresentation(
                projector=first if shared else _SinglePromptPresentation()
            )
            for _ in names
        )
        for name, presentation in zip(names, presentations, strict=True):
            registry.register(
                MessageDefinition(
                    name=name,
                    scope=MessageScope.CONTEXT,
                    payload=_CanonicalPromptPayload,
                    schema_version=SchemaVersion(1),
                    reducer=_keep_state,
                )
            )
            registry.register_presentation(
                name,
                presentation,
                owner="test",
                visibility=MessageVisibility(
                    audience=ContextBroadcastAudience(), wake=WakeAlways()
                ),
            )
        registry.close()
        effective, _installer = compose_effective_message_definition_registry(registry)
        assert (
            tuple(effective.resolve_presentation(name) for name in names)
            == presentations
        )
        assert (presentations[0].projector is presentations[1].projector) is shared
        context = assemble_agent_context(
            AgentDefinition(base_instructions=("Act.",)),
            _empty_data_plane(),
            tuple(
                (
                    SchemaVersion(1),
                    _prompt_projection_message(message_id).model_copy(
                        update={
                            "meta": _prompt_projection_message(
                                message_id
                            ).meta.model_copy(update={"name": name})
                        }
                    ),
                )
                for message_id, name in zip(("a", "b"), names, strict=True)
            ),
            effective,
            _guide_registry(),
            AgentViewContext(),
        )
        assert tuple(
            visible.meta.message_id for visible in context.visible_messages
        ) == (MessageId("a"), MessageId("b"))


def test_projection_returns_one_visible_message_or_a_typed_failure() -> None:
    context = assemble_agent_context(
        AgentDefinition(base_instructions=("Act.",)),
        _empty_data_plane(),
        ((SchemaVersion(1), _work_change_message("only", "item-1", started=True)),),
        _change_registry(),
        _guide_registry(),
        AgentViewContext(),
    )
    assert len(context.visible_messages) == 1
    assert isinstance(context.visible_messages[0], AgentVisibleMessage)

    with pytest.raises(MessageDefinitionNotFoundError):
        assemble_agent_context(
            AgentDefinition(base_instructions=("Act.",)),
            _empty_data_plane(),
            ((SchemaVersion(1), _hidden_message("unowned")),),
            _change_registry(),
            _guide_registry(),
            AgentViewContext(),
        )


def test_plugin_tool_result_retains_only_declared_fields_and_guides() -> None:
    transform = PluginToolResultPresentation(name=PluginName("acme"))
    success = _plugin_tool_result_message(
        "ok",
        plugin="acme",
        tool_name="shell.exec",
        failed=False,
    )
    failure = _plugin_tool_result_message(
        "bad",
        plugin="acme",
        tool_name="shell.exec",
        failed=True,
    )
    registry = MessageDefinitionRegistry()
    definition = build_plugin_tool_result_definition(
        PluginName("acme"), scope=MessageScope.CONTEXT
    )
    registry.register(definition)
    registry.register_presentation(
        definition.name,
        MessagePresentation(projector=transform),
        owner="test",
        visibility=MessageVisibility(
            audience=ContextBroadcastAudience(), wake=WakeAlways()
        ),
    )
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    context = assemble_agent_context(
        AgentDefinition(base_instructions=("Act.",)),
        _empty_data_plane(),
        tuple((SchemaVersion(1), message) for message in (success, failure)),
        effective,
        _guide_registry(),
        AgentViewContext(),
    )
    for source, visible in zip(
        (success, failure), context.visible_messages, strict=True
    ):
        projected = PluginToolResultAgentView.model_validate(visible.data)
        payload = PluginToolResultPayload.model_validate(source.data)
        assert projected.tool == payload.tool_name
        assert visible.guide == ()
        assert str(payload.operation_id) not in json.dumps(visible.data)
        if payload.error is not None:
            assert projected.error == payload.error.agent_sentence
            assert projected.gist is None
        else:
            assert payload.result is not None
            assert projected.gist == payload.result.value
            assert projected.error is None


def test_most_specific_message_name_ownership_is_deterministic() -> None:
    plugin_definition = build_plugin_tool_result_definition(
        PluginName("acme"), scope=MessageScope.CONTEXT
    )
    registry = MessageDefinitionRegistry()
    registry.register(plugin_definition)
    registry.register(
        MessageDefinition(
            name=parse_message_name("plugin.acme.note"),
            scope=MessageScope.CONTEXT,
            payload=_CanonicalPromptPayload,
            schema_version=SchemaVersion(1),
            reducer=_keep_state,
        )
    )
    registry.close()
    resolved = registry.resolve(
        parse_message_name("plugin.acme.tool_result"),
        SchemaVersion(1),
    )
    assert resolved is plugin_definition
    assert (
        registry.resolve(
            parse_message_name("plugin.acme.tool_result"), SchemaVersion(1)
        )
        is plugin_definition
    )
    assert not registry.has_presentation(parse_message_name("plugin.acme.note"))

    duplicate = MessageDefinitionRegistry()
    duplicate.register(
        build_plugin_tool_result_definition(
            PluginName("acme"), scope=MessageScope.CONTEXT
        )
    )
    duplicate.register(
        build_plugin_tool_result_definition(
            PluginName("acme"), scope=MessageScope.CONTEXT
        )
    )
    with pytest.raises(DefinitionRegistryError, match="duplicate Message"):
        duplicate.close()


def test_projection_boundary_exposes_only_visible_results_and_typed_failures() -> None:
    context = assemble_agent_context(
        AgentDefinition(base_instructions=("Act.",)),
        _empty_data_plane(),
        ((SchemaVersion(1), _work_change_message("visible", "item-1", started=True)),),
        _change_registry(),
        _guide_registry(),
        AgentViewContext(),
    )
    dumped = context.model_dump(mode="json")
    visible = context.visible_messages[0]
    projected = ContextChangedProjection.model_validate(visible.data)
    assert projected.lines[0].goal == _work_state().require(WorkItemId("item-1")).goal
    assert dumped["visible_messages"][0]["data"] == visible.data
    with pytest.raises(ValueError):
        assemble_agent_context(
            AgentDefinition(base_instructions=("Act.",)),
            _empty_data_plane(),
            ((SchemaVersion(1), _work_change_message("dup", "item-1", started=True)),)
            * 2,
            _change_registry(),
            _guide_registry(),
            AgentViewContext(),
        )


# ---------------------------------------------------------------------------
# AGENT-PROMPT-SALVAGE-003: completion, decision, and recorded inference evidence
# ---------------------------------------------------------------------------


def _apply_run_command(
    state: ContextState, data: BaseModel
) -> tuple[ContextState, tuple[Message, ...]]:
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.input_model is type(data)
    )
    assert definition.authorizer(data, state)
    messages = definition.decision(data, state)
    definitions = {item.name: item for item in context_message_definitions()}
    for message in messages:
        reduced = definitions[message.meta.name].reducer(state, message)
        assert isinstance(reduced, ContextState)
        state = reduced
    return state, messages


def _active_run_state() -> ContextState:
    fixture = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    record = fixture.record.model_copy(
        update={
            # A workspace goal settles on return; Personal's never does.
            "layer": AgentRole.WORKSPACE,
            "goal_signature": ContextGoalSignature(
                return_contract=python_value_ref("prompt-return-contract"),
                return_contract_excerpt="str",
            ),
        }
    )
    state = ContextState(
        record=record,
        communication=fixture.communication,
    )
    state = admit_run(
        state,
        _run().invocation,
        ContextLineage(nodes=(state.record,)),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:prompt"),
    )
    run_id = _run().invocation.run_id
    state, _ = _apply_run_command(
        state,
        StartRun(
            context_id=record.context_id,
            run_id=run_id,
            message_id=MessageId("run-started"),
            occurred_at=OccurredAt(2),
            source=source,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId("prompt-start")
            ),
        ),
    )
    state, _ = _apply_run_command(
        state,
        StartStep(
            context_id=record.context_id,
            run_id=run_id,
            step_id=StepId("step-0"),
            seq=StepSeq(0),
            attempt=AttemptOrdinal(1),
            inbox_message_ids=(),
            message_id=MessageId("step-started"),
            occurred_at=OccurredAt(3),
            source=source,
        ),
    )
    return state


def _record_step_exit(*, succeed: bool) -> tuple[ContextState, tuple[Message, ...]]:
    state = _active_run_state()
    run = state.runs[0]
    output = StepOutput(value=python_value_ref("succeeded-output") if succeed else None)
    command = RecordStepExit(
        context_id=state.record.context_id,
        run_id=run.invocation.run_id,
        step_id=StepId("step-0"),
        attempt=run.attempt,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=output, error=None
        ),
        transition=RunReturn(value=python_value_ref("succeeded-output"))
        if succeed
        else RunContinue(),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            runtime_context=runtime_context(
                context_id=state.record.context_id,
                run_id=run.invocation.run_id,
                step_id=StepId("step-0"),
            ),
            canonical_code="result = 1\n",
            execution_result=output,
            text_output=StepTextOutput(),
        ),
        message_id=MessageId("step-completed"),
        occurred_at=OccurredAt(4),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:prompt"),
        ),
    )
    return _apply_run_command(state, command)


def test_executed_code_alone_is_not_completion_but_a_python_return_is() -> None:
    continued, continued_messages = _record_step_exit(succeed=False)
    assert continued.runs[0].phase is RunPhase.RUNNING
    assert continued.record.goal_outcome is None
    assert any(
        message.meta.name == STEP_EXIT_RECORDED for message in continued_messages
    )
    assert continued.step(StepId("step-0")).execution is not None
    finished, finished_messages = _record_step_exit(succeed=True)
    assert finished.runs[0].phase is RunPhase.SUCCEEDED
    assert isinstance(finished.record.goal_outcome, ContextGoalReturned)
    assert finished.record.goal_outcome.value == python_value_ref("succeeded-output")
    assert any(message.meta.name == STEP_EXIT_RECORDED for message in finished_messages)


def _succeeded_infer_operation(completion: ModelCompletion) -> OperationRecord:
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId("op-infer"),
        context_id=_run().invocation.context_id,
        run_id=_run().invocation.run_id,
        origin=StepOperationOrigin(step_id=StepId("step-0")),
        request=SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={"driver": "llm"},
        ),
        request_message_id=MessageId("infer-requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=OccurredAt(2.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("infer-succeeded"),
        terminal_at=OccurredAt(3.0),
        result=SyscallResult(
            value=completion.model_dump(mode="json"),
        ),
    )


def test_recorded_inference_evidence_preserves_usage_and_cache_metadata() -> None:
    completion = ModelCompletion(
        content="answer",
        usage=UsageMetrics(
            input_tokens=120,
            cached_input_tokens=90,
            output_tokens=8,
            total_tokens=128,
            total_cost=0.5,
            cost_basis=CostBasis.PRICE_TABLE,
        ),
        finish_reason="stop",
    )
    recorded = recorded_step_input_from_operation(
        _succeeded_infer_operation(completion)
    )

    assert isinstance(recorded, ModelCompletion)
    assert recorded.usage.input_tokens == 120
    assert recorded.usage.cached_input_tokens == 90
    assert recorded.usage.uncached_input_tokens == 30
    assert recorded.usage.cache_hit_rate == 0.75
    assert recorded.content == "answer"


def test_an_unbounded_window_retains_every_prior_turn() -> None:
    prior = tuple(
        AgentGenerationTurn(
            definition=_recorded_front(),
            step_id=StepId(f"step-{index}"),
            step_index=StepSeq(index),
            mailbox_content=f"mailbox-{index}",
            completion=None,
        )
        for index in range(5)
    )

    bounded = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(5),
        prior_turns=prior,
        window_policy=_window(2),
        namespace=_namespace(),
    )
    unbounded = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(5),
        prior_turns=prior,
        window_policy=AgentPromptWindowPolicy(
            observation_window=2,
            code_context_keep_steps=10,
            retained_turn_window_mode=RetainedTurnWindowMode.UNBOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )

    assert bounded.retained_turns == prior[-2:]
    assert unbounded.retained_turns == prior


def test_a_compacted_transcript_leads_the_turns_it_did_not_replace() -> None:
    """The summary sits where the turns it replaced sat, and is not code.

    A run whose window is unbounded has no Code History to index, so its
    compacted prefix renders as its own definition section ahead of the first
    surviving turn rather than inside Code History (COMPACTION-001).
    """

    summary = "# Compacted Steps 0-2 (Agent-authored summary)\nGathered inputs."
    context = _context(text="current")
    with_summary = context.model_copy(
        update={
            "data_plane": context.data_plane.model_copy(
                update={"compacted_transcript": summary}
            )
        }
    )
    surviving = (
        AgentGenerationTurn(
            definition=_recorded_front(with_summary),
            step_id=StepId("step-3"),
            step_index=StepSeq(3),
            mailbox_content="mailbox-3",
            completion=None,
        ),
    )

    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=with_summary,
        run=_run(),
        step_index=StepSeq(4),
        prior_turns=surviving,
        window_policy=_window(),
        namespace=_namespace(),
    )

    kinds = tuple(section.kind for section in snapshot.data_plane_sections)
    assert AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT in kinds
    first_user = snapshot.provider_messages[1]
    assert isinstance(first_user.content, str)
    assert summary in first_user.content
    assert first_user.content.index(summary) < first_user.content.index("mailbox-3")


def test_the_complete_runtime_renders_no_compacted_transcript_section() -> None:
    snapshot = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    kinds = tuple(section.kind for section in snapshot.data_plane_sections)
    assert AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT not in kinds


def _populated_namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(
            AgentDataPlaneFunction(
                public_path="summarize",
                signature="(rows)",
                documentation_summary="Summarize rows.",
                is_coroutine=False,
                created_step_id=StepId("step-0"),
                last_modified_step_id=StepId("step-0"),
            ),
        ),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="ops_channel",
                handle_type="ChannelHandle",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=HandleStateResult(
                    kind="communication",
                    identity={},
                    summary="open",
                    reference=ReferenceState.PRESENT,
                ),
            ),
        ),
        variables=(
            AgentDataPlaneVariable(
                public_path="rows",
                value_type="list",
                bounded_value_excerpt="[1, 2]",
                estimated_bytes=16,
            ),
        ),
        variable_memory_total_bytes=16,
    )


_NAMESPACE_SECTION_KINDS = (
    AgentDataPlaneSectionKind.FUNCTIONS,
    AgentDataPlaneSectionKind.HANDLES,
    AgentDataPlaneSectionKind.VARIABLES,
)


def test_an_interpreter_that_carried_nothing_describes_no_namespace() -> None:
    """The three sections are absent because there is nothing to describe.

    Stated as the relation between the two runs rather than as three absences:
    a Step whose interpreter carried values, functions and Handles renders all
    three sections from the same renderer, and a Step whose interpreter was
    created for it renders exactly those three fewer (NAMESPACE-002).
    """

    carried = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=_window(),
        namespace=_populated_namespace(),
    )
    fresh = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    carried_kinds = tuple(section.kind for section in carried.data_plane_sections)
    fresh_kinds = tuple(section.kind for section in fresh.data_plane_sections)

    assert set(_NAMESPACE_SECTION_KINDS).issubset(set(carried_kinds))
    assert set(fresh_kinds) == set(carried_kinds) - set(_NAMESPACE_SECTION_KINDS)


def test_withdrawing_the_namespace_moves_no_other_section_and_no_cache_prefix() -> None:
    """Only the three state sections differ, and the routing prefix does not.

    `[Handles]`, `[Functions]` and `[Variables]` are STATE-placement sections,
    so they already travel outside the routing prefix; a run that renders none
    of them has the byte-identical cache prefix a run that renders all three
    has (NAMESPACE-002).
    """

    carried = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=_window(),
        namespace=_populated_namespace(),
    )
    fresh = render_agent_prompt(
        run_started_at=OccurredAt(100.0),
        context=_context(text="current"),
        run=_run(),
        step_index=StepSeq(1),
        prior_turns=(),
        window_policy=_window(),
        namespace=_namespace(),
    )

    def definition_sections(snapshot: AgentPromptSnapshot) -> tuple[str, ...]:
        return tuple(
            f"{section.kind}:{section.body}"
            for section in snapshot.data_plane_sections
            if section.placement is SectionPlacement.DEFINITION
        )

    assert definition_sections(fresh) == definition_sections(carried)
    carried_prefix = agent_prompt_cache_prefix(carried)
    fresh_prefix = agent_prompt_cache_prefix(fresh)
    assert carried_prefix is not None
    assert fresh_prefix is not None
    assert fresh_prefix.directive.fingerprint == carried_prefix.directive.fingerprint
    assert (
        fresh_prefix.stable_prompt_characters == carried_prefix.stable_prompt_characters
    )
