from __future__ import annotations

from helpers.long_context_history import long_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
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
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    AgentVisibleMessageProjection,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.data_plane import HOST_DATA_PLANE_OWNER
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentProviderRole,
    render_agent_prompt,
    render_state_segment_text,
)
from perdura.kernel.execution.agent_prompt_rendering import render_data_plane_sections
from perdura.kernel.execution.agent_prompt_segments import (
    FullStateReason,
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.step_prompt_record import recorded_definition_segment
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict


class _MailboxPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


def _run(*, description: str = "Verify prompt planes.") -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(update={"name": "Run"}),
            "driver": LlmDriverSpec(model_id="provider/model", description=description),
        }
    )


def test_step_zero_merges_ordered_data_plane_and_exact_mailbox_into_one_user() -> None:
    mailbox = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("mailbox-1"),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:agent-prompt"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_MailboxPayload(text="Exact current notice"),
        guide=("read",),
    )
    context = AgentContext(
        definition=AgentDefinition(
            base_instructions=("Act on the exact context.",),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=_run().invocation.context_id, instructions="Ship"
            ),
            skills=(
                AgentDataPlaneSkill(
                    name="review",
                    content="---\nname: review\ndescription: Review the result.\n---\n# Review\n",
                ),
            ),
            contributions=(
                AgentDataPlaneContribution(
                    kind=AgentDataPlaneSectionKind.MEMORY_INDEX,
                    title="Memory Index",
                    owner=HOST_DATA_PLANE_OWNER,
                    body="No durable memories.",
                    placement=SectionPlacement.STATE,
                ),
            ),
            timezone_policy=TimezonePolicy(
                user_timezone="Asia/Shanghai",
            ),
        ),
        visible_messages=(mailbox,),
    )
    run = _run(description="Verify prompt planes.")

    snapshot = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=10,
            code_context_keep_steps=10,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        ),
    )

    assert tuple(message.role for message in snapshot.provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
    )
    first_user = snapshot.provider_messages[1].content
    expected_kinds = (
        AgentDataPlaneSectionKind.CONTEXT,
        AgentDataPlaneSectionKind.INSTRUCTIONS,
        AgentDataPlaneSectionKind.MEMORY_INDEX,
    )
    assert (
        tuple(
            section.kind
            for section in snapshot.data_plane_sections
            if section.kind in expected_kinds
        )
        == expected_kinds
    )
    definition_text = render_data_plane_sections(
        data_plane_sections_at(
            snapshot.data_plane_sections, SectionPlacement.DEFINITION
        )
    )
    state_text = render_state_segment_text(snapshot)
    assert first_user.startswith(f"{definition_text}\n\n{state_text}\n\n")

    instructions_section = next(
        section
        for section in snapshot.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
    )
    active_skill = context.data_plane.skills[0]
    assert instructions_section.body.startswith(
        f"# skill: {active_skill.name}\n{active_skill.content.rstrip()}"
    )
    assert first_user.removeprefix(f"{definition_text}\n\n{state_text}") == (
        "\n\n[Mailbox] Step=0\n\n"
        "me.mailbox[0][0]\n"
        "# message name=communication.message_posted authority=runtime "
        "at=1970-01-01T00:00:01\n"
        'gist = {"text": "Exact current notice"}\n'
        "# guide\n"
        "read"
    )
    assert snapshot.current_inbox_message_ids == (MessageId("mailbox-1"),)


class _EchoPresenter:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        return AgentVisibleMessageProjection(data=message.data)


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _visible(message_id: str, text: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:agent-prompt"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=_MailboxPayload(text=text),
        guide=("read",),
    )


def _data_plane() -> AgentDataPlane:
    return AgentDataPlane(
        context=AgentDataPlaneContext(
            context_id=_run().invocation.context_id, instructions="Ship"
        ),
        skills=(),
        timezone_policy=TimezonePolicy(),
    )


def test_full_state_at_step_zero_becomes_the_anchor_for_changes_at_step_one() -> None:
    """PROMPT-TAIL-007/010 end to end: Step 0 has no retained turn, so its
    segment is FULL; Step 1's own request retains Step 0's exact FULL state
    text verbatim ahead of its mailbox, and Step 1's own segment is CHANGES
    against it."""

    run = _run(description="Verify state segment forms.")
    window_policy = AgentPromptWindowPolicy(
        observation_window=10,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )

    # A namespace-sized set of unrelated Variables, so a CHANGES segment (an
    # index plus the one changed row) is genuinely shorter than restating
    # every row in full -- the plan's own through-case (an anchor holding 40
    # Variables and 6 Functions).
    def namespace(excerpt: str, step_id: str) -> AgentDataPlaneNamespaceObservation:
        kept = tuple(
            AgentDataPlaneVariable(
                public_path=f"v{i}",
                value_type="int",
                bounded_value_excerpt=str(i),
                estimated_bytes=8,
                last_changed_step_id=StepId("step-0"),
            )
            for i in range(39)
        )
        return AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(
                *kept,
                AgentDataPlaneVariable(
                    public_path="total",
                    value_type="int",
                    bounded_value_excerpt=excerpt,
                    estimated_bytes=8,
                    last_changed_step_id=StepId(step_id),
                ),
            ),
            variable_memory_total_bytes=8 * (len(kept) + 1),
        )

    step_zero_context = AgentContext(
        definition=AgentDefinition(base_instructions=("Act on the exact context.",)),
        data_plane=_data_plane(),
        visible_messages=(_visible("mailbox-0", "start"),),
    )
    step_zero_snapshot = render_agent_prompt(
        context=step_zero_context,
        run=run,
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=window_policy,
        namespace=namespace("0", "step-0"),
    )
    step_zero_state = step_zero_snapshot.current_state
    assert step_zero_state is not None
    assert step_zero_state.form is StateSegmentForm.FULL
    assert step_zero_state.full_reason is FullStateReason.NO_ANCHOR
    assert step_zero_snapshot.namespace_observation is not None

    retained_turn = AgentGenerationTurn(
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        mailbox_content=step_zero_snapshot.current_mailbox_content,
        completion=None,
        definition=recorded_definition_segment(step_zero_snapshot),
        state=RetainedStateSegment(
            rendered_text=render_state_segment_text(step_zero_snapshot),
            namespace_observation=step_zero_snapshot.namespace_observation,
            sections=step_zero_state.sections,
            form=StateSegmentForm.FULL,
        ),
    )

    step_one_context = AgentContext(
        definition=AgentDefinition(base_instructions=("Act on the exact context.",)),
        data_plane=_data_plane(),
        visible_messages=(_visible("mailbox-1", "continue"),),
    )
    step_one_snapshot = render_agent_prompt(
        context=step_one_context,
        run=run,
        step_index=StepSeq(1),
        prior_turns=(retained_turn,),
        window_policy=window_policy,
        namespace=namespace("1", "step-1"),
    )

    step_one_state = step_one_snapshot.current_state
    assert step_one_state is not None
    assert step_one_state.form is StateSegmentForm.CHANGES

    provider_messages = step_one_snapshot.provider_messages
    assert tuple(message.role for message in provider_messages) == (
        AgentProviderRole.SYSTEM,
        AgentProviderRole.USER,
        AgentProviderRole.USER,
    )
    retained_user = provider_messages[1].content
    assert isinstance(retained_user, str)
    assert "[State @ Step 0]" in retained_user
    assert "total: int = 0" in retained_user
    current_user = provider_messages[2].content
    assert isinstance(current_user, str)
    assert "[State Changes @ Step 1]" in current_user
    assert "total: int = 1" in current_user
    assert "continue" in current_user
