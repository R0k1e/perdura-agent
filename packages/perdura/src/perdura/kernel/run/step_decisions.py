"""Canonical Step command preparation and ordered observation assembly."""

from __future__ import annotations

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.execution.handle_reachability import (
    first_reachable_handle_types,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_check_receipt_assembly import (
    step_check_receipt_messages,
)
from perdura.kernel.execution.step_interruption import (
    StepFailureOrigin,
)
from perdura.kernel.execution.step_report import build_step_report
from perdura.kernel.execution.step_write_receipt_assembly import (
    build_step_write_receipt,
)
from perdura.kernel.execution.step_write_receipt_budget import (
    CheckableWorkItemCandidate,
)
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunFail,
    RunWait,
)
from perdura.kernel.run.compression_result_admission import admit_compression_result
from perdura.kernel.run.decision_support import (
    PreparedRunDecision,
    RunDecisionServices,
    prepare_run_message,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.idle import step_idle_reason
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    StepExitRecorded,
)
from perdura.kernel.run.no_progress import admit_progress
from perdura.kernel.run.parked_waker import (
    operation_results_wake,
    unread_at_park,
)
from perdura.kernel.run.reducer import project_step_exit_phase
from perdura.kernel.run.step_storage import encode_step_observations
from perdura.primitive.identities import StepSeq


def decide_record_step_exit(
    data: RecordStepExit, context: ContextState, services: RunDecisionServices
) -> PreparedRunDecision:
    execution_config = services.execution_config
    data = _continue_special_step(data, context)
    data = admit_compression_result(data, context)
    data, no_progress_since = admit_progress(
        data,
        context,
        max_steps_without_progress=execution_config.max_code_runs_without_progress,
    )
    if data.terminal.kind is StepTerminalKind.ERROR and not isinstance(
        data.transition, RunFail
    ):
        error = data.terminal.error
        if error is None:
            raise ValueError("Errored Step requires its error")
        data = data.model_copy(
            update={
                "transition": RunFail(
                    error=RunFailure(
                        category=error.category,
                        developer=error.developer,
                        agent_sentence=error.agent_sentence,
                        exit_code=1,
                    ),
                    origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
                )
            }
        )
    name = STEP_EXIT_RECORDED
    execution = data.execution
    if execution is not None:
        recent_prior_ids = context.run(data.run_id).step_ids[-33:-1]
        previous = next(
            (
                (step.terminal_message_id, step.execution)
                for step_id in reversed(recent_prior_ids)
                if (step := context.step(step_id)).execution is not None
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
        first_reachable=first_reachable_handle_types(data, context),
        phase=project_step_exit_phase(
            context.run(data.run_id),
            context.step(data.step_id).mode,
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
    return prepare_run_message(
        data, context, name, payload, no_progress_since=no_progress_since
    )


def step_exit_messages(
    data: RecordStepExit,
    context: ContextState,
    message: Message,
    reduced: ContextState,
    no_progress_since: StepSeq | None,
    services: RunDecisionServices,
) -> tuple[Message, ...]:
    message_definitions = services.message_definitions
    continues_context = reduced.run(data.run_id).phase not in {
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
    }
    exited = require_closed_frozen_model_instance(
        message.data, model_type=StepExitRecorded, location="run.exit.consequences"
    )
    unread = unread_at_park(
        data,
        context,
        pending_lane=services.pending_lane,
        operation_results_wake=operation_results_wake(message_definitions),
        definitions=message_definitions,
    )
    report = (
        build_step_report(
            data,
            context,
            first_reachable=exited.first_reachable,
            unread_at_park=unread,
            no_progress_since=no_progress_since,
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


def _continue_special_step(
    command: RecordStepExit, context: ContextState
) -> RecordStepExit:
    step = context.step(command.step_id)
    if step.mode is StepMode.NORMAL or isinstance(command.transition, RunContinue):
        return command
    if (
        isinstance(command.transition, RunFail)
        and command.transition.origin is not RunFailureClaimOrigin.AGENT_CLAIMED
    ):
        return command
    terminal = command.terminal
    execution = command.execution
    if isinstance(command.transition, RunWait):
        terminal = StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            error=StepError(
                category=ErrorCategory.POLICY_DENIED,
                developer=DeveloperDiagnostic(
                    summary=f"{step.mode.value} Steps cannot wait"
                ),
                agent_sentence=stated_text_sentence(
                    None,
                    f"{step.mode.value} Steps cannot wait",
                    FailureClause.DID_NOT_COMPLETE,
                    subject="This Step",
                ),
                location="run.record_step_exit",
            ),
            execution_result=execution.execution_result
            if execution is not None
            else None,
            failure_origin=StepFailureOrigin.LIVE,
        )
    elif terminal.kind is StepTerminalKind.ERROR:
        if not isinstance(command.transition, RunFail):
            return command
        output = StepOutput(value=None)
        terminal = StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=output,
            error=None,
            namespace_manifest_sha256=terminal.namespace_manifest_sha256,
        )
        if execution is not None:
            execution = execution.model_copy(update={"execution_result": output})
    return command.model_copy(
        update={
            "terminal": terminal,
            "execution": execution,
            "transition": RunContinue(),
        }
    )
