"""Recorded namespace and prompt fixtures independent of an actor hierarchy."""

from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentGenerationTurn,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.primitive.identities import MessageId, StepId, StepSeq

from helpers.window_policies import window_policy


def resident_variable(
    public_path: str,
    *,
    estimated_bytes: int,
) -> AgentDataPlaneVariable:
    return AgentDataPlaneVariable(
        public_path=public_path,
        value_type="bytes",
        bounded_value_excerpt="b'...'",
        estimated_bytes=estimated_bytes,
    )


def namespace_observation(
    *variables: AgentDataPlaneVariable,
    functions: int = 0,
    handles: int = 0,
    total_bytes: int,
    read_public_paths: tuple[str, ...] = (),
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        read_public_paths=read_public_paths,
        functions=tuple(
            AgentDataPlaneFunction(
                public_path=f"fn_{index}",
                signature=f"fn_{index}()",
                documentation_summary="",
                is_coroutine=False,
                created_step_id=StepId("step-0"),
                last_modified_step_id=StepId("step-0"),
            )
            for index in range(functions)
        ),
        handles=tuple(
            AgentDataPlaneHandleObservation(
                public_path=f"handle_{index}",
                handle_type="BrowserSession",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=HandleStateResult(
                    kind="browser",
                    identity={},
                    reference=ReferenceState.PRESENT,
                    session=SessionState.OPEN,
                    summary="ready",
                ),
            )
            for index in range(handles)
        ),
        variables=variables,
        variable_memory_total_bytes=total_bytes,
    )


def retained_turn(
    run_id: str,
    step_index: int,
    *,
    mailbox: str,
    completion: str | None,
) -> AgentGenerationTurn:
    """One retained turn, as the runtime records it before anything is joined."""
    return AgentGenerationTurn(
        step_id=StepId(f"{run_id}:step-{step_index}"),
        step_index=StepSeq(step_index),
        mailbox_content=mailbox,
        completion=(
            None
            if completion is None
            else ModelCompletion(
                content=completion,
                finish_reason="stop",
                usage=UsageMetrics(
                    input_tokens=1,
                    cached_input_tokens=0,
                    output_tokens=1,
                    total_tokens=2,
                ),
            )
        ),
    )


def namespace_snapshot(
    *,
    observation: AgentDataPlaneNamespaceObservation | None,
    step_index: int = 0,
    static_prompt: str = '{"base_instructions":["Be exact."]}',
    mailbox: str = '{"text":"hello"}',
    data_plane: str = '[Context]\n{"description":"Work"}',
    compacted_until_step_index: int | None = None,
    retained: tuple[AgentGenerationTurn, ...] = (),
) -> AgentPromptSnapshot:
    code_history = (
        CodeHistoryState()
        if compacted_until_step_index is None
        else CodeHistoryState(
            compacted_text="earlier code",
            compacted_until_step_index=StepSeq(compacted_until_step_index),
        )
    )
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=static_prompt,
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Context",
                    body=data_plane,
                    placement=SectionPlacement.DEFINITION,
                ),
            ),
        ),
        retained_turns=retained,
        current_mailbox_content=mailbox,
        current_inbox_message_ids=(MessageId("input-1"),),
        timezone_policy=TimezonePolicy(),
        namespace_observation=observation,
        current_visible_messages=(),
        window_policy=window_policy(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        current_step_index=StepSeq(step_index),
        current_state=None
        if observation is None
        else CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        dashboard_assembly=DashboardAssemblyFacts(
            work_items=(),
            skills=(),
            instruction_files=(),
            code_history=code_history,
        ),
    )
