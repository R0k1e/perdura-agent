"""Execute committed CodeRuns on an already bound resident sandbox."""

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CodeRunExit,
    CodeRunFileLimit,
    SandboxCodeRunResult,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStopPoint,
    CodeRunSubmission,
    ended_without_result,
)
from perdura.kernel.context.context_sections import ContextEdit
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
)
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueRepository,
    PythonValueSlot,
)
from perdura.kernel.execution.sandbox_errors import (
    SandboxComputeCeilingExceeded,
    SandboxCrashError,
    SandboxExecDeadlineExceeded,
    SandboxUnreachable,
    sandbox_process_ending,
)
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import ValidationError


def code_run_interruption_detail(error: SandboxCrashError) -> str:
    """What an interrupted CodeRun states: how its sandbox process ended.

    The crash's own message and the sandbox's stderr name Host internals.
    """

    if isinstance(error, SandboxComputeCeilingExceeded):
        return f"{error} ({sandbox_process_ending(error)})"
    return code_run_peer_loss_detail(error) or (
        "The sandbox process stopped while this CodeRun ran: "
        f"{sandbox_process_ending(error)}"
    )


def code_run_death_type(error: SandboxCrashError) -> str | None:
    """The crash an interrupted CodeRun records when its sandbox process died.

    A process the Host stopped at a declared limit did not die on its own.
    """

    if isinstance(error, SandboxComputeCeilingExceeded | SandboxExecDeadlineExceeded):
        return None
    return type(error).__name__


def code_run_peer_loss_detail(error: SandboxCrashError) -> str | None:
    """Report the typed lost peer without its internal transport diagnostic."""

    if isinstance(error, SandboxUnreachable):
        return (
            "The CodeRun was interrupted because the sandbox process became unreachable"
        )
    return None


class CodeRunSandbox(Protocol):
    async def run_code(
        self,
        *,
        submission: SandboxSubmission,
        canonical_code: str,
        code_preparation: CodeRuntimePreparation,
        context: CodeRunContextBinding,
        file_limit: CodeRunFileLimit | None = None,
    ) -> SandboxCodeRunResult: ...

    def code_run_positions(self) -> dict[str, CodeRunStopPoint]: ...


class ResidentCodeRunExecutor:
    """Convert sandbox results into Context-owned settlement data."""

    def __init__(
        self,
        context_id: ContextId,
        process: CodeRunSandbox,
        values: PythonValueRepository,
        clock: Callable[[], OccurredAt],
        context: Callable[[], Awaitable[CodeRunContextBinding]],
        code: Callable[[CodeRunId], Awaitable[str]],
        file_limit: Callable[[CodeRunSubmission], Awaitable[CodeRunFileLimit | None]]
        | None = None,
        *,
        restore_notes: tuple[str, ...] = (),
    ) -> None:
        self._file_limit = file_limit
        # What the namespace this process restored lacks; the first CodeRun
        # it runs is told.
        self._restore_notes = restore_notes
        self._context_id = context_id
        self._context = context
        self._code = code
        self._process = process
        self._values = values
        self._clock = clock
        self._ordinal = 0

    async def __call__(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        *,
        on_namespace_reads: Callable[[tuple[str, ...]], None] | None = None,
    ) -> CodeRunSettlement:
        settlement = await self._settle(
            submission, claim, on_namespace_reads=on_namespace_reads
        )
        # Code cancelled before it was sent leaves the notes for the next.
        restore_notes, self._restore_notes = self._restore_notes, ()
        if not restore_notes:
            return settlement
        return settlement.model_copy(
            update={"context_notes": (*restore_notes, *settlement.context_notes)}
        )

    async def _settle(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        *,
        on_namespace_reads: Callable[[tuple[str, ...]], None] | None,
    ) -> CodeRunSettlement:
        if (
            submission.context_id != self._context_id
            or claim.context_id != self._context_id
            or claim.code_run_id != submission.code_run_id
        ):
            raise ValueError("Code claim does not belong to this resident executor")
        ordinal = self._ordinal
        self._ordinal += 1
        token = str(claim.claim_id)
        try:
            code = await self._code(claim.code_run_id)
        except ContextRuntimeUnavailableError as error:
            if (damaged := error.record) is None:
                raise
            return ended_without_result(
                claim,
                CodeRunOutcome.FAILED,
                "This code did not run, because it is stored damaged: "
                f"{damaged.kind} {damaged.key}",
                exception_type=None,
                stopped_at=None,
            )
        try:
            result = await self._process.run_code(
                submission=SandboxSubmission(
                    kind=SandboxSubmissionKind.CODE_RESOURCE,
                    token=SubmissionToken(token),
                    ordinal=ordinal,
                ),
                canonical_code=code,
                code_preparation=submission.inputs,
                context=(await self._context()).model_copy(
                    update={"code_run_id": str(claim.code_run_id)}
                ),
                file_limit=None
                if self._file_limit is None
                else await self._file_limit(submission),
            )
        except SandboxCrashError as error:
            return ended_without_result(
                claim,
                CodeRunOutcome.INTERRUPTED,
                code_run_interruption_detail(error),
                exception_type=code_run_death_type(error),
                stopped_at=self._process.code_run_positions().get(token),
            )
        if on_namespace_reads is not None:
            on_namespace_reads(result.namespace_reads)
        value = result.value if result.exit is CodeRunExit.SUCCEEDED else None
        if isinstance(value, PythonValueGraph):
            value = await to_thread.run_sync(
                partial(
                    self._values.write,
                    value,
                    producer=PythonValueProducer(
                        kind=PythonValueProducerKind.CODE_RUN,
                        producer_id=PythonValueProducerId(str(claim.claim_id)),
                    ),
                    slot=PythonValueSlot.CODE_RETURN_VALUE,
                    created_at=self._clock(),
                )
            )
        return ended_with_result(claim, code, result, value)


def ended_with_result(
    claim: CodeRunClaim,
    code: str,
    result: SandboxCodeRunResult,
    value: PythonValueRef | HandleResultRef | None,
) -> CodeRunSettlement:
    """The end of a CodeRun as its program reported it; `value` is stored."""

    outcome = CodeRunOutcome(result.exit.value)
    if outcome is CodeRunOutcome.NEEDS_DECISION and result.decision is None:
        outcome = CodeRunOutcome.FAILED
    succeeded = outcome is CodeRunOutcome.SUCCEEDED
    failed = outcome is CodeRunOutcome.FAILED
    detail = result.detail if failed or outcome is CodeRunOutcome.CANCELLED else ""
    line = result.failed_line if failed else None
    edit, notes = _context_edit(result)
    return CodeRunSettlement(
        claim=claim,
        outcome=outcome,
        detail=detail,
        result=value,
        value_excerpt=result.value_excerpt if succeeded else None,
        decision=result.decision if outcome is CodeRunOutcome.NEEDS_DECISION else None,
        traceback=result.traceback if failed else None,
        exception_type=result.exception_type if failed else None,
        stopped_at=None
        if line is None
        else CodeRunStopPoint(line=line, text=_source_line(code, line)),
        stdout_tail=result.stdout_tail,
        stderr_tail=result.stderr_tail,
        context_edit=edit,
        context_notes=notes,
        source_reads=result.source_reads,
        captured_files=CapturedFileOperations(writes=(), reads=result.file_reads)
        if result.file_reads
        else None,
        workspace_changes=result.workspace_changes,
    )


def _context_edit(
    result: SandboxCodeRunResult,
) -> tuple[ContextEdit | None, tuple[str, ...]]:
    """What the code left in me.context, or why it cannot apply."""

    if result.context_edit is None:
        return None, ()
    try:
        return ContextEdit.model_validate(result.context_edit), ()
    except ValidationError:
        return None, (
            "me.context held something other than lists of entry dicts, "
            "so its edits did not apply.",
        )


def _source_line(code: str, line: int) -> str | None:
    lines = code.splitlines()
    return lines[line - 1].rstrip() if 1 <= line <= len(lines) else None
