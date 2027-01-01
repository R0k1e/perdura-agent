"""Recorded native Context history shared by export and read-model tests.

Runs share the Context operator Channel and own independent Steps and prompts.
Only the newest Run is active; older Runs have settled.
"""

from __future__ import annotations

from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneFunction,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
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
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.run.models import (
    RunInvocation,
    RunRecord,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

from helpers.window_policies import window_policy

LONG_CONTEXT_ID = ContextId("long-context")
MODEL_ID = "model-recorded"
_STATIC_PROMPT = '{"base_instructions":["Be exact.","Cite what you read."]}'


def _run_id(run_index: int) -> RunId:
    return RunId(f"run-{run_index}")


def _step_id(run_id: RunId, step_index: int) -> StepId:
    return StepId(f"{run_id}:step-{step_index}")


def _context_record() -> ContextRecord:
    return ContextRecord(
        context_id=LONG_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Long Context",
        instructions="Write the long report",
        responsible_endpoint_id=context_endpoint_id(LONG_CONTEXT_ID),
    )


def _run(run_index: int, *, phase: RunPhase) -> RunRecord:
    run_id = _run_id(run_index)
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=LONG_CONTEXT_ID,
            run_id=run_id,
            operation_id=OperationId(f"{run_id}:admission"),
        ),
        responsible_endpoint_id=context_endpoint_id(LONG_CONTEXT_ID),
        driver=LlmDriverSpec(
            kind=DriverKind.LLM, model_id=MODEL_ID, description="Work"
        ),
        configuration=resolve_context(ContextLineage(nodes=(_context_record(),))),
        phase=phase,
        attempt=AttemptOrdinal(1),
        admitted_message_id=MessageId(f"{run_id}:admitted"),
        admitted_at=OccurredAt(1),
        transition_message_id=MessageId(f"{run_id}:transitioned"),
        transitioned_at=OccurredAt(2),
        started_at=OccurredAt(2),
        settled_at=OccurredAt(9000) if phase is RunPhase.SUCCEEDED else None,
        system_recovery_ceiling=3,
    )


def _observation(step_index: int) -> AgentDataPlaneNamespaceObservation:
    """A namespace that grows, rewrites, drops and re-creates names over time."""

    live = [index for index in range(step_index % 7 + 1) if index != 3]
    return AgentDataPlaneNamespaceObservation(
        read_public_paths=tuple(
            f"value_{index}" for index in live if (index + step_index) % 2 == 0
        ),
        functions=tuple(
            AgentDataPlaneFunction(
                public_path=f"fn_{index}",
                signature=f"fn_{index}(frame) -> frame",
                documentation_summary="Transform one frame.",
                is_coroutine=False,
                created_step_id=StepId("step-0"),
                last_modified_step_id=StepId("step-0"),
            )
            for index in range(step_index % 3)
        ),
        handles=(),
        variables=tuple(
            AgentDataPlaneVariable(
                public_path=f"value_{index}",
                value_type="DataFrame" if index % 2 else "int",
                bounded_value_excerpt=f"value {index} at step {step_index // 2}",
                estimated_bytes=1_024 * (index + 1),
            )
            for index in live
        ),
        variable_memory_total_bytes=1_024 * sum(index + 1 for index in live),
    )


def _snapshot(run_id: RunId, step_index: int, *, seq: int) -> AgentPromptSnapshot:
    observation = _observation(step_index)
    sections = (
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.VARIABLES,
            title="Variables",
            body="\n".join(
                f"{variable.public_path}: {variable.value_type}"
                for variable in observation.variables
            ),
            placement=SectionPlacement.STATE,
        ),
    )
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=_STATIC_PROMPT,
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Run",
                    body=f'{{"description":"Work on {run_id}"}}',
                    placement=SectionPlacement.DEFINITION,
                ),
            ),
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            sections=sections,
            step_index=StepSeq(seq),
            full_reason=FullStateReason.NO_ANCHOR,
            full_sections=sections,
        ),
        retained_turns=(),
        current_mailbox_content=f'{{"text":"turn {step_index} of {run_id}"}}',
        observations_content=(
            "" if step_index == 0 else f"observed {step_index - 1} " * 20
        ),
        current_inbox_message_ids=(MessageId(f"{run_id}:inbox-{step_index}"),),
        current_step_index=StepSeq(seq),
        timezone_policy=TimezonePolicy(),
        namespace_observation=observation,
        current_visible_messages=(),
        window_policy=window_policy(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=DashboardAssemblyFacts(
            work_items=(),
            skills=(),
            instruction_files=(),
            code_history=CodeHistoryState(),
        ),
    )


def _completion(run_id: RunId, step_index: int) -> ModelCompletion:
    return ModelCompletion(
        content=f"Working on {run_id}.",
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(
                call_id=f"{run_id}:call-{step_index}",
                name="execute_python",
                arguments={"code": f"step_{step_index}()"},
            ),
        ),
        usage=UsageMetrics(
            input_tokens=1_000 + 37 * step_index,
            cached_input_tokens=800 + 11 * step_index,
            cache_write_input_tokens=5,
            output_tokens=40 + step_index % 9,
            total_tokens=1_040 + 37 * step_index + step_index % 9,
        ),
    )


def _decision(
    run_id: RunId,
    step_index: int,
    *,
    requested_at: float,
    settled: bool,
) -> OperationRecord:
    step_id = _step_id(run_id, step_index)
    operation = OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(
            derive_operation_id(
                step_id=str(step_id),
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        ),
        context_id=LONG_CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName("model.infer"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "driver": {
                    "kind": "llm",
                    "model_id": MODEL_ID,
                    "description": "Work",
                },
                "parser_version": "execute-python-tool-v1",
            },
        ),
        request_message_id=MessageId(f"{step_id}:decision:requested"),
        requested_at=OccurredAt(requested_at),
        deadline_at=OccurredAt(requested_at + 60.0),
        phase=OperationPhase.REQUEST_COMMITTED,
    )
    if not settled:
        return operation
    return operation.model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId(f"{step_id}:decision:succeeded"),
            "terminal_at": OccurredAt(requested_at + 1.5),
            "result": SyscallResult(
                value=_completion(run_id, step_index).model_dump(mode="json")
            ),
        }
    )


__all__ = [
    "LONG_CONTEXT_ID",
    "MODEL_ID",
]
