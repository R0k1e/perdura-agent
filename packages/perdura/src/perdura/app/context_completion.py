"""Event-driven Context reporting over canonical goals, Steps and child calls."""

from __future__ import annotations

import difflib
import hashlib
from collections.abc import Mapping
from time import monotonic
from typing import Protocol

import anyio
from perdura.abi.context import ContextGoalStatus, ContextLifecycle
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.channel import OperationCommunicationOrigin
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    TimeoutBoundaryError,
    boundary_result,
)
from perdura.app.context_goal_projection import (
    finally_failed_execution_error,
    project_context_goal,
)
from perdura.app.context_use_cases import ContextResultRuntime
from perdura.app.file_diffs import step_file_changes
from perdura.contracts.context_goal import (
    ContextGoalError,
    ContextGoalResultView,
)
from perdura.contracts.public.context_completion import (
    ContextChangedFile,
    ContextCompletionReport,
    ContextFileWrite,
    ContextPendingInteraction,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.transform import project_agent_interaction_request
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import validate_live_operation_permission_origin
from perdura.kernel.context.goal_status import context_goal_status, finally_failed_run
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import interaction_request_headline
from perdura.kernel.execution.usage import iter_inference_usage, total_usage
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.inbox_lane import pending_lane_from
from perdura.kernel.run.models import MUTATING_RUN_PHASES
from perdura.kernel.run.parked_waker import (
    holds_a_declared_waker,
    operation_results_wake,
)
from perdura.primitive.identities import ContextId, RunId
from returns.result import Failure, Result


class ContextCompletionRuntime(ContextResultRuntime, Protocol):
    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[PostedCommunicationMessage, ...]: ...

    def definitions(
        self, context_id: ContextId
    ) -> EffectiveMessageDefinitionRegistry: ...


class ContextCompletionDiagnostics(Protocol):
    def list_records(
        self, *, context_id: ContextId
    ) -> tuple[RuntimeDiagnosticRecord, ...]: ...


def goal_family(
    states: tuple[ContextState, ...], context_id: ContextId
) -> tuple[ContextState, ...]:
    """A child call belongs to the Context that created its goal."""
    indexed = {state.record.context_id: state for state in states}
    if len(indexed) != len(states):
        raise ValueError("Context report requires unique Context snapshots")
    creators = {
        member_id: None
        if state.record.goal_signature.creator is None
        else state.record.goal_signature.creator.context_id
        for member_id, state in indexed.items()
    }
    return tuple(indexed[member] for member in _goal_family_ids(creators, context_id))


def _goal_family_ids(
    creators: Mapping[ContextId, ContextId | None], context_id: ContextId
) -> tuple[ContextId, ...]:
    if context_id not in creators:
        raise KeyError(context_id)
    family = [context_id]
    owners = {context_id}
    while True:
        children = tuple(
            member
            for member, creator in creators.items()
            if member not in owners and creator in owners
        )
        if not children:
            return tuple(family)
        family.extend(children)
        owners.update(children)


def project_context_completion(
    state: ContextState,
    *,
    family: tuple[ContextState, ...],
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    interaction: ContextPendingInteraction | None = None,
) -> ContextCompletionReport:
    goal = project_context_goal(state)
    failed = finally_failed_run(state)
    final = next(
        (step for step in reversed(state.steps) if step.terminal is not None), None
    )
    started = tuple(run.started_at for run in state.runs if run.started_at is not None)
    outcome = state.record.goal_outcome
    return ContextCompletionReport(
        context_id=goal.context_id,
        status=goal.status,
        output=goal.output,
        error=_provider_classification(
            goal.error,
            diagnostics,
            (None if failed is None else failed.invocation.run_id)
            if outcome is None
            else outcome.execution_id,
        ),
        usage=total_usage(
            tuple(
                record.usage
                for member in family
                for record in iter_inference_usage(member, member.record.context_id)
            )
            + tuple(
                entry.record.usage for member in family for entry in member.run_names
            )
        ),
        execution_status=context_execution_status(state),
        execution_error=_execution_error(state, diagnostics),
        own_step_count=len(state.steps),
        step_count=sum(len(member.steps) for member in family),
        duration_ms=None
        if not started or outcome is None
        else max(0.0, float(outcome.occurred_at - min(started)) * 1000),
        active_duration_ms=sum(
            max(0.0, float(step.terminal_at - step.started_at) * 1000)
            for member in family
            for step in member.steps
            if step.terminal_at is not None
        ),
        interaction=interaction,
        summary=None
        if final is None or final.execution is None
        else final.execution.intent_summary,
        changed_files=_changed_files(family),
        retry_count=sum(
            record.code
            in {
                RuntimeDiagnosticCode.INFERENCE_RETRY,
                RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED,
            }
            for record in diagnostics
        ),
    )


def _execution_error(
    state: ContextState, diagnostics: tuple[RuntimeDiagnosticRecord, ...]
) -> ContextGoalError | None:
    """Why the latest execution finally failed, with its provider classification."""
    failed = finally_failed_run(state)
    return _provider_classification(
        finally_failed_execution_error(state),
        diagnostics,
        None if failed is None else failed.invocation.run_id,
    )


class ContextCompletionApplicationService(Protocol):
    async def observe(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        wait_for_result: bool = False,
    ) -> Result[ContextCompletionReport, BoundaryError]: ...

    async def goal_result(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        wait_for_result: bool = False,
    ) -> Result[ContextGoalResultView, BoundaryError]: ...


class ContextCompletionUseCases:
    def __init__(
        self,
        *,
        runtime: ContextCompletionRuntime,
        diagnostics: ContextCompletionDiagnostics,
    ) -> None:
        self._runtime = runtime
        self._diagnostics = diagnostics

    async def _pending_interaction(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[ContextPendingInteraction | None, bool]:
        """The request shown to the person, and whether a Step crossing holds it."""

        pending = await self._runtime.pending_requests(call, state)
        if not pending:
            return None, False
        message = pending[0]
        content = message.content
        if not isinstance(content, InteractionRequestContent):
            raise ValueError("Pending interaction requires its canonical request")
        request = content.request
        return ContextPendingInteraction(
            message_id=message.message_id,
            channel_id=message.channel_id,
            intent=request.intent,
            title=interaction_request_headline(
                project_agent_interaction_request(content)
            ),
            body="" if isinstance(request, ApprovalRequest) else request.body,
        ), _asks_for_a_step_crossing(message, state)

    async def observe(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        wait_for_result: bool = False,
    ) -> Result[ContextCompletionReport, BoundaryError]:
        async def read() -> tuple[ContextState, bool, ContextCompletionReport]:
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                directory = await self._runtime.snapshot_directory(call)
                creators = {
                    entry.intent.context_id: None
                    if entry.intent.goal_signature.creator is None
                    else entry.intent.goal_signature.creator.context_id
                    for entry in directory.entries
                    if entry.phase is ContextProvisioningPhase.READY
                }
                states = tuple(
                    [
                        state
                        if member == context_id
                        else await self._runtime.snapshot(call, member)
                        for member in _goal_family_ids(creators, context_id)
                    ]
                )
                family = goal_family(states, context_id)
                interaction, held_by_step = await self._pending_interaction(call, state)
                return (
                    state,
                    held_by_step,
                    project_context_completion(
                        state,
                        family=family,
                        diagnostics=tuple(
                            record
                            for member in family
                            for record in self._diagnostics.list_records(
                                context_id=member.record.context_id
                            )
                        ),
                        interaction=interaction,
                    ),
                )

        async def observe() -> ContextCompletionReport:
            async with self._runtime.hold():
                await self._runtime.snapshot(call, context_id)
                subscription = self._runtime.subscribe(context_id)
            try:
                while True:
                    state, held_by_step, report = await read()
                    if not wait_for_result or _is_observable_stop(
                        state,
                        report.interaction,
                        self._runtime.definitions(context_id),
                        held_by_step=held_by_step,
                    ):
                        return report
                    await subscription.receive()
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()

        if not wait_for_result:

            async def current() -> ContextCompletionReport:
                _, _, report = await read()
                return report

            return await boundary_result(current)
        waited: Result[ContextCompletionReport, BoundaryError] | None = None
        deadline = self._runtime.new_deadline()
        with anyio.move_on_after(deadline.remaining_seconds(monotonic())):
            waited = await boundary_result(observe)
        if waited is None:
            return Failure(
                TimeoutBoundaryError(
                    problem=BoundaryProblem(
                        message="Context work has not reached an observable stop within the wait deadline"
                    )
                )
            )
        return waited

    async def goal_result(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        wait_for_result: bool = False,
    ) -> Result[ContextGoalResultView, BoundaryError]:
        """The goal outcome, or a pending goal and why nothing runs for it.

        The goal is projected as the completion report and the trajectory
        export project it, and a waiting read ends at the one observable stop
        a waiting completion read ends at.
        """

        async def read() -> tuple[ContextGoalResultView, bool]:
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                interaction, held_by_step = await self._pending_interaction(call, state)
                return project_context_goal(state), _is_observable_stop(
                    state,
                    interaction,
                    self._runtime.definitions(context_id),
                    held_by_step=held_by_step,
                )

        async def observe() -> ContextGoalResultView:
            # Authenticate before subscribing; subscribe before reading so a
            # goal committed in the handoff cannot be missed.
            async with self._runtime.hold():
                await self._runtime.snapshot(call, context_id)
                subscription = self._runtime.subscribe(context_id)
            try:
                while True:
                    result, stopped = await read()
                    if stopped:
                        return result
                    await subscription.receive()
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()

        if not wait_for_result:

            async def current() -> ContextGoalResultView:
                result, _ = await read()
                return result

            return await boundary_result(current)
        waited: Result[ContextGoalResultView, BoundaryError] | None = None
        deadline = self._runtime.new_deadline()
        with anyio.move_on_after(deadline.remaining_seconds(monotonic())):
            waited = await boundary_result(observe)
        if waited is None:
            return Failure(
                TimeoutBoundaryError(
                    problem=BoundaryProblem(
                        message="Context goal has not completed within the wait deadline"
                    )
                )
            )
        return waited


def _is_observable_stop(
    state: ContextState,
    interaction: ContextPendingInteraction | None,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    held_by_step: bool,
) -> bool:
    """Where a waiting result or completion read ends: one stop for both."""
    if (
        context_goal_status(state) is not ContextGoalStatus.PENDING
        or state.record.paused
    ):
        return True
    # A closing Context reports once its close settled, as closed.
    if not state.runs or state.record.lifecycle is ContextLifecycle.CLOSING:
        return False
    latest = state.runs[-1]
    non_interactive = (
        latest.configuration.settings.interaction_mode
        is RunInteractionMode.NON_INTERACTIVE
    )
    # Report an already committed, exactly associated approval waiter to an
    # unattended observer. Observation does not create an approval or wait;
    # a new non-interactive crossing still fails without posting a card.
    if non_interactive and held_by_step:
        return True
    if any(run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED} for run in state.runs):
        return False
    if latest.phase is RunPhase.WAITING and non_interactive and interaction is not None:
        return True
    if latest.phase in {RunPhase.SUCCEEDED, RunPhase.CANCELLED} or run_finally_failed(
        latest
    ):
        return True
    return (
        latest.phase is RunPhase.WAITING
        and non_interactive
        and not holds_a_declared_waker(
            state,
            latest.invocation.run_id,
            pending_lane=pending_lane_from(definitions),
            operation_results_wake=operation_results_wake(definitions),
            definitions=definitions,
        )
    )


def _asks_for_a_step_crossing(
    message: PostedCommunicationMessage, state: ContextState
) -> bool:
    """Follow retained execution provenance, including a reused approval card."""
    content = message.content
    if (
        not isinstance(content, InteractionRequestContent)
        or not isinstance(content.request, ApprovalRequest)
        or content.context_id != state.record.context_id
        or content.request.goal_epoch != state.record.permission_goal_epoch
    ):
        return False
    origin = message.origin
    if origin is None or (origin.context_id, origin.run_id) != (
        content.context_id,
        content.run_id,
    ):
        return False
    source_step = next(
        (step for step in state.steps if step.step_id == origin.step_id), None
    )
    if source_step is None or (source_step.context_id, source_step.run_id) != (
        origin.context_id,
        origin.run_id,
    ):
        return False
    if isinstance(origin, OperationCommunicationOrigin) and (
        origin.context_id,
        origin.run_id,
    ) == (content.context_id, content.run_id):
        try:
            validate_live_operation_permission_origin(
                origin, state, require_interactive=False
            )
        except ContextCommandRefused:
            pass
        else:
            return True
    # A canonical card may have been authored by an explicit Agent request
    # and later reused by a crossing. Its old origin is not the waiter: the
    # current Step's recorded permission failure retains the exact card ID.
    if not state.steps or not state.runs:
        return False
    step = state.steps[-1]
    run = state.runs[-1]
    if (
        step.terminal is not None
        or (step.context_id, step.run_id)
        != (state.record.context_id, run.invocation.run_id)
        or run.permission_goal_epoch != content.request.goal_epoch
    ):
        return False
    for operation in state.operations.operations:
        if (
            (operation.context_id, operation.run_id) != (step.context_id, step.run_id)
            or state.operations.origin_step_id(operation) != step.step_id
            or operation.error is None
            or str(operation.error.code) != "object_permission_required"
            or not isinstance(operation.error.details, dict)
        ):
            continue
        details = operation.error.details
        private_ids = details.get("request_message_ids")
        if isinstance(private_ids, list) and str(message.message_id) in private_ids:
            return True
        pending = details.get("pending_approvals")
        if isinstance(pending, list) and any(
            isinstance(item, dict)
            and item.get("request_message_id") == str(message.message_id)
            for item in pending
        ):
            return True
    return False


def _changed_files(family: tuple[ContextState, ...]) -> tuple[ContextChangedFile, ...]:
    captured: list[ContextFileWrite] = []
    for state in family:
        for step in state.steps:
            for change in step_file_changes(state, step.step_id).changes:
                operations = tuple(
                    state.operations.get(identity) for identity in change.operation_ids
                )
                if not operations or any(operation is None for operation in operations):
                    raise ValueError(
                        "Captured file evidence must retain its actual operations"
                    )
                if any(
                    operation.phase is not OperationPhase.SETTLED
                    for operation in operations
                    if operation is not None
                ):
                    continue
                clocks = tuple(
                    operation.terminal_clock
                    for operation in operations
                    if operation is not None
                )
                if len(set(clocks)) != 1:
                    raise ValueError(
                        "A captured write must retain one actual completion instant"
                    )
                captured.append(
                    ContextFileWrite(
                        context_id=state.record.context_id,
                        step_seq=step.seq,
                        terminal_at=clocks[0],
                        change=change,
                    )
                )
    captured.sort(
        key=lambda write: (
            write.terminal_at,
            write.context_id,
            write.step_seq,
            write.change.operation_ids,
        )
    )
    changes = []
    for path in dict.fromkeys(write.change.path for write in captured):
        writes = tuple(write for write in captured if write.change.path == path)
        ambiguous = any(
            left.terminal_at == right.terminal_at
            and left.change.diff != right.change.diff
            for index, left in enumerate(writes)
            for right in writes[index + 1 :]
        )
        first = writes[0].change.diff
        last = writes[-1].change.diff
        before = None if ambiguous or first is None else first.old_text
        after = None if ambiguous or last is None else last.new_text
        changes.append(
            ContextChangedFile(
                path=path,
                writes=writes,
                before_hash=None
                if before is None
                else hashlib.sha256(before.encode()).hexdigest(),
                after_hash=None
                if after is None
                else hashlib.sha256(after.encode()).hexdigest(),
                unified_diff=None
                if before is None or after is None
                else "".join(
                    difflib.unified_diff(
                        before.splitlines(keepends=True),
                        after.splitlines(keepends=True),
                        fromfile=path,
                        tofile=path,
                    )
                ),
            )
        )
    return tuple(changes)


def _provider_classification(
    error: ContextGoalError | None,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    execution_id: RunId | None,
) -> ContextGoalError | None:
    if error is None or execution_id is None:
        return error
    recorded = next(
        (
            record
            for record in diagnostics
            if record.run_id == execution_id
            and record.code is RuntimeDiagnosticCode.INFERENCE_FAILED
        ),
        None,
    )
    if recorded is None:
        return error
    return error.model_copy(
        update={
            "provider_category": recorded.provider_category,
            "provider_code": recorded.provider_code,
            "cause_type": recorded.cause_type,
        }
    )
