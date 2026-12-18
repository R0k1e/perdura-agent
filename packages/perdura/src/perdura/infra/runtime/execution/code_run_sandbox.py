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
    SandboxCodeRunResult,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStopPoint,
    CodeRunSubmission,
)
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
    SandboxCrashError,
)
from perdura.kernel.run.maintenance_round import (
    MAINTENANCE_HISTORY_LIMIT,
    MaintenanceEdit,
)
from perdura.primitive.identities import ContextId, OccurredAt
from pydantic import ValidationError


class CodeRunSandbox(Protocol):
    async def run_code(
        self,
        *,
        submission: SandboxSubmission,
        canonical_code: str,
        code_preparation: CodeRuntimePreparation,
        context: CodeRunContextBinding,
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
    ) -> None:
        self._context_id = context_id
        self._context = context
        self._process = process
        self._values = values
        self._clock = clock
        self._ordinal = 0

    async def __call__(
        self, submission: CodeRunSubmission, claim: CodeRunClaim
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
                context=await self._context(),
            )
        except SandboxCrashError as error:
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.INTERRUPTED,
                detail=f"The sandbox process stopped while this CodeRun ran: {error}",
                stopped_at=self._process.code_run_positions().get(token),
            )
        tails = {"stdout_tail": result.stdout_tail, "stderr_tail": result.stderr_tail}
        if result.exit is CodeRunExit.NEEDS_DECISION and result.decision is not None:
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.NEEDS_DECISION,
                decision=result.decision,
                **tails,
            )
        if result.exit is CodeRunExit.CANCELLED:
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.CANCELLED,
                detail=submission.cancel_reason or result.detail,
                **tails,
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
                **tails,
            )
        if submission.maintenance_input is not None:
            projection = result.value_projection
            entries = None if projection is None else projection.value
            if submission.maintenance_input.edit is not None:
                try:
                    edit = MaintenanceEdit.model_validate(entries)
                except ValidationError:
                    return CodeRunSettlement(
                        claim=claim,
                        outcome=CodeRunOutcome.FAILED,
                        detail="Maintenance must return standing_context and history entry lists.",
                    )
                if len(edit.history) > MAINTENANCE_HISTORY_LIMIT:
                    return CodeRunSettlement(
                        claim=claim,
                        outcome=CodeRunOutcome.FAILED,
                        detail="Maintenance output exceeds the editable history page.",
                    )
                return CodeRunSettlement(
                    claim=claim,
                    outcome=CodeRunOutcome.SUCCEEDED,
                    maintenance_output=submission.maintenance_input.model_copy(
                        update={"edit": edit}
                    ),
                )
            if (
                not isinstance(entries, list)
                or len(entries) > 128
                or any(
                    not isinstance(entry, str) or len(entry) > 24000
                    for entry in entries
                )
            ):
                return CodeRunSettlement(
                    claim=claim,
                    outcome=CodeRunOutcome.FAILED,
                    detail="Maintenance must return a list of history strings.",
                )
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.SUCCEEDED,
                maintenance_output=submission.maintenance_input.model_copy(
                    update={"entries": tuple(entries)}
                ),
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
            **tails,
        )


def _source_line(code: str, line: int) -> str | None:
    lines = code.splitlines()
    return lines[line - 1].rstrip() if 1 <= line <= len(lines) else None
