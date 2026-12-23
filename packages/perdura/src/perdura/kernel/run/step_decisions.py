"""Record the exit of a Step that runtime loss interrupted.

No Host runs Steps any more. The only Step exit still decided is the one
upgrade recovery closes an interrupted Step with: it fails or cancels the
Step and states what is durably known about how far its code got.
"""

from __future__ import annotations

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.execution.step_check_receipt_assembly import (
    step_check_receipt_messages,
)
from perdura.kernel.execution.step_report import build_step_report
from perdura.kernel.execution.step_write_receipt_assembly import (
    build_step_write_receipt,
)
from perdura.kernel.execution.step_write_receipt_budget import (
    CheckableWorkItemCandidate,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.commands import RecordStepExit
from perdura.kernel.run.decision_support import (
    PreparedRunDecision,
    RunDecisionServices,
    prepare_run_message,
)
from perdura.kernel.run.idle import step_idle_reason
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    StepExitRecorded,
)
from perdura.kernel.run.reducer import project_step_exit_phase
from perdura.kernel.run.step_storage import encode_step_observations


def decide_record_step_exit(
    data: RecordStepExit, context: ContextState, services: RunDecisionServices
) -> PreparedRunDecision:
    del services
    name = STEP_EXIT_RECORDED
    execution = data.execution
    if execution is not None:
        recent_prior_ids = run_by_id(context, data.run_id).step_ids[-33:-1]
        previous = next(
            (
                (step.terminal_message_id, step.execution)
                for step_id in reversed(recent_prior_ids)
                if (step := legacy_steps.step_by_id(context, step_id)).execution
                is not None
                and step.terminal_message_id is not None
            ),
            None,
        )
        execution = encode_step_observations(execution, previous)
    payload = StepExitRecorded(
        context_id=data.context_id,
        run_id=data.run_id,
        step_id=data.step_id,
        attempt=data.attempt,
        terminal=data.terminal,
        execution=execution,
        transition=data.transition,
        # Recovery never observed the interrupted code's namespace, so no
        # Handle type became reachable through it.
        first_reachable=(),
        phase=project_step_exit_phase(
            run_by_id(context, data.run_id),
            legacy_steps.step_by_id(context, data.step_id).mode,
            data.terminal,
            data.transition,
        ),
        captured_files=(
            CapturedFileOperations(
                writes=data.captured_file_writes, reads=data.captured_file_reads
            )
            if data.captured_file_writes or data.captured_file_reads
            else None
        ),
    )
    return prepare_run_message(data, context, name, payload)


def step_exit_messages(
    data: RecordStepExit,
    context: ContextState,
    message: Message,
    reduced: ContextState,
    services: RunDecisionServices,
) -> tuple[Message, ...]:
    message_definitions = services.message_definitions
    continues_context = run_by_id(reduced, data.run_id).phase not in {
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
    }
    exited = require_closed_frozen_model_instance(
        message.data, model_type=StepExitRecorded, location="run.exit.consequences"
    )
    report = (
        build_step_report(
            data,
            context,
            first_reachable=exited.first_reachable,
        )
        if continues_context
        else None
    )
    receipt = build_step_write_receipt(
        data,
        context.operations,
        checkable_work_item_candidates=tuple(
            CheckableWorkItemCandidate(
                goal=item.goal,
                done_when_source="\n".join(item.done_when),
            )
            for item in context.work.open_items(data.context_id)
            if item.phase is WorkPhase.ACTIVE and item.done_when
        ),
    )
    exit_facts = exited.model_copy(update={"report": report, "write_receipt": receipt})
    anchor = message.model_copy(update={"data": exit_facts})
    timed = (
        anchor,
        *(step_check_receipt_messages(data) if continues_context else ()),
    )
    if exited.phase not in {RunPhase.WAITING, RunPhase.SUCCEEDED, RunPhase.PAUSED}:
        return timed
    idle = step_idle_reason(context, data, timed, message_definitions)
    if idle is None:
        return timed
    settled = anchor.model_copy(
        update={"data": exit_facts.model_copy(update={"idle": idle})}
    )
    return tuple(settled if fact is anchor else fact for fact in timed)
