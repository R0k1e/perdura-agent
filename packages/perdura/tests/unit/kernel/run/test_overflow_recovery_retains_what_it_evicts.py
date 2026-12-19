"""The native overflow planner's recorded window is also the renderer's window."""

from __future__ import annotations

import pytest
from helpers.conversation_state import conversation_of
from helpers.long_context_history import MODEL_ID, long_context
from helpers.namespace_snapshots import namespace_snapshot, retained_turn
from helpers.native_run_communication import FamilyContext
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.agent_context import (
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
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.provider import ProviderErrorCode
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import render_agent_prompt
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.code_history_state import render_code_history
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import StartStep
from perdura.kernel.run.context_budget_unrelievable import (
    RecordContextBudgetUnrelievable,
)
from perdura.kernel.run.continuation import RunContinuation
from perdura.kernel.run.continuation_planner import (
    CurrentStateRunContinuationPlanner,
    RunStepAdmission,
)
from perdura.kernel.run.definitions import START_STEP
from perdura.kernel.run.transcript import run_generation_turns
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
)


@pytest.mark.anyio
async def test_recovery_step_retains_what_code_history_did_not_evict() -> None:
    recorded = long_context(runs=1, steps_per_run=3, messages_per_run=0).state
    first, failed = recorded.steps[:2]
    failed = failed.model_copy(
        update={
            "execution": failed.execution.model_copy(update={"execution_result": None}),
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                failure_origin=StepFailureOrigin.LIVE,
                output=None,
                error=StepError(
                    category=ErrorCategory.RESOURCE_EXHAUSTED,
                    developer=DeveloperDiagnostic(
                        summary="Model inference failed after provider reliability processing"
                    ),
                    agent_sentence="Model inference failed after provider reliability processing",
                    location="LiveAgentStepExecution.run.decision",
                ),
            ),
        }
    )
    prompts = []
    operations = []
    prompt_definitions = recorded.prompt_definitions
    fronts = {}
    for step in (first, failed):
        operation = recorded.operations.decision_of(step.step_id)
        assert operation is not None
        snapshot = namespace_snapshot(
            observation=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            mailbox=f'{{"text":"step {step.seq}"}}',
            retained=()
            if step.seq == 0
            else (
                retained_turn(
                    str(step.run_id),
                    0,
                    mailbox="r" * 5000,
                    completion=None,
                ),
            ),
        ).model_copy(update={"current_inbox_message_ids": step.inbox_message_ids})
        prompt = derive_step_prompt_record(snapshot, step_id=step.step_id)
        front = recorded_definition_segment(snapshot)
        prompt_definitions = prompt_definitions.recorded_if_absent(
            prompt.definition_digest, front
        )
        fronts[step.step_id] = front
        prompts.append(prompt)
        if step.seq == 1:
            operation = operation.model_copy(
                update={
                    "phase": OperationPhase.SETTLED,
                    "outcome": OperationOutcome.FAILED,
                    "result": None,
                    "error": SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode(ProviderErrorCode.CONTEXT_OVERFLOW.value),
                        developer=DeveloperDiagnostic(
                            summary="Model inference failed after provider reliability processing"
                        ),
                        agent_sentence="Model inference failed after provider reliability processing",
                        details={},
                    ),
                }
            )
        operations.append(operation)
    run = recorded.runs[0].model_copy(
        update={
            "step_ids": (first.step_id, failed.step_id),
        }
    )
    current = recorded.model_copy(
        update={
            "runs": (run,),
            "steps": (first, failed),
            "conversation": conversation_of(
                (first, failed),
                latest_window=RetainedTurnWindow.jumping(bound=2, ceiling=2, floor=0),
            ),
            "operations": OperationState(operations=tuple(operations)),
            "step_prompts": StepPromptState(records=tuple(prompts)),
            "prompt_definitions": prompt_definitions,
        }
    )
    current = ContextState.model_validate(current.model_dump(mode="python"))
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    planner = CurrentStateRunContinuationPlanner(
        message_definitions=definitions,
        retained_turn_window=RetainedTurnWindow.jumping(bound=2, ceiling=2, floor=0),
        compactable_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        context_budget_measured_factor=0.95,
        context_budget_estimated_factor=0.92,
        model_context_windows={MODEL_ID: 1_000_000},
        code_context_keep_steps=1,
        replay_retained_calls=False,
    )
    # Nothing is compactable yet, so the overflow takes the recorded last
    # resort: the crossing is recorded first, then turns are dropped.
    crossing = planner.plan(
        current,
        run,
        enabling_message_id=failed.terminal_message_id,
        occurred_at=failed.terminal_at,
    )
    assert isinstance(crossing, RunContinuation)
    assert isinstance(crossing.command.data, RecordContextBudgetUnrelievable)
    current = current.model_copy(
        update={
            "conversation": current.conversation.model_copy(
                update={"context_budget_crossings": (crossing.command.data.crossing,)}
            )
        }
    )
    admission = planner.plan(
        current,
        run,
        enabling_message_id=failed.terminal_message_id,
        occurred_at=failed.terminal_at,
    )
    assert isinstance(admission, RunStepAdmission)
    window = admission.retained_turn_window
    assert window.mode is RetainedTurnWindowMode.JUMPING
    assert window.floor is not None and window.floor >= 1

    # The canonical StartStep reducer folds exactly the planner's window;
    # no independent composition policy supplies the admission floor.
    context = FamilyContext(current)
    recovery_id = StepId("recovery-step")
    await context.submit(
        Command(
            command_id=CommandId("recovery-start"),
            name=START_STEP,
            data=StartStep(
                context_id=current.record.context_id,
                run_id=run.invocation.run_id,
                step_id=recovery_id,
                seq=StepSeq(2),
                attempt=run.attempt,
                inbox_message_ids=admission.inbox_message_ids,
                wake_message_ids=admission.wake_message_ids,
                mode=admission.mode,
                retained_turn_window=window,
                code_history_compaction=admission.code_history_compaction,
                message_id=MessageId("recovery-started"),
                occurred_at=OccurredAt(100),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test:overflow-recovery"),
                ),
            ),
        )
    )
    state = context.state
    recovery = state.step(recovery_id)
    assert recovery.retained_turn_window == window
    history = state.conversation.code_history
    rendered_code_history = render_code_history(history)
    assert rendered_code_history is not None
    assert "Step 0" in rendered_code_history
    prior_turns = run_generation_turns(
        state,
        prior_steps=state.prior_history_steps(before_seq=StepSeq(2)),
        history=history,
    )
    assert {int(turn.step_index) for turn in prior_turns} == {0, 1}
    prior_turns = tuple(
        turn.model_copy(update={"definition": fronts[turn.step_id]})
        for turn in prior_turns
    )
    snapshot = render_agent_prompt(
        run_started_at=run.started_at,
        context=AgentContext(
            definition=AgentDefinition(
                base_instructions=("Follow the committed context.",)
            ),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id=current.record.context_id, instructions="Work"
                ),
                skills=(),
                code_history=rendered_code_history,
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        run=state.run(run.invocation.run_id),
        step_index=StepSeq(2),
        prior_turns=prior_turns,
        window_policy=AgentPromptWindowPolicy(
            observation_window=window.bound,
            code_context_keep_steps=1,
            retained_turn_window_mode=window.mode,
            ceiling=window.ceiling,
            floor=window.floor,
            replay_retained_calls=False,
        ),
        namespace=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
    )
    retained_indexes = {int(turn.step_index) for turn in snapshot.retained_turns}
    assert all(index >= (window.floor or 0) for index in retained_indexes)
    assert 0 not in retained_indexes
    assert 1 in retained_indexes
    pre_fix_policy = AgentPromptWindowPolicy(
        observation_window=2,
        code_context_keep_steps=1,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )
    pre_fix_retained = pre_fix_policy.retained_turn_window().retain(prior_turns)
    assert 0 in {int(turn.step_index) for turn in pre_fix_retained}
