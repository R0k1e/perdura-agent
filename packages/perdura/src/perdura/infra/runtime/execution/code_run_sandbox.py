"""Execute committed CodeRuns on an already bound resident sandbox."""

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CodeRunExit,
    CodeRunFileLimit,
    SandboxCodeRunResult,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStopPoint,
    CodeRunSubmission,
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
            result = await self._process.run_code(
                submission=SandboxSubmission(
                    kind=SandboxSubmissionKind.CODE_RESOURCE,
                    token=SubmissionToken(token),
                    ordinal=ordinal,
                ),
                canonical_code=submission.canonical_code,
                code_preparation=submission.inputs,
                context=(await self._context()).model_copy(
                    update={"code_run_id": str(claim.code_run_id)}
                ),
                file_limit=None
                if self._file_limit is None
                else await self._file_limit(submission),
            )
        except SandboxCrashError as error:
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.INTERRUPTED,
                detail=code_run_interruption_detail(error),
                exception_type=code_run_death_type(error),
                stopped_at=self._process.code_run_positions().get(token),
            )
        if on_namespace_reads is not None:
            on_namespace_reads(result.namespace_reads)
        edit: ContextEdit | None = None
        notes: tuple[str, ...] = ()
        captured_files = (
            CapturedFileOperations(writes=(), reads=result.file_reads)
            if result.file_reads
            else None
        )
        if result.context_edit is not None:
            try:
                edit = ContextEdit.model_validate(result.context_edit)
            except ValidationError:
                notes = (
                    "me.context held something other than lists of entry dicts, "
                    "so its edits did not apply.",
                )
        if result.exit is CodeRunExit.NEEDS_DECISION and result.decision is not None:
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.NEEDS_DECISION,
                decision=result.decision,
                stdout_tail=result.stdout_tail,
                stderr_tail=result.stderr_tail,
                context_edit=edit,
                source_reads=result.source_reads,
                captured_files=captured_files,
                context_notes=notes,
                workspace_changes=result.workspace_changes,
            )
        if result.exit is CodeRunExit.CANCELLED:
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.CANCELLED,
                detail=submission.cancel_reason or result.detail,
                stdout_tail=result.stdout_tail,
                stderr_tail=result.stderr_tail,
                context_edit=edit,
                source_reads=result.source_reads,
                captured_files=captured_files,
                context_notes=notes,
                workspace_changes=result.workspace_changes,
            )
        if result.exit is not CodeRunExit.SUCCEEDED:
            line = result.failed_line
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.FAILED,
                detail=result.detail,
                traceback=result.traceback,
                exception_type=result.exception_type,
                stopped_at=(
                    None
                    if line is None
                    else CodeRunStopPoint(
                        line=line, text=_source_line(submission.canonical_code, line)
                    )
                ),
                stdout_tail=result.stdout_tail,
                stderr_tail=result.stderr_tail,
                context_edit=edit,
                source_reads=result.source_reads,
                captured_files=captured_files,
                context_notes=notes,
                workspace_changes=result.workspace_changes,
            )
        value = result.value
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
        return CodeRunSettlement(
            claim=claim,
            outcome=CodeRunOutcome.SUCCEEDED,
            result=value,
            value_excerpt=result.value_excerpt,
            stdout_tail=result.stdout_tail,
            stderr_tail=result.stderr_tail,
            context_edit=edit,
            source_reads=result.source_reads,
            captured_files=captured_files,
            context_notes=notes,
            workspace_changes=result.workspace_changes,
        )


def _source_line(code: str, line: int) -> str | None:
    lines = code.splitlines()
    return lines[line - 1].rstrip() if 1 <= line <= len(lines) else None
