"""Execute committed CodeRuns on an already bound resident sandbox."""

from collections.abc import Callable
from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import (
    SandboxFailedOutcome,
    SandboxFinishOutcome,
    SandboxStepOutcome,
    SandboxWaitOutcome,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.public_value_projection import PythonValueProjectionMode
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueRepository,
    PythonValueSlot,
)
from perdura.kernel.execution.sandbox_errors import is_dead_residency_error
from perdura.kernel.run.maintenance_round import (
    MAINTENANCE_HISTORY_LIMIT,
    MaintenanceEdit,
)
from perdura.primitive.identities import ContextId, OccurredAt
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL
from pydantic import ValidationError


class CodeRunSandbox(Protocol):
    async def exec_block(
        self,
        *,
        submission: SandboxSubmission,
        canonical_code: str,
        first_operation_ordinal: int,
        deadline_at: OccurredAt,
        kill_at: OccurredAt,
        code_preparation: CodeRuntimePreparation,
    ) -> SandboxStepOutcome: ...


class ResidentCodeRunExecutor:
    """Convert sandbox results into Context-owned settlement data."""

    def __init__(
        self,
        context_id: ContextId,
        process: CodeRunSandbox,
        values: PythonValueRepository,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._context_id = context_id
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
        result = await self._process.exec_block(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken(str(claim.claim_id)),
                ordinal=ordinal,
            ),
            canonical_code=submission.canonical_code,
            first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
            deadline_at=submission.deadline_at,
            kill_at=submission.deadline_at,
            code_preparation=submission.inputs,
        )
        if isinstance(result, SandboxFailedOutcome):
            if result.code_decision is not None:
                return CodeRunSettlement(
                    claim=claim,
                    outcome=CodeRunOutcome.NEEDS_DECISION,
                    decision=result.code_decision,
                )
            return CodeRunSettlement(
                claim=claim,
                outcome=(
                    CodeRunOutcome.INTERRUPTED
                    if is_dead_residency_error(result.step_error)
                    else CodeRunOutcome.FAILED
                ),
                detail=result.step_error.agent_sentence,
            )
        if isinstance(result, SandboxWaitOutcome):
            return CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.FAILED,
                detail="Code runs must await handles through asyncio.",
            )
        if submission.maintenance_input is not None:
            projection = (
                result.public_projection
                if isinstance(result, SandboxFinishOutcome)
                else None
            )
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
        if isinstance(result, SandboxFinishOutcome):
            projection = result.public_projection
            if (
                projection is not None
                and projection.mode is PythonValueProjectionMode.JSON
                and projection.value is None
            ):
                return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)
            value = result.return_value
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
            )
        return CodeRunSettlement(claim=claim, outcome=CodeRunOutcome.SUCCEEDED)
