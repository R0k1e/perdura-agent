"""Recorded Step histories replay the carried state exactly."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.historical_step_commands import START_STEP, StartStep
from helpers.mock_provider import execute_python_completion
from helpers.native_active_run import admit_active_run
from helpers.native_external_runs import (
    NativeExternalRuns,
    historical_external_runs,
)
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.file_read_capture import (
    FILE_READ_OP_OPEN_READ,
    CapturedFileRead,
)
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import UsageMetrics
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL, PARSER_VERSION
from perdura.kernel.execution.step_prompt_record import (
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.usage import (
    characters_per_token_ratio,
    most_recent_measured_input_tokens,
    most_recent_step_context_overflow,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.transcript import run_generation_turns
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

_MODEL_ID = "model"
_SMALL_HISTORY = 30
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:step-walk"),
)


def _snapshot(step_index: int) -> AgentPromptSnapshot:
    """A small recorded prompt whose rendered size grows with the Step."""

    return AgentPromptSnapshot(
        current_state=CurrentState(
            step_index=StepSeq(step_index),
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=StepSeq(step_index),
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content='{"base_instructions":["Be exact."]}',
        context_prefix=ContextPrefix(sections=()),
        retained_turns=(),
        current_mailbox_content=f'{{"text":"turn {step_index}"}}',
        observations_content=f"observed {step_index} " * (1 + step_index % 5),
        current_inbox_message_ids=(MessageId(f"walk-inbox-{step_index}"),),
        timezone_policy=TimezonePolicy(),
    )


async def _one_step(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    label: str,
    *,
    capture: bool = False,
) -> None:
    state = await opened.contexts.snapshot(context_id)
    step = state.active_step(run_id)
    assert step is not None
    operation_id = OperationId(
        derive_operation_id(
            step_id=str(step.step_id), operation_ordinal=DECISION_OPERATION_ORDINAL
        )
    )
    snapshot = _snapshot(int(step.seq))
    definition = recorded_definition_segment(snapshot)
    request_id = CommandId(f"walk-request-{label}")
    started_id = CommandId(f"walk-started-{label}")
    success_id = CommandId(f"walk-success-{label}")
    completion = execute_python_completion(
        f"Walking step {label}.",
        f"step_{label}()",
        usage=UsageMetrics(
            input_tokens=None if int(step.seq) % 3 == 2 else 900 + int(step.seq),
            output_tokens=40,
        ),
    )
    commands = (
        Command(
            command_id=request_id,
            name=RECORD_STEP_DECISION_REQUEST,
            data=RecordStepDecisionRequest(
                operation_id=operation_id,
                context_id=context_id,
                run_id=run_id,
                origin=StepOperationOrigin(step_id=step.step_id),
                request=SyscallRequest(
                    name=MODEL_INFER_SYSCALL,
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "driver": {"kind": "llm", "model_id": _MODEL_ID},
                        "parser_version": PARSER_VERSION,
                    },
                ),
                retained_input_sha256=digest_retained_input(
                    snapshot.model_dump(mode="json")
                ),
                prompt=derive_step_prompt_record(snapshot, step_id=step.step_id),
                definition=None
                if definition is None
                else definition.model_dump(mode="json"),
                message_id=derive_message_id(request_id, 0),
                occurred_at=OccurredAt(20),
                deadline_at=None,
            ),
        ),
        Command(
            command_id=started_id,
            name=RECORD_SYSCALL_EXECUTION_STARTED,
            data=RecordSyscallExecutionStarted(
                operation_id=operation_id,
                message_id=derive_message_id(started_id, 0),
                occurred_at=OccurredAt(21),
            ),
        ),
        Command(
            command_id=success_id,
            name=RECORD_SYSCALL_SUCCESS,
            data=RecordSyscallSuccess(
                operation_id=operation_id,
                result=SyscallResult(value=completion.model_dump(mode="json")),
                message_id=derive_message_id(success_id, 0),
                occurred_at=OccurredAt(22),
            ),
        ),
    )
    for command in commands:
        await opened.commands.submit(
            context_id, command, deadline=actor_test_deadline()
        )
    exit_id = CommandId(f"walk-exit-{label}")
    exit_message = derive_message_id(exit_id, 0)
    output = StepOutput(value=python_value_ref("walk-step-output"))
    captured_read = CapturedFileRead(
        operation_id=OperationId(
            derive_operation_id(step_id=str(step.step_id), operation_ordinal=3)
        ),
        op_name=FILE_READ_OP_OPEN_READ,
        path="/workspace/inputs.csv",
        content_hash="input-content",
        byte_size=12,
    )
    captured = CapturedFileWrite(
        operation_id=OperationId(
            derive_operation_id(step_id=str(step.step_id), operation_ordinal=2)
        ),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path="/workspace/report.txt",
        before_status=WriteContentCaptureStatus.CAPTURED,
        before_text="previous",
        after_status=WriteContentCaptureStatus.CAPTURED,
        after_text=f"done {label}",
    )
    await opened.commands.submit(
        context_id,
        Command(
            command_id=exit_id,
            name=RECORD_STEP_EXIT,
            data=RecordStepExit(
                context_id=context_id,
                run_id=run_id,
                step_id=step.step_id,
                attempt=step.attempt,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED, output=output, error=None
                ),
                transition=RunContinue(),
                execution=StepExecutionRecord(
                    execution_ms=0.0,
                    canonical_code=f"step_{label}()",
                    intent_summary=f"Work on {label}",
                    runtime_context=runtime_context(
                        step_index=int(step.seq),
                        context_id=context_id,
                        run_id=run_id,
                        step_id=step.step_id,
                    ),
                    execution_result=output,
                    text_output=f"done {label}",
                ),
                captured_file_reads=(captured_read,) if capture else (),
                captured_file_writes=(captured,) if capture else (),
                workdir_delta=WorkdirSnapshotDelta(root="/workspace", available=True),
                message_id=exit_message,
                occurred_at=OccurredAt(30),
                source=_SOURCE,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    between = await opened.contexts.snapshot(context_id)
    run = between.run(run_id)
    definitions = opened.contexts.artifacts_for(context_id).message_definitions
    lane = pending_lane_from(definitions)
    admission_id = CommandId(f"walk-admit-{label}")
    await opened.commands.submit(
        context_id,
        Command(
            command_id=admission_id,
            name=START_STEP,
            data=StartStep(
                context_id=context_id,
                run_id=run_id,
                step_id=StepId(f"walk-step-{label}"),
                seq=between.next_step_seq(),
                attempt=step.attempt,
                inbox_message_ids=pending_inbox_ids_for_mode(
                    between, run, StepMode.NORMAL, lane
                ),
                wake_message_ids=next_step_wake_message_ids(
                    between, run, lane, definitions
                ),
                retained_turn_window=RetainedTurnWindow.jumping(
                    bound=10, ceiling=10, floor=0
                ),
                message_id=derive_message_id(admission_id, 0),
                occurred_at=OccurredAt(32),
                source=_SOURCE,
            ),
        ),
        deadline=actor_test_deadline(),
    )


@asynccontextmanager
async def _history(root: Path, *, steps: int, capture: bool = False):
    async with historical_external_runs(root) as opened:
        context_id, run_id, _step = await admit_active_run(opened, key="acting")
        bystander_context, bystander_run, _bystander_step = await admit_active_run(
            opened, key="bystander"
        )
        for index in range(steps):
            await _one_step(
                opened,
                context_id,
                run_id,
                f"grow-{index}",
                capture=capture and index == 0,
            )
        yield opened, context_id, run_id, bystander_context, bystander_run


def _answers(
    state: ContextState, run_id: RunId, bystander: ContextState, bystander_run: RunId
) -> tuple[object, ...]:
    next_index = state.next_step_seq()
    prior = state.prior_history_steps(before_seq=next_index)
    history = state.conversation.code_history
    return (
        state.active_step(run_id),
        bystander.active_step(bystander_run),
        next_index,
        prior,
        state.prior_history_steps(
            before_seq=next_index, at_or_above=StepSeq(int(next_index) - 7)
        ),
        state.steps_of(run_id),
        characters_per_token_ratio(state, state.record.context_id, model_id=_MODEL_ID),
        characters_per_token_ratio(state, state.record.context_id, model_id="other"),
        most_recent_measured_input_tokens(state, _MODEL_ID),
        most_recent_step_context_overflow(state),
        run_generation_turns(state, prior_steps=prior, history=history),
        history,
        state.step_prompts.get(prior[-1].step_id),
    )


@pytest.mark.anyio
async def test_a_carried_answer_is_the_answer_the_whole_history_gives(
    tmp_path: Path,
) -> None:
    async with _history(tmp_path, steps=_SMALL_HISTORY) as (
        opened,
        context_id,
        run_id,
        bystander_context,
        bystander_run,
    ):
        carried = await opened.contexts.snapshot(context_id)
        carried_bystander = await opened.contexts.snapshot(bystander_context)
        definitions = opened.contexts.artifacts_for(context_id).message_definitions
    recovered: list[ContextState] = []
    for owner in (context_id, bystander_context):
        log = await SQLiteMessageLog.open(
            context_store_path(tmp_path, owner),
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(str(owner)),
            validate_history=False,
        )
        try:
            recovered.append(assemble_context_state(await log.read_complete_state()))
        finally:
            await log.close()
    assert _answers(carried, run_id, carried_bystander, bystander_run) == _answers(
        recovered[0], run_id, recovered[1], bystander_run
    )


pytestmark = pytest.mark.contract_family("runtime.execution")
