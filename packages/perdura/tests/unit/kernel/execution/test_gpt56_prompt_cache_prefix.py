from __future__ import annotations

from helpers.recorded_prompt_histories import capture_definition
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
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
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.provider import (
    ModelCompletion,
    UsageMetrics,
    derive_prompt_cache_key,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

# --- Retained-tail boundary projection (PROMPT-TAIL-003) -------------------


def _run_record() -> RunRecord:
    context_id = ContextId("context-1")
    run_id = RunId("run-1")
    endpoint_id = context_endpoint_id(context_id)
    context = ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Context",
        instructions="Run",
        responsible_endpoint_id=endpoint_id,
    )
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("run-1:admission"),
        ),
        responsible_endpoint_id=endpoint_id,
        driver=LlmDriverSpec(
            kind=DriverKind.LLM, model_id="provider/model", description=""
        ),
        configuration=resolve_context(ContextLineage(nodes=(context,))),
        phase=RunPhase.RUNNING,
        attempt=AttemptOrdinal(1),
        admitted_message_id=MessageId("run-1:admitted"),
        admitted_at=OccurredAt(1),
        started_at=OccurredAt(1),
        system_recovery_ceiling=3,
    )


def _prompt_cache_test_context(message_id: str) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Do the work.",),
            capability_instruction="Handle model:\n  Inspect concrete types.",
            capabilities=(
                AgentCapability(
                    kind="module", name="run", description="Run execution."
                ),
            ),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=ContextId("context-1"), instructions="Run"
            ),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId(message_id),
                    name=parse_message_name("communication.message_posted"),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:prompt-cache"),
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
                media=(),
            ),
        ),
    )


def _prompt_cache_test_namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _prompt_cache_test_policy() -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=4,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


def _prompt_cache_test_completion(content: str) -> ModelCompletion:
    return ModelCompletion(
        content=content,
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        finish_reason="stop",
    )


def test_no_retained_turn_projects_no_retained_tail_and_leaves_the_key_unchanged() -> (
    None
):
    """PROMPT-TAIL-003: a Step 0 snapshot has no retained turn, so
    `retained_tail` is None, and the derived cache-routing key is exactly
    what it would be for a directive built with the field absent -- the
    field's presence in the type never perturbs the routing identity."""

    snapshot = render_agent_prompt(
        context=_prompt_cache_test_context("message-0"),
        run=_run_record(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=_prompt_cache_test_policy(),
        namespace=_prompt_cache_test_namespace(),
        run_started_at=OccurredAt(100.0),
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    assert prefix.directive.retained_tail is None
    assert prefix.retained_tail_prompt_characters is None
    with_field_absent = prefix.directive.model_copy(update={"retained_tail": None})
    assert derive_prompt_cache_key(
        api_model="gpt-5.6", directive=prefix.directive
    ) == derive_prompt_cache_key(api_model="gpt-5.6", directive=with_field_absent)


def test_retained_tail_ends_at_the_last_retained_turns_final_message() -> None:
    """The boundary lands on the last retained turn's assistant completion
    (when one was recorded) at that message's exact character count --
    "the end of the message" -- immediately before the current user
    message, which `render_agent_provider_messages` always appends last."""

    snapshot = render_agent_prompt(
        context=_prompt_cache_test_context("message-1"),
        run=_run_record(),
        step_index=StepSeq(1),
        prior_turns=(
            AgentGenerationTurn(
                definition=capture_definition(
                    context=_prompt_cache_test_context("recorded"),
                    run=_run_record(),
                    namespace=_prompt_cache_test_namespace(),
                    run_started_at=OccurredAt(100.0),
                ),
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content="turn zero mailbox",
                completion=_prompt_cache_test_completion("turn zero answer"),
            ),
        ),
        window_policy=_prompt_cache_test_policy(),
        namespace=_prompt_cache_test_namespace(),
        run_started_at=OccurredAt(100.0),
    )
    messages = snapshot.provider_messages

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    retained_tail = prefix.directive.retained_tail
    if retained_tail is None:
        raise AssertionError(
            "a snapshot with a retained turn must project retained_tail"
        )
    boundary_index = len(messages) - 2
    assert retained_tail.message_index == boundary_index
    assert messages[boundary_index].content == "turn zero answer"
    assert retained_tail.content_characters == len(messages[boundary_index].content)
    assert messages[boundary_index + 1] is messages[-1]


def test_retained_tail_prompt_characters_is_system_plus_data_plane_plus_retained_history() -> (
    None
):
    """PROMPT-TAIL-003's Dashboard companion figure: `retained_tail_prompt_
    characters` is the boundary's position in the same global-character unit
    the Dashboard's composition bar draws its blocks in -- system content,
    then the full Data Plane, then the retained-turn history alone, ending
    exactly where the boundary itself does (immediately before the current
    user message). Computed independently here, not by calling the
    production helper this figure is built from."""

    snapshot = render_agent_prompt(
        context=_prompt_cache_test_context("message-1"),
        run=_run_record(),
        step_index=StepSeq(1),
        prior_turns=(
            AgentGenerationTurn(
                definition=capture_definition(
                    context=_prompt_cache_test_context("recorded"),
                    run=_run_record(),
                    namespace=_prompt_cache_test_namespace(),
                    run_started_at=OccurredAt(100.0),
                ),
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content="turn zero mailbox",
                completion=_prompt_cache_test_completion("turn zero answer"),
            ),
        ),
        window_policy=_prompt_cache_test_policy(),
        namespace=_prompt_cache_test_namespace(),
        run_started_at=OccurredAt(100.0),
    )

    prefix = agent_prompt_cache_prefix(snapshot)

    if prefix is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    if prefix.retained_tail_prompt_characters is None:
        raise AssertionError(
            "a snapshot with a retained turn must project "
            "retained_tail_prompt_characters"
        )
    retained_history_text = "\n".join(("turn zero mailbox", "turn zero answer"))
    assert prefix.retained_tail_prompt_characters == (
        len(snapshot.static_prompt_content)
        + len(snapshot.data_plane_content)
        + len(retained_history_text)
    )


def test_retained_tail_never_changes_the_derived_cache_key() -> None:
    """PROMPT-TAIL-003: two snapshots with an identical system+routing
    prefix but different retained turns derive the same routing key while
    projecting different retained-tail fingerprints -- the boundary never
    contributes to `derive_prompt_cache_key`."""

    def _snapshot(turn_text: str) -> AgentPromptSnapshot:
        return render_agent_prompt(
            context=_prompt_cache_test_context("message-1"),
            run=_run_record(),
            step_index=StepSeq(1),
            prior_turns=(
                AgentGenerationTurn(
                    definition=capture_definition(
                        context=_prompt_cache_test_context("recorded"),
                        run=_run_record(),
                        namespace=_prompt_cache_test_namespace(),
                        run_started_at=OccurredAt(100.0),
                    ),
                    step_id=StepId("step-0"),
                    step_index=StepSeq(0),
                    mailbox_content=f"turn zero mailbox {turn_text}",
                    completion=_prompt_cache_test_completion(
                        f"turn zero answer {turn_text}"
                    ),
                ),
            ),
            window_policy=_prompt_cache_test_policy(),
            namespace=_prompt_cache_test_namespace(),
            run_started_at=OccurredAt(100.0),
        )

    prefix_a = agent_prompt_cache_prefix(_snapshot("A"))
    prefix_b = agent_prompt_cache_prefix(_snapshot("B, a longer distinct body"))

    if prefix_a is None or prefix_b is None:
        raise AssertionError("current prompt snapshots must expose a cache prefix")
    if (
        prefix_a.directive.retained_tail is None
        or prefix_b.directive.retained_tail is None
    ):
        raise AssertionError(
            "a snapshot with a retained turn must project retained_tail"
        )
    assert prefix_a.directive.fingerprint == prefix_b.directive.fingerprint
    assert (
        prefix_a.directive.retained_tail.fingerprint
        != prefix_b.directive.retained_tail.fingerprint
    )
    assert derive_prompt_cache_key(
        api_model="gpt-5.6", directive=prefix_a.directive
    ) == derive_prompt_cache_key(api_model="gpt-5.6", directive=prefix_b.directive)
