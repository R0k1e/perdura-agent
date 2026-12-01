"""Canonical Step command preparation and ordered observation assembly."""

from __future__ import annotations

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.reference_input import StepReferenceAvailable
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    derive_context_changed_message_id,
)
from perdura.kernel.context.change_views import context_change_view
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkWaitResolved
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.reducer import reduce_wait_resolved
from perdura.kernel.context.work.wait import WorkWaitWakeReason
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
from perdura.kernel.run.admission_wait_facts import admission_wait_id
from perdura.kernel.run.boundary_admission import admit_run_boundary
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunFail,
    RunWait,
    StartStep,
)
from perdura.kernel.run.compression_result_admission import admit_compression_result
from perdura.kernel.run.decision_support import (
    PreparedRunDecision,
    RunDecisionServices,
    prepare_run_message,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.idle import step_idle_reason
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
)
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    StepExitRecorded,
    StepStarted,
    WaitResolutionAtAdmission,
)
from perdura.kernel.run.no_progress import admit_progress
from perdura.kernel.run.parked_waker import (
    holds_a_declared_waker,
    operation_results_wake,
    parks_until_a_deadline,
    unread_at_park,
)
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.reducer import project_step_exit_phase
from perdura.kernel.run.step_storage import encode_step_observations
from perdura.kernel.run.suspend_deadline import suspend_deadline_registration
from perdura.kernel.run.wait_settlement import plan_run_wait_settlements
from perdura.kernel.run.work_attribution import step_work_scope
from perdura.primitive.identities import LogPosition, MessageId, StepSeq
from pydantic import BaseModel


def decide_start_step(
    data: StartStep, context: ContextState, services: RunDecisionServices
) -> PreparedRunDecision:
    run = context.run(data.run_id)
    pending_lane = services.pending_lane
    expected = pending_inbox_ids_for_mode(context, run, data.mode, pending_lane)
    expected_wake = next_step_wake_message_ids(
        context, run, pending_lane, services.message_definitions
    )
    if data.inbox_message_ids != expected or data.wake_message_ids != expected_wake:
        raise ValueError("Step inputs must equal the exact committed pending lane")
    if tuple(item.reference_id for item in data.reference_inputs) != tuple(
        item.reference_id for item in context.references
    ):
        raise ValueError(
            "Step references must cover its exact Context reference inputs"
        )
    for binding, reference in zip(
        data.reference_inputs, context.references, strict=True
    ):
        if (
            binding.source_context_id != reference.source_context_id
            or binding.export_id != reference.export_id
            or binding.label != reference.label
        ):
            raise ValueError("Step reference binding belongs to another source")
        if (
            isinstance(binding, StepReferenceAvailable)
            and reference.version is not None
            and binding.version != reference.version
        ):
            raise ValueError("Pinned reference input must use its exact version")
    name = STEP_STARTED
    step = StepProjection(
        context_id=data.context_id,
        run_id=data.run_id,
        step_id=data.step_id,
        seq=data.seq,
        attempt=data.attempt,
        started_message_id=data.message_id,
        started_at=data.occurred_at,
        inbox_message_ids=data.inbox_message_ids,
        wake_message_ids=data.wake_message_ids,
        mode=data.mode,
        retained_turn_window=data.retained_turn_window,
        code_history_compaction=data.code_history_compaction,
        reference_inputs=data.reference_inputs,
    )
    scoped = step.model_copy(
        update={
            "work_item_ids": step_work_scope(
                context, step, services.message_definitions
            )
        }
    )
    return prepare_run_message(data, context, name, StepStarted(step=scoped))


def decide_record_step_exit(
    data: RecordStepExit, context: ContextState, services: RunDecisionServices
) -> PreparedRunDecision:
    execution_config = services.execution_config
    pending_lane = services.pending_lane
    results_wake = operation_results_wake(services.message_definitions)
    data = _continue_special_step(data, context)
    data = admit_compression_result(data, context)
    data = admit_run_boundary(
        data,
        context,
        will_be_woken=isinstance(data.transition, RunWait)
        and (
            parks_until_a_deadline(data)
            or holds_a_declared_waker(
                context,
                data.run_id,
                pending_lane=pending_lane,
                operation_results_wake=results_wake,
                definitions=services.message_definitions,
            )
        ),
    )
    data, no_progress_since = admit_progress(
        data,
        context,
        max_steps_without_progress=execution_config.max_steps_without_progress,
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
    waits = plan_run_wait_settlements(
        context,
        data.run_id,
        definitions=message_definitions,
        occurred_at=data.occurred_at,
        report_condition_failures=False,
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
        *waits,
        anchor,
        *(step_check_receipt_messages(data) if continues_context else ()),
        *suspend_deadline_registration(data, context.schedules),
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


def step_start_messages(
    data: StartStep,
    context: ContextState,
    message: Message,
    services: RunDecisionServices,
) -> tuple[Message, ...]:
    message_definitions = services.message_definitions
    waits = (
        plan_run_wait_settlements(
            context,
            data.run_id,
            definitions=message_definitions,
            occurred_at=data.occurred_at,
            report_condition_failures=True,
        )
        if data.mode is StepMode.NORMAL
        else ()
    )
    if not waits:
        return (message,)
    current: BaseModel = context
    resolutions: list[WaitResolutionAtAdmission] = []
    positions = []
    folded: dict[MessageId, int] = {}
    resolution_ids = {
        wait.meta.id
        for wait in waits
        if isinstance(wait.data, WorkWaitResolved)
        and wait.data.wake_reason is WorkWaitWakeReason.MATCHING_MESSAGE
    }
    # A late physical sibling cannot pass a previously visible notice.
    # Only the suffix following those siblings becomes the admission prelude.
    last_physical = max(
        (
            index
            for index, wait in enumerate(waits)
            if wait.meta.id not in resolution_ids
            and not (
                wait.meta.name == CONTEXT_CHANGED
                and wait.meta.caused_by in resolution_ids
            )
        ),
        default=-1,
    )
    for index, wait in enumerate(waits):
        definition = message_definitions.resolve_current(wait.meta.name)
        payload = wait.data
        if (
            isinstance(payload, WorkWaitResolved)
            and payload.wake_reason is WorkWaitWakeReason.MATCHING_MESSAGE
        ):
            folded[wait.meta.id] = len(resolutions)
            resolutions.append(
                WaitResolutionAtAdmission(caused_by=wait.meta.caused_by, data=payload)
            )
            # The resolution is internal. Its Context change is the ordinary
            # input and stays before the Step's reservation.
            projected = require_closed_frozen_model_instance(
                current,
                model_type=ContextState,
                location="run.step_start.wait_projection",
            )
            current = projected.model_copy(
                update={"work": reduce_wait_resolved(projected.work, payload)}
            )
            continue
        entry = (
            folded.get(wait.meta.caused_by) if wait.meta.caused_by is not None else None
        )
        if entry is not None:
            if wait.meta.name != CONTEXT_CHANGED:
                raise ValueError(
                    "Only the Context change refers to the admission's wait resolution"
                )
            resolution = resolutions[entry]
            locator = admission_wait_id(message.meta.id, entry)
            if index > last_physical and isinstance(payload, ContextChanged):
                resolutions[entry] = resolution.model_copy(
                    update={"context_change": payload}
                )
                view = context_change_view(message, entry, payload, cause=locator)
                current = finish_context_message(
                    current,
                    position=LogPosition(
                        int(context.log_position) + len(positions) + 1
                    ),
                    schema_version=definition.schema_version,
                    message=view,
                    definitions=message_definitions,
                )
                continue
            # Earlier notices still precede the physical sibling that followed
            # them. Their physical edge refers to the prior committed input.
            wait = wait.model_copy(
                update={
                    "meta": wait.meta.model_copy(
                        update={
                            "id": derive_context_changed_message_id(locator),
                            "caused_by": resolution.caused_by,
                        }
                    )
                }
            )
        positions.append(wait)
        current = finish_context_message(
            definition.reducer(current, wait),
            position=LogPosition(int(context.log_position) + len(positions)),
            schema_version=definition.schema_version,
            message=wait,
            definitions=message_definitions,
        )
    projected = require_closed_frozen_model_instance(
        current, model_type=ContextState, location="run.step_start.wait_projection"
    )
    run = projected.run(data.run_id)
    started = require_closed_frozen_model_instance(
        message.data, model_type=StepStarted, location="run.step_start.wait_outcomes"
    )
    with_outcomes = started.step.model_copy(
        update={
            "inbox_message_ids": pending_inbox_ids_for_mode(
                projected, run, data.mode, services.pending_lane
            ),
            "wake_message_ids": next_step_wake_message_ids(
                projected, run, services.pending_lane, message_definitions
            ),
        }
    )
    scoped = with_outcomes.model_copy(
        update={
            "work_item_ids": step_work_scope(
                projected, with_outcomes, message_definitions, tuple(resolutions)
            )
        }
    )
    return (
        *positions,
        message.model_copy(
            update={
                "data": StepStarted(step=scoped, wait_resolutions=tuple(resolutions))
            }
        ),
    )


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
