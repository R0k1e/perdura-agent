"""Pure native execution transitions in the sole Context aggregate."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import StepOperationOrigin
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.conversation_lineage import ConversationHead
from perdura.kernel.context.goal import (
    ContextGoalFailed,
    ContextGoalOutcome,
    ContextGoalReturned,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.reducer import reduce_wait_resolved
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.kernel.execution.code_history_state import (
    advance_code_history_window,
    complete_code_history_compaction,
)
from perdura.kernel.execution.models import (
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationRef,
    NamespaceLineageEntry,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.run.commands import (
    RunContinue,
    RunFail,
    RunReturn,
    RunTransition,
    RunWait,
)
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunChanged,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.models import MUTATING_RUN_PHASES, SETTLED_RUN_PHASES, RunRecord
from perdura.kernel.run.task_grants import end_task_rules
from perdura.primitive.identities import StepId, StepSeq
from pydantic import BaseModel


def reduce_run_message(state: BaseModel, message: Message) -> BaseModel:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="run.reducer.state"
    )
    handler = _MESSAGE_HANDLERS.get(message.meta.name)
    if handler is None:
        raise ValueError("Execution reducer does not own this Message")
    return handler(context, message)


def _reduce_run_started(context: ContextState, message: Message) -> ContextState:
    started = require_closed_frozen_model_instance(
        message.data, model_type=RunStarted, location="run.reducer.start"
    )
    run = context.run(started.run_id)
    if (
        context.record.lifecycle is not ContextLifecycle.OPEN
        or run.phase is not RunPhase.QUEUED
    ):
        raise ValueError("Only a queued Run in an open Context can start")
    if any(other.phase in MUTATING_RUN_PHASES for other in context.open_runs()):
        raise ValueError("Context already has a mutating Run")
    queued = tuple(
        other for other in context.open_runs() if other.phase is RunPhase.QUEUED
    )
    if len(queued) != 1:
        raise ValueError("Execution start requires the sole queued execution")
    return context.with_execution(
        run.model_copy(
            update={
                "phase": RunPhase.RUNNING,
                "attempt": 1,
                "started_at": run.started_at or message.meta.at,
                "transition_message_id": message.meta.id,
                "transitioned_at": message.meta.at,
                "pause_requested": False,
            }
        )
    )


def _reduce_run_changed(context: ContextState, message: Message) -> ContextState:
    payload = require_closed_frozen_model_instance(
        message.data, model_type=RunChanged, location="run.reducer.transition"
    )
    existing = context.run(payload.run.invocation.run_id)
    if (
        existing.invocation != payload.run.invocation
        or existing.configuration != payload.run.configuration
        or existing.driver != payload.run.driver
        or existing.responsible_endpoint_id != payload.run.responsible_endpoint_id
    ):
        raise ValueError("Run transition cannot replace its admission")
    if (
        existing.phase in SETTLED_RUN_PHASES
        and payload.run.phase not in SETTLED_RUN_PHASES
    ):
        raise ValueError("A settled execution cannot be reopened")
    ended = (
        existing.phase not in SETTLED_RUN_PHASES
        and payload.run.phase in SETTLED_RUN_PHASES
    )
    updated = (
        payload.run.model_copy(update={"settled_at": message.meta.at})
        if ended
        else payload.run
    )
    paused = payload.run.phase is RunPhase.PAUSED or context.record.paused
    goal_outcome = (
        _final_failure_outcome(context, updated, message, step_id=None)
        if ended
        else context.record.goal_outcome
    )
    record = context.record
    if paused != record.paused or goal_outcome is not record.goal_outcome:
        record = record.model_copy(
            update={"paused": paused, "goal_outcome": goal_outcome}
        )
    settled = context.with_execution(updated).model_copy(update={"record": record})
    # Task authority expires when its owning goal settles.
    if context.record.goal_outcome is None and goal_outcome is not None:
        return end_task_rules(settled)
    return settled


def _final_failure_outcome(
    context: ContextState,
    run: RunRecord,
    message: Message,
    *,
    step_id: StepId | None,
) -> ContextGoalOutcome | None:
    """The goal's failed outcome when this Run finally failed, else the current one.

    A Run that finally failed, whether the Agent claimed it or a system fault or
    declared limit ended it, settles the goal it worked for as failed with that
    cause; a sandbox failure still owed a recovery settles nothing. Personal's
    goal never settles, and a goal already settled keeps its outcome. A Run
    admitted for a goal the person has since revised settles nothing: the
    revised goal is not the one it worked for.
    """

    current = context.record.goal_outcome
    if is_idle_maintenance(run.invocation):
        return current
    if (
        current is not None
        or run.permission_goal_epoch != context.record.permission_goal_epoch
        or context.record.layer is AgentRole.PERSONAL
        or not run_finally_failed(run)
        or run.error is None
        or run.failure_claim_origin is None
    ):
        return current
    return ContextGoalFailed(
        message_id=message.meta.id,
        occurred_at=message.meta.at,
        execution_id=run.invocation.run_id,
        step_id=step_id,
        error=run.error,
        origin=run.failure_claim_origin,
    )


def _ends_cancelled(
    run: RunRecord,
    step_mode: StepMode,
    terminal: StepTerminal,
    transition: RunTransition,
) -> bool:
    """Whether a settled Step ends its Run cancelled.

    A Step that was itself cancelled does. A Step that completed with a return
    while a cancel was being requested does not: the return is what the Step
    committed, so the Run succeeds and the goal settles with it instead of the
    Step record and the goal disagreeing.
    """

    if terminal.kind is StepTerminalKind.CANCELLED:
        return True
    if run.phase is not RunPhase.CANCELLING:
        return False
    return not (
        isinstance(transition, RunReturn)
        and step_mode not in {StepMode.MAINTENANCE, StepMode.COMPRESSION}
        and terminal.kind is StepTerminalKind.COMPLETED
    )


def _reduce_step_started(context: ContextState, message: Message) -> ContextState:
    started = require_closed_frozen_model_instance(
        message.data, model_type=StepStarted, location="run.reducer.step_started"
    )
    step = started.step
    work = context.work
    for resolution in started.wait_resolutions:
        if (
            step.mode is not StepMode.NORMAL
            or resolution.data.wake_reason is not WorkWaitWakeReason.MATCHING_MESSAGE
        ):
            raise ValueError("Only a normal Step admits matching-message wait outcomes")
        work = reduce_wait_resolved(work, resolution.data)
    if work is not context.work:
        context = context.model_copy(update={"work": work})
    run = context.run(step.run_id)
    if context.has_active_step():
        raise ValueError("The conversation already has an active Step")
    if context.find_step(step.step_id) is not None:
        raise ValueError("Step identity is already committed")
    if run.phase is not RunPhase.RUNNING or run.attempt != step.attempt:
        raise ValueError("Step requires the active Run attempt")
    lineage = context.conversation
    if step.seq != lineage.next_step_seq():
        raise ValueError("Step number must follow the conversation head")
    history = lineage.code_history
    if step.retained_turn_window is not None:
        floor = step.retained_turn_window.evicted_before(int(step.seq))
        first_unrecorded = (
            int(history.raw_tail[-1].step_index) + 1
            if history.raw_tail
            else 0
            if history.compacted_until_step_index is None
            else int(history.compacted_until_step_index) + 1
        )
        history = advance_code_history_window(
            history,
            current_step_index=step.seq,
            retained_turn_window=step.retained_turn_window,
            steps=()
            if floor is None
            else context.prior_history_steps(
                before_seq=StepSeq(floor),
                at_or_above=StepSeq(first_unrecorded),
            ),
        )
    return context.with_execution(
        run.model_copy(update={"step_ids": (*run.step_ids, step.step_id)}),
        step,
    ).model_copy(
        update={
            "conversation": lineage.model_copy(
                update={
                    "head": ConversationHead(
                        step_id=step.step_id, step_seq=step.seq, run_id=step.run_id
                    ),
                    "code_history": history,
                    "latest_window": step.retained_turn_window,
                }
            )
        }
    )


def _reduce_step_exit(context: ContextState, message: Message) -> ContextState:
    exited = require_closed_frozen_model_instance(
        message.data, model_type=StepExitRecorded, location="run.reducer.step_exit"
    )
    step = context.step(exited.step_id)
    run = context.run(exited.run_id)
    if (
        step.context_id != exited.context_id
        or step.run_id != exited.run_id
        or step.attempt != exited.attempt
        or run.attempt != exited.attempt
    ):
        raise ValueError("Step exit requires its exact owner and attempt")
    if step.terminal is not None or context.active_step(exited.run_id) != step:
        raise ValueError("Step exit requires the active Step")
    if run.phase not in {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}:
        raise ValueError("Step exit requires an executing Run")
    if exited.captured_files is not None:
        operations = exited.captured_files.settle(
            context.operations,
            context_id=exited.context_id,
            run_id=exited.run_id,
            origin=StepOperationOrigin(step_id=exited.step_id),
            anchor=message.meta,
        )
        context = context.model_copy(update={"operations": operations})
    terminal = exited.terminal
    execution = exited.execution
    transition = exited.transition
    special = step.mode in {StepMode.MAINTENANCE, StepMode.COMPRESSION}
    expected_phase = project_step_exit_phase(run, step.mode, terminal, transition)
    if exited.phase is not expected_phase:
        raise ValueError("Step exit phase must equal its projected Run outcome")
    if special and isinstance(transition, RunWait):
        raise ValueError("Special Steps cannot wait")
    settled_step = step.model_copy(
        update={
            "execution": execution,
            "terminal": terminal,
            "terminal_message_id": message.meta.id,
            "terminal_at": message.meta.at,
        }
    )
    updates: dict[str, object] = {
        "transition_message_id": message.meta.id,
        "transitioned_at": message.meta.at,
    }
    if exited.first_reachable:
        if (
            not exited.execution
            or any(not name for name in exited.first_reachable)
            or len(set(exited.first_reachable)) != len(exited.first_reachable)
            or set(exited.first_reachable).intersection(run.observed_handle_types)
        ):
            raise ValueError("Step must name newly reachable Handle types exactly once")
        updates["observed_handle_types"] = (
            *run.observed_handle_types,
            *exited.first_reachable,
        )
    if (
        exited.idle is not None
        and exited.phase
        is not {
            RunIdleReason.WAITING: RunPhase.WAITING,
            RunIdleReason.PAUSED: RunPhase.PAUSED,
            RunIdleReason.COMPLETED: RunPhase.SUCCEEDED,
        }[exited.idle]
    ):
        raise ValueError("Step idle observation must match its settled Run phase")
    goal_outcome = context.record.goal_outcome
    # Personal's goal never settles: its return or claimed failure ends a turn,
    # and that turn's task authority, without recording an outcome.
    personal = context.record.layer is AgentRole.PERSONAL
    personal_turn_ended = False
    namespace_head = context.namespace_head
    if terminal.namespace_manifest_sha256 is not None:
        settled_step = settled_step.model_copy(
            update={"namespace_predecessor": context.namespace_head}
        )
        namespace_head = NamespaceLineageEntry(
            run_id=run.invocation.run_id,
            step_id=step.step_id,
            generation=NamespaceGenerationRef(
                step_terminal_message_id=message.meta.id,
                manifest_sha256=terminal.namespace_manifest_sha256,
            ),
        )
    if _ends_cancelled(run, step.mode, terminal, transition):
        updates.update(
            phase=RunPhase.CANCELLED,
            settled_at=message.meta.at,
            pause_requested=False,
        )
    elif isinstance(transition, RunFail):
        claimed = transition.origin is RunFailureClaimOrigin.AGENT_CLAIMED
        personal_turn_ended = personal and claimed
        updates.update(
            phase=RunPhase.FAILED,
            settled_at=message.meta.at,
            error=transition.error,
            failure_claim_origin=transition.origin,
            pause_requested=False,
        )
        goal_outcome = _final_failure_outcome(
            context,
            run.model_copy(update=updates),
            message,
            step_id=exited.step_id,
        )
    elif not special:
        if isinstance(transition, RunReturn):
            if (
                terminal.kind is not StepTerminalKind.COMPLETED
                or terminal.output is None
                or terminal.output.value != transition.value
            ):
                raise ValueError("Run return must be its completed Step value")
            personal_turn_ended = personal
            if goal_outcome is None and not personal:
                goal_outcome = ContextGoalReturned(
                    message_id=message.meta.id,
                    occurred_at=message.meta.at,
                    execution_id=exited.run_id,
                    step_id=exited.step_id,
                    value=transition.value
                    if context.record.goal_signature.return_contract is not None
                    else None,
                    excerpt=terminal.output.value_excerpt
                    if context.record.goal_signature.return_contract is not None
                    else None,
                    public_projection=terminal.output.public_projection
                    if context.record.goal_signature.return_contract is not None
                    else None,
                )
            updates.update(
                phase=RunPhase.SUCCEEDED,
                settled_at=message.meta.at,
                pause_requested=False,
            )
        elif isinstance(transition, RunWait):
            updates.update(
                settled_at=message.meta.at,
                phase=(
                    RunPhase.PAUSED
                    if run.phase is RunPhase.PAUSING
                    else RunPhase.WAITING
                ),
                pause_requested=False,
                wait_message_ids=transition.message_ids,
                wait_reason=transition.reason,
            )
        elif isinstance(transition, RunContinue):
            recover_interrupted_step = (
                run.phase is RunPhase.PAUSING
                and terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
            )
            updates.update(
                phase=(
                    RunPhase.PAUSING
                    if recover_interrupted_step
                    else RunPhase.PAUSED
                    if run.phase is RunPhase.PAUSING
                    else RunPhase.RUNNING
                ),
                pause_requested=recover_interrupted_step,
            )
        else:
            raise ValueError("Unknown Run transition")
    elif expected_phase is RunPhase.SUCCEEDED:
        updates.update(phase=RunPhase.SUCCEEDED, pause_requested=False)
    elif run.phase is RunPhase.PAUSING:
        recover_interrupted_step = (
            terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        )
        updates.update(
            phase=(RunPhase.PAUSING if recover_interrupted_step else RunPhase.PAUSED),
            pause_requested=recover_interrupted_step,
        )
    lineage = context.conversation
    ended = updates.get("phase") in SETTLED_RUN_PHASES
    if ended:
        updates["settled_at"] = message.meta.at
    record = context.record
    paused = record.paused or updates.get("phase") is RunPhase.PAUSED
    if goal_outcome is not record.goal_outcome or paused != record.paused:
        record = record.model_copy(
            update={
                "goal_outcome": goal_outcome,
                "paused": paused,
            }
        )
    history = complete_code_history_compaction(lineage.code_history, settled_step)
    settled = context.with_execution(
        run.model_copy(update=updates), settled_step
    ).model_copy(
        update={
            "record": record,
            "namespace_head": namespace_head,
            "conversation": lineage
            if history is lineage.code_history
            else lineage.model_copy(update={"code_history": history}),
        }
    )
    # Task authority expires when its owning goal settles.
    if personal_turn_ended or (
        context.record.goal_outcome is None and goal_outcome is not None
    ):
        return end_task_rules(settled)
    return settled


def project_step_exit_phase(
    run: RunRecord,
    step_mode: StepMode,
    terminal: StepTerminal,
    transition: RunTransition,
) -> RunPhase:
    """Return the exact Run phase committed by one settled Step."""
    if _ends_cancelled(run, step_mode, terminal, transition):
        return RunPhase.CANCELLED
    if isinstance(transition, RunFail):
        return RunPhase.FAILED
    if step_mode in {StepMode.MAINTENANCE, StepMode.COMPRESSION}:
        if (
            run.phase is RunPhase.PAUSING
            and terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        ):
            return RunPhase.PAUSING
        if step_mode is StepMode.MAINTENANCE and run.phase is RunPhase.RUNNING:
            if is_idle_maintenance(run.invocation):
                return RunPhase.SUCCEEDED
        return RunPhase.PAUSED if run.phase is RunPhase.PAUSING else run.phase
    if isinstance(transition, RunReturn):
        return RunPhase.SUCCEEDED
    if isinstance(transition, RunWait):
        return RunPhase.PAUSED if run.phase is RunPhase.PAUSING else RunPhase.WAITING
    if isinstance(transition, RunContinue):
        if (
            run.phase is RunPhase.PAUSING
            and terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
        ):
            return RunPhase.PAUSING
        return RunPhase.PAUSED if run.phase is RunPhase.PAUSING else RunPhase.RUNNING
    raise ValueError("Unknown Run transition")


_MESSAGE_HANDLERS: dict[
    MessageName, Callable[[ContextState, Message], ContextState]
] = {
    RUN_STARTED: _reduce_run_started,
    RUN_CANCEL_REQUESTED: _reduce_run_changed,
    RUN_PAUSE_REQUESTED: _reduce_run_changed,
    RUN_FAILED: _reduce_run_changed,
    STEP_STARTED: _reduce_step_started,
    STEP_EXIT_RECORDED: _reduce_step_exit,
}
