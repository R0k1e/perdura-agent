"""Every call of a Context's code, from its request to its one end."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import NamedTuple, Protocol

import anyio
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import CallOutcome, call_outcome_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.file_read_capture import CapturedSourceReads
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    HandleWorkFailed,
)
from perdura.abi.execution.run_owned_operations import EventOperation
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    RecordedSyscallCancelled,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    recorded_failure_outcome,
    recorded_outcome_kind,
)
from perdura.abi.execution.syscall_wait import (
    SYSCALL_WAIT_ABANDONED,
    WAIT_ONLY_SYSCALLS,
    bound_wait_abandonment,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
)
from perdura.abi.plugin.permission import PermissionCancelledError
from perdura.app.context_actor_access import ContextActorAccess
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.effects.hooks import ToolCallHooks, select_hooks
from perdura.infra.runtime.effects.outcomes import (
    authorization_policy_error,
    cancelled_authorization_error,
    failing_tool,
    hook_refusal_error,
    normalize_vfs_error,
    redact_syscall_request,
    redacted_error,
    redacted_result,
    redaction_replacements,
    reported_tool_outcome,
    request_call_label,
    untrusted_terminal_error,
)
from perdura.infra.runtime.effects.running import (
    EffectCall,
    EffectContexts,
    EffectNotAdmitted,
    EffectRow,
    EffectRunsAlready,
    HandedOver,
    RunningEffects,
)
from perdura.infra.runtime.execution.long_text_spill import (
    resolve_json_value,
    spill_json_value,
)
from perdura.infra.runtime.execution.pre_effect_authorization import (
    AuthorizationVerdict,
    approval_verdict,
    caller_bound_handle_operation,
    note_authorization,
    resume_allowed,
)
from perdura.infra.runtime.sandbox.send_places import bound_send_place
from perdura.kernel.actor.ref import ActorCaller, actor_caller
from perdura.kernel.communication.card_queries import approval_answer, approval_card
from perdura.kernel.context.now import context_now
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_allow_once,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_CLAIM, MESSAGE, OPERATION
from perdura.kernel.execution.captured_file_operations import source_reads_request
from perdura.kernel.execution.captured_write_messages import captured_write_arguments
from perdura.kernel.execution.python_value import PythonValueRepository
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.operation.task_group_support import (
    unwrap_lone_task_group_failure,
)
from perdura.kernel.syscall.commands import OperationEnd, RecordSyscallRequest
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.kernel.syscall.outcome_lookup import recorded_outcome
from perdura.kernel.vfs.dispatcher import finished_work
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
)
from perdura.primitive.text_redaction import redact_exact_json

_NOTE_BUDGET_SECONDS = 30.0


class CarryOut(Protocol):
    """Do what a call asks, and say how it ended.

    It calls `entry.start` once, in the admission hold of the effect, or
    returns a refusal without it.
    """

    async def __call__(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
    ) -> RecordedSyscallOutcome: ...


async def run_beside(
    running: RunningEffects,
    contexts: EffectContexts,
    clock: Callable[[], OccurredAt],
    request: RecordSyscallRequest,
    work: HandleWork,
) -> None:
    """Run work a call started on an Operation of its own, which outlives the call.

    It returns once that Operation has started. The code reads no Handle of it.
    """

    row = EffectRow(
        contexts,
        request.context_id,
        request.operation_id,
        request=request,
        clock=clock,
        gives_handle=False,
    )

    async def body(entry: EffectEntry) -> OperationEnd:
        await entry.start(None)
        entry.hand_over(work)
        try:
            result = await finished_work(work, None, entry)
        except HandleWorkFailed as failed:
            lifecycle = await contexts.read(
                request.context_id, lambda rows: rows.context.lifecycle
            )
            if lifecycle is not ContextLifecycle.OPEN and work.stopped is not None:
                # Its Context closed under it: it was stopped, it did not fail.
                stopped = OperationOutcome.CANCELLED
                return OperationEnd(outcome=stopped, error=work.stopped(stopped))
            return OperationEnd(outcome=failed.outcome, error=failed.error)
        return OperationEnd(outcome=OperationOutcome.SUCCEEDED, result=result)

    await running.run(EffectCall(row, body))


@dataclass(frozen=True)
class ContextEffects:
    """The calls of one Context's code, whether or not that code still runs."""

    context_id: ContextId
    contexts: ContextActorAccess
    running: RunningEffects
    carry_out: CarryOut
    registry: PluginRegistry
    grants: HostApprovalGrants
    values: PythonValueRepository
    clock: Callable[[], OccurredAt]

    # --- one call of running code -------------------------------------------

    async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
        origin = request.code_run_origin
        if origin is None:
            raise ValueError("A call of code requires its Host-owned claim")
        canonical = SyscallRequest(
            name=request.name,
            result_authority=MessageAuthority.RUNTIME
            if request.tool_name is None
            else self.registry.resolve_callable_result_authority(request.tool_name),
            tool_name=request.tool_name,
            invocation_key=request.invocation_key,
            tool_effect=request.tool_effect,
            arguments=request.arguments,
            based_on=request.based_on,
        )
        recorded = self._recorded_request(canonical)
        known = await self._known(request.operation_id)
        if known is not None or self.running.owns(
            self.context_id, request.operation_id
        ):
            return await self._answer_again(request, canonical, recorded, known)
        # Before anything is written: a malformed call leaves no Operation.
        hooks = await select_hooks(
            self.registry.hook_registry,
            request,
            context_id=self.context_id,
            code_run_id=lambda: self._running_code(origin),
        )
        row = self._row(
            request.operation_id, request=self._first(request, recorded, origin)
        )
        outcome = (
            await self._report(row, canonical)
            if request.name == TOOL_OUTCOME_SYSCALL
            else await self._run(row, canonical, origin, hooks=hooks)
        )
        return SandboxSyscallReply(operation_id=request.operation_id, outcome=outcome)

    async def _report(
        self, row: EffectRow, request: SyscallRequest
    ) -> RecordedSyscallOutcome:
        """Record what a tool that has already run returned."""

        end = self._end(reported_tool_outcome(request), request)
        await row.finished(end)
        return self._answer(end)

    async def _run(
        self,
        row: EffectRow,
        request: SyscallRequest,
        origin: CodeRunOperationOrigin,
        *,
        hooks: ToolCallHooks | None,
    ) -> RecordedSyscallOutcome:
        async def body(entry: EffectEntry) -> OperationEnd:
            async with self._acting_as(row.operation_id, request):
                return self._end(
                    await self._outcome(row, request, origin, entry, hooks), request
                )

        try:
            answer = await self.running.run(EffectCall(row, body))
        except EffectNotAdmitted as refusal:
            if (
                not isinstance(refusal, EffectRunsAlready)
                and row.unrecorded is not None
                and not row.unrecorded.recorded
            ):
                return self._never_started(row.operation_id, request)
            return await self._not_admitted(row.operation_id, request)
        outcome = (
            RecordedSyscallSuccess(result=SyscallResult(value=answer.handle))
            if isinstance(answer, HandedOver)
            else self._answer(answer)
        )
        if hooks is not None:
            await hooks.after(outcome)
        return outcome

    async def _outcome(
        self,
        row: EffectRow,
        request: SyscallRequest,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
        hooks: ToolCallHooks | None,
    ) -> RecordedSyscallOutcome:
        """How the call ended, every refusal and failure of it included."""

        operation_id = row.operation_id
        if hooks is not None and (refusal := await hooks.before()) is not None:
            return recorded_failure_outcome(
                OperationOutcome.FAILED,
                hook_refusal_error(refusal, call=self._label(request)),
            )
        try:
            if (place := bound_send_place()) is not None:
                # What an earlier send leaves in the Channel, such as a new member
                # of it, is there before this one is prepared.
                await place.reached()
            outcome = await self._until_abandoned(
                request,
                operation_id,
                lambda: self.carry_out(
                    request, operation_id=operation_id, origin=origin, entry=entry
                ),
            )
            if await self._closed_under(operation_id, outcome):
                return self._stopped_by_its_close(operation_id, request)
            return self._unknown_once_started(row, request, outcome)
        except EffectNotAdmitted:
            raise
        except Exception as error:
            if row.started:
                # It began, and what reached here does not say what it did.
                return RecordedSyscallOutcomeUnknown(
                    error=untrusted_terminal_error(
                        error,
                        tool_name=request.tool_name,
                        arguments=self._masked_arguments(request),
                    )
                )
            if isinstance(error, PermissionCancelledError):
                return RecordedSyscallCancelled(
                    error=cancelled_authorization_error(
                        operation_id=operation_id, call=self._label(request)
                    )
                )
            return recorded_failure_outcome(
                OperationOutcome.FAILED,
                normalize_vfs_error(
                    error,
                    type(self).__name__,
                    operation_id=operation_id,
                    tool=failing_tool(
                        request.tool_name, self.registry.resolve_callable_documentation
                    ),
                ),
            )

    async def _closed_under(
        self, operation_id: OperationId, outcome: RecordedSyscallOutcome
    ) -> bool:
        """Whether work behind a Handle lost its rights by its Context's close.

        A closing Context allows nothing, so its work may read a refusal before
        the close stops it. It was stopped, as all work of that Context is.
        """

        return (
            isinstance(outcome, RecordedSyscallFailure)
            and outcome.error.category is SyscallErrorCategory.POLICY
            and self.running.gave_handle(operation_id)
            and await self.contexts.read(
                self.context_id, lambda rows: rows.context.lifecycle
            )
            is not ContextLifecycle.OPEN
        )

    def _stopped_by_its_close(
        self, operation_id: OperationId, request: SyscallRequest
    ) -> RecordedSyscallOutcome:
        return RecordedSyscallOutcomeUnknown(
            error=authorization_policy_error(
                code="context_closed_under_work",
                summary="The Context closed while the work ran",
                sentence=call_outcome_sentence(
                    self._label(request),
                    CallOutcome.OUTCOME_UNKNOWN,
                    "its Agent was closed while it ran",
                ),
                operation_id=operation_id,
            )
        )

    def _unknown_once_started(
        self, row: EffectRow, request: SyscallRequest, outcome: RecordedSyscallOutcome
    ) -> RecordedSyscallOutcome:
        """A started effect whose later card was cancelled may still have acted."""

        if (
            not isinstance(outcome, RecordedSyscallCancelled)
            or outcome.error.code != _AUTHORIZATION_CANCELLED
            or not row.started
        ):
            return outcome
        return RecordedSyscallOutcomeUnknown(
            error=authorization_policy_error(
                code="authorization_cancelled_after_effect_started",
                summary="Authorization was cancelled after the effect started",
                sentence=call_outcome_sentence(
                    self._label(request),
                    CallOutcome.OUTCOME_UNKNOWN,
                    "it started before its authorization was cancelled",
                ),
                operation_id=row.operation_id,
            )
        )

    async def _until_abandoned(
        self,
        request: SyscallRequest,
        operation_id: OperationId,
        carry_out: Callable[[], Awaitable[RecordedSyscallOutcome]],
    ) -> RecordedSyscallOutcome:
        """End a wait when the code awaiting it stops; other calls run on."""

        abandoned = bound_wait_abandonment()
        if abandoned is None or request.name not in WAIT_ONLY_SYSCALLS:
            return await carry_out()
        outcome: RecordedSyscallOutcome | None = None
        async with (
            unwrap_lone_task_group_failure(),
            anyio.create_task_group() as group,
        ):

            async def end_when_abandoned() -> None:
                await abandoned.wait()
                group.cancel_scope.cancel()

            group.start_soon(end_when_abandoned)
            outcome = await carry_out()
            group.cancel_scope.cancel()
        if outcome is not None:
            return outcome
        # Only this read ends: what it was waiting for is not touched.
        return RecordedSyscallCancelled(
            error=expected_syscall_error(
                call_outcome_sentence(
                    request_call_label(request, ()),
                    CallOutcome.CANCELLED,
                    "the code awaiting it stopped waiting",
                ),
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode(SYSCALL_WAIT_ABANDONED),
                summary="The awaiting code stopped waiting before a result",
                details={"operation_id": str(operation_id)},
            )
        )

    async def _answer_again(
        self,
        request: SandboxSyscallRequest,
        canonical: SyscallRequest,
        recorded: SyscallRequest,
        known: NativeOperationRecord | None,
    ) -> SandboxSyscallReply:
        """Answer an id that was delivered before; its effect never runs again."""

        if known is not None and (
            known.context_id != self.context_id
            or known.run_id is not None
            or known.origin != request.code_run_origin
            or known.request != recorded
            or not self._reports_the_same(canonical, known)
        ):
            raise ValueError(
                "This OperationId belongs to another call; "
                f"operation_id={request.operation_id!r} name={known.request.name!r}"
            )
        answer = await self.running.join(request.operation_id)
        if isinstance(answer, HandedOver):
            outcome: RecordedSyscallOutcome = RecordedSyscallSuccess(
                result=SyscallResult(value=answer.handle)
            )
        elif answer is not None:
            outcome = self._answer(answer)
        else:
            outcome = await self._not_admitted(request.operation_id, canonical)
        return SandboxSyscallReply(operation_id=request.operation_id, outcome=outcome)

    def _never_started(
        self, operation_id: OperationId, request: SyscallRequest
    ) -> RecordedSyscallOutcome:
        """A new call whose start was refused before anything of it was written."""

        return RecordedSyscallCancelled(
            error=authorization_policy_error(
                code="call_source_not_live",
                summary="The code of this call may start nothing any more",
                sentence=call_outcome_sentence(
                    self._label(request),
                    CallOutcome.NOT_STARTED,
                    "its code was stopped, or its Agent was paused, closed or "
                    "given other instructions",
                ),
                operation_id=operation_id,
            )
        )

    def _reports_the_same(
        self, request: SyscallRequest, known: NativeOperationRecord
    ) -> bool:
        """Whether a repeated report states the recorded end; other calls do not."""

        if request.name != TOOL_OUTCOME_SYSCALL:
            return True
        end = self._end(reported_tool_outcome(request), request)
        return (known.outcome, known.result, known.error) == (
            end.outcome,
            end.result,
            end.error,
        )

    async def _not_admitted(
        self, operation_id: OperationId, request: SyscallRequest
    ) -> RecordedSyscallOutcome:
        """The recorded end of a call that could not start here, else unknown."""

        operation = await self._known(operation_id)
        if operation is not None and operation.phase is OperationPhase.SETTLED:
            return self._resolved(recorded_outcome(operation))
        phase = OperationPhase.EXECUTING if operation is None else operation.phase
        return RecordedSyscallOutcomeUnknown(
            error=SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("effect_outcome_lost_with_owner"),
                developer=DeveloperDiagnostic(
                    summary=(
                        "effect outcome is unknown after ownership loss; "
                        "a repeat may apply the effect twice"
                    )
                ),
                agent_sentence=call_outcome_sentence(
                    self._label(request),
                    CallOutcome.OUTCOME_UNKNOWN,
                    "its owner was lost before a result was recorded",
                ),
                details={"operation_id": str(operation_id), "phase": phase.value},
            )
        )

    # --- one call that a person decided on after its code had ended ----------

    async def continue_pre_effect_authorization(
        self, operation_id: OperationId
    ) -> None:
        """Finish one call whose card is answered: run it once, or end it."""

        if self.running.owns(self.context_id, operation_id):
            return
        waiting = await self.contexts.read(
            self.context_id, partial(_decided_call, operation_id)
        )
        if waiting is None:
            return
        operation, verdict, allowed = waiting
        origin = operation.origin
        label = self._label(operation.request)
        row = self._row(operation_id, request=None, gives_handle=False)
        if not isinstance(origin, CodeRunOperationOrigin) or not allowed:
            await self._settle(
                row,
                operation,
                OperationOutcome.CANCELLED,
                code="authorization_source_not_live",
                summary="Authorization wait cannot continue: its source has ended",
                sentence=call_outcome_sentence(
                    label,
                    CallOutcome.NOT_STARTED,
                    "its authorization can no longer continue",
                ),
            )
            return
        if refusal := _REFUSALS.get(verdict):
            code, outcome, told, action = refusal
            await self._settle(
                row,
                operation,
                outcome,
                code=code,
                summary=f"The operator {action} this request before the effect started",
                sentence=call_outcome_sentence(
                    label,
                    told,
                    f"the operator {action} the request before it started",
                ),
            )
            return
        if verdict is not AuthorizationVerdict.GRANTED:
            return
        if caller_bound_handle_operation(operation):
            # Its descriptor and unsent bytes ended with the code: opening the
            # path now would create or truncate a file nobody finishes.
            await self._settle(
                row,
                operation,
                OperationOutcome.CANCELLED,
                code="authorization_source_not_live",
                summary="The code ended before this file handle could be used",
                sentence=call_outcome_sentence(
                    label,
                    CallOutcome.NOT_STARTED,
                    "its authorization can no longer continue",
                ),
            )
            return
        await self._note_granted(operation)
        request = operation.request.model_copy(
            update={
                "arguments": resolve_json_value(
                    operation.request.arguments, repository=self.values
                )
            }
        )
        await self._run(row, request, origin, hooks=None)

    async def _note_granted(self, operation: OperationRecord) -> None:
        authorization = operation.authorization
        if (
            authorization is None
            or authorization.state is not OperationAuthorizationState.AWAITING
        ):
            return

        async def submit(command: Command) -> object:
            return await self.contexts.submit(
                self.context_id,
                command,
                deadline=LocalDeadline(anyio.current_time() + _NOTE_BUDGET_SECONDS),
            )

        await note_authorization(
            submit,
            operation=operation,
            state=OperationAuthorizationState.GRANTED,
            request_message_ids=authorization.request_message_ids,
            goal_epoch=authorization.goal_epoch,
            occurred_at=self.clock(),
        )

    async def _settle(
        self,
        row: EffectRow,
        operation: OperationRecord,
        outcome: OperationOutcome,
        *,
        code: str,
        summary: str,
        sentence: str,
    ) -> None:
        error = authorization_policy_error(
            code=code,
            summary=summary,
            sentence=sentence,
            operation_id=operation.operation_id,
        )
        await row.end(
            self._end(recorded_failure_outcome(outcome, error), operation.request)
        )

    # --- calls that had already happened when they were reported --------------

    async def record_resolved_writes(
        self,
        *,
        step_id: StepId,
        deadline_at: OccurredAt | None,
        writes: tuple[CapturedFileWrite, ...],
    ) -> None:
        """Record the file writes code finished before its next call."""

        del deadline_at
        for capture in writes:
            request = SyscallRequest(
                name=SyscallName(capture.op_name),
                result_authority=MessageAuthority.RUNTIME,
                tool_name=None,
                invocation_key=None,
                arguments=captured_write_arguments(capture),
            )
            await self._record_finished(
                capture.operation_id,
                self._recorded_request(request),
                step_id,
                OperationEnd(
                    outcome=OperationOutcome.SUCCEEDED, result=SyscallResult(value={})
                ),
            )

    async def record_source_reads(
        self, *, step_id: StepId, captured: CapturedSourceReads
    ) -> None:
        """Record the files code read before a call that rests on them."""

        await self._record_finished(
            captured.operation_id,
            source_reads_request(captured),
            step_id,
            OperationEnd(
                outcome=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value={}),
                sources=captured.reads,
            ),
        )

    async def _record_finished(
        self,
        operation_id: OperationId,
        request: SyscallRequest,
        step_id: StepId,
        end: OperationEnd,
    ) -> None:
        origin = CodeRunOperationOrigin(claim_message_id=MessageId(str(step_id)))
        await self._row(
            operation_id, request=self._request(operation_id, request, origin)
        ).finished(end)

    # --- the row and what it holds ---------------------------------------------

    async def _known(self, operation_id: OperationId) -> NativeOperationRecord | None:
        return await self.contexts.read(
            self.context_id, lambda rows: rows.get(OPERATION, str(operation_id))
        )

    async def _running_code(self, origin: CodeRunOperationOrigin) -> str:
        claim = await self.contexts.read(
            self.context_id,
            lambda rows: rows.get(CODE_RUN_CLAIM, str(origin.claim_message_id)),
        )
        if claim is None:
            raise ValueError("This call's code has ended")
        return str(claim.code_run_id)

    def _row(
        self,
        operation_id: OperationId,
        *,
        request: RecordSyscallRequest | None,
        gives_handle: bool = True,
    ) -> EffectRow:
        return EffectRow(
            self.contexts,
            self.context_id,
            operation_id,
            request=request,
            clock=self.clock,
            gives_handle=gives_handle,
        )

    def _first(
        self,
        request: SandboxSyscallRequest,
        recorded: SyscallRequest,
        origin: CodeRunOperationOrigin,
    ) -> RecordSyscallRequest:
        return self._request(
            request.operation_id, recorded, origin, deadline_at=request.deadline_at
        )

    def _request(
        self,
        operation_id: OperationId,
        request: SyscallRequest,
        origin: CodeRunOperationOrigin,
        *,
        deadline_at: OccurredAt | None = None,
    ) -> RecordSyscallRequest:
        command_id = derive_syscall_command_id(operation_id, "request")
        return RecordSyscallRequest(
            operation_id=operation_id,
            context_id=self.context_id,
            run_id=None,
            origin=origin,
            request=request,
            message_id=derive_message_id(command_id, 0),
            occurred_at=self.clock(),
            deadline_at=deadline_at,
            host_handle_source_operation_id=None,
        )

    def _secret_parameters(self, request: SyscallRequest) -> tuple[str, ...]:
        return self.registry.resolve_syscall_secret_parameters(str(request.name))

    def _label(self, request: SyscallRequest) -> str:
        """The call by its tool and masked arguments, for an Agent sentence."""

        return request_call_label(
            request, redaction_replacements(request, self._secret_parameters(request))
        )

    def _masked_arguments(self, request: SyscallRequest) -> JsonValue:
        return redact_exact_json(
            request.arguments,
            redaction_replacements(request, self._secret_parameters(request)),
        )

    def _recorded_request(self, request: SyscallRequest) -> SyscallRequest:
        """The request as its row holds it; the value of a report is its result."""

        if request.name == TOOL_OUTCOME_SYSCALL:
            return request.model_copy(update={"arguments": {}})
        redacted = redact_syscall_request(request, self._secret_parameters(request))
        return redacted.model_copy(
            update={"arguments": self._spilled(redacted.arguments)}
        )

    def _end(
        self, outcome: RecordedSyscallOutcome, request: SyscallRequest
    ) -> OperationEnd:
        """The end as its row holds it: masked, with long text kept apart."""

        parameters = self._secret_parameters(request)
        if isinstance(outcome, RecordedSyscallSuccess):
            result = redacted_result(outcome.result, request, parameters)
            return OperationEnd(
                outcome=OperationOutcome.SUCCEEDED,
                result=result.model_copy(update={"value": self._spilled(result.value)}),
            )
        return OperationEnd(
            outcome=recorded_outcome_kind(outcome),
            error=redacted_error(outcome.error, request, parameters),
        )

    def _spilled(self, value: JsonValue) -> JsonValue:
        return spill_json_value(value, repository=self.values, created_at=self.clock())

    def _answer(self, end: OperationEnd) -> RecordedSyscallOutcome:
        if end.result is not None:
            return self._resolved(RecordedSyscallSuccess(result=end.result))
        if end.error is None:
            raise ValueError("An Operation that did not succeed states its error")
        return recorded_failure_outcome(end.outcome, end.error)

    def _resolved(self, outcome: RecordedSyscallOutcome) -> RecordedSyscallOutcome:
        if not isinstance(outcome, RecordedSyscallSuccess):
            return outcome
        value = resolve_json_value(outcome.result.value, repository=self.values)
        return outcome.model_copy(
            update={"result": outcome.result.model_copy(update={"value": value})}
        )

    # --- the authority a call acts under ----------------------------------------

    @asynccontextmanager
    async def _acting_as(
        self, operation_id: OperationId, request: SyscallRequest
    ) -> AsyncIterator[None]:
        """Bind the grants of this one call: an Allow once is spent by it alone,
        except for the subscription it registers."""

        now, answered = await self.contexts.read(
            self.context_id,
            lambda rows: (context_now(rows), _granted_entries(rows, operation_id)),
        )
        with (
            bind_approval_grants(
                self.grants,
                str(self.context_id),
                now.record.permission_goal_epoch,
                registers_subscription=request.name == EventOperation.REGISTER.value,
            ),
            actor_caller(
                ActorCaller(
                    context_id=self.context_id,
                    step_id=None,
                    operation_id=operation_id,
                )
            ),
        ):
            note_allow_once(answered.once, spent=answered.spent)
            yield


_AUTHORIZATION_CANCELLED = "authorization_cancelled"
_REFUSALS = {
    AuthorizationVerdict.CANCELLED: (
        _AUTHORIZATION_CANCELLED,
        OperationOutcome.CANCELLED,
        CallOutcome.CANCELLED,
        "cancelled",
    ),
    AuthorizationVerdict.KEPT_BLOCKED: (
        "authorization_kept_blocked",
        OperationOutcome.FAILED,
        CallOutcome.REFUSED,
        "denied",
    ),
    AuthorizationVerdict.DENIED: (
        "authorization_denied",
        OperationOutcome.FAILED,
        CallOutcome.REFUSED,
        "denied",
    ),
}


def _decided_call(
    operation_id: OperationId, rows: ContextRows
) -> tuple[NativeOperationRecord, AuthorizationVerdict, bool] | None:
    """A call that waits for an approval, its verdict, and whether it may go on."""

    operation = rows.get(OPERATION, str(operation_id))
    if (
        operation is None
        or operation.phase is not OperationPhase.REQUEST_COMMITTED
        or operation.authorization is None
    ):
        return None
    return operation, approval_verdict(rows, operation), resume_allowed(rows, operation)


class _GrantedEntries(NamedTuple):
    """The leavings a call's answered cards allow once, and the cards it spends."""

    once: tuple[AlwaysAllowEntry, ...]
    spent: tuple[str, ...]


def _granted_entries(rows: ContextRows, operation_id: OperationId) -> _GrantedEntries:
    """The Allow once sandbox grants a call's recorded cards were answered with.

    Domain grants and workspace grants are already durable rows: the grants in
    force admit the call, or it asks again, so a revoked workspace grant is
    never restored from an earlier answered card. An Allow once answer admits
    this call and spends its card. The entries cannot authorize an account.
    """

    operation = rows.get(OPERATION, str(operation_id))
    authorization = None if operation is None else operation.authorization
    once: list[AlwaysAllowEntry] = []
    spent: list[str] = []
    for message_id in (
        () if authorization is None else authorization.request_message_ids
    ):
        card = approval_card(rows.get(MESSAGE, str(message_id)))
        if card is None or not card.request.always_allow:
            continue
        answer = approval_answer(rows, message_id)
        if answer is None:
            continue
        if answer.decision is ApprovalDecision.APPROVE:
            once.extend(card.request.sandbox_entries_for(answer))
            spent.append(str(message_id))
    return _GrantedEntries(tuple(dict.fromkeys(once)), tuple(spent))


__all__ = ["CarryOut", "ContextEffects"]
