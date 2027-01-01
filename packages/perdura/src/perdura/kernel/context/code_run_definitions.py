"""Commit code admission, exclusive claim, and terminal outcomes in the Context."""

from typing import Annotated, Self

from perdura.abi.execution.syscall import (
    OperationRecord,
    SyscallErrorCategory,
)
from perdura.abi.notice.message import (
    ExternalProtocolData,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.observability import InterruptedCallReason
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderAttempt,
    ProviderErrorCode,
)
from perdura.kernel.context.code_run_state import (
    FAILED_REQUEST_FINISH_REASON,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStillRunning,
    CodeRunSubmission,
    ContextInferenceOrigin,
    RequestFinish,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN as SUBMIT_CODE_RUN,
)
from perdura.kernel.context.maintenance_effect import (
    MaintenanceEffect,
)
from perdura.kernel.execution.models import StepProgress
from perdura.kernel.execution.provider_calls import InterruptedCall
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

CLAIM_CODE_RUN = CommandName("code_run.claim")
SETTLE_CODE_RUN = CommandName("code_run.settle")
REMIND_CODE_RUN = CommandName("code_run.remind")
CANCEL_CODE_RUN = CommandName("code_run.cancel")
# The wire names predate private model text and stay as the retained log
# records them.
END_INFERENCE = CommandName("inference.record_reply")
RECORD_INFERENCE_REQUEST = CommandName("inference.record_request")
END_FULL_INFERENCE = CommandName("inference.end_full")
CODE_RUN_SUBMITTED = parse_message_name("code_run.submitted")
INFERENCE_ENDED = parse_message_name("inference.reply_recorded")
INFERENCE_REQUEST_RECORDED = parse_message_name("inference.request_recorded")
CODE_RUN_NAMESPACE_OBSERVED = parse_message_name("code_run.namespace_observed")


def code_run_settlement_command_id(claim_id: MessageId) -> CommandId:
    return derive_downstream_command_id(claim_id, SETTLE_CODE_RUN)


class RecordCodeRunTransition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource


class CodeRunSubmitted(BaseModel):
    """A CodeRun was submitted. Its row holds the code and all it was asked with."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    # The answer of the model that wrote it, None when no model did.
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ] = None
    # The answer has null for its code, which is word for word the row's.
    code_in_row: bool = Field(default=False, exclude_if=lambda value: not value)


class InferenceEnded(BaseModel):
    """An inference whose last turn called no tool, with that turn's text.

    The text is the model's own and is sent to nobody.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: OperationId
    goal_revision: int = Field(ge=0)
    inference_origin: ContextInferenceOrigin | None = None
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ]
    inference_turn: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    # When the model call that ended the inference began.
    requested_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What publishing the Maintenance revision this inference ends changes;
    # absent for every other inference and for earlier settlements.
    maintenance_effect: MaintenanceEffect | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class InferenceRequestRecorded(BaseModel):
    """A model request that neither submitted code nor ended its inference.

    Either the provider answered with something that cannot run, kept with
    what the model is told about it, or the request failed, or something else
    ended it: a cancel, a pause, a Host stop or an error of the runtime.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_origin: ContextInferenceOrigin
    inference_turn: int = Field(ge=0)
    requested_at: OccurredAt
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ] = None
    problem: str | None = Field(default=None, min_length=1)
    failure: ProviderErrorCode | None = None
    # Every provider call of a failed request, the failing one last.
    calls: tuple[ProviderAttempt, ...] = ()
    # The call after them that had no outcome when the request was ended.
    interrupted: InterruptedCall | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    progress_chain: str | None = None
    progress: StepProgress | None = None
    # The consecutive answers and CodeRuns without progress reached the limit.
    progress_limited: bool = False

    @model_validator(mode="after")
    def _require_one_outcome(self) -> Self:
        answered = self.provider_completion is not None and self.problem is not None
        failed = self.failure is not None and bool(self.calls)
        if [answered, failed, self.interrupted is not None].count(True) != 1:
            raise ValueError(
                "A recorded request was answered with a problem, failed in a call "
                "or was interrupted in one"
            )
        return self

    def finish(self) -> RequestFinish:
        if self.provider_completion is None:
            last = () if self.interrupted is None else (self.interrupted,)
            return RequestFinish(
                FAILED_REQUEST_FINISH_REASON,
                tuple(call.usage for call in (*self.calls, *last)),
                (
                    *(call.code for call in self.calls),
                    *(InterruptedCallReason.INTERRUPTED for _ in last),
                ),
            )
        return RequestFinish.of_completion(
            ModelCompletion.model_validate(self.provider_completion)
        )


class EndInference(RecordCodeRunTransition):
    ended: InferenceEnded


class RecordInferenceRequest(RecordCodeRunTransition):
    request: InferenceRequestRecorded
    # The consecutive no-progress limit a rejected answer is judged against.
    progress_limit: int = Field(default=5, ge=1)


class EndFullInference(RecordCodeRunTransition):
    context_id: ContextId
    inference_origin: ContextInferenceOrigin
    conversation_reply_to: MessageId | None = None
    progress_limited: bool = False
    reason: str = Field(min_length=1)


class SubmitCodeRun(RecordCodeRunTransition):
    submission: CodeRunSubmission
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ] = None
    requested_at: OccurredAt | None = None
    # The first call in the code of a firing. Whoever submits it has read the
    # function: a damaged one must not fail inside this Command.
    head_call: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ClaimCodeRun(RecordCodeRunTransition):
    claim: CodeRunClaim


class CodeRunCancelRequested(BaseModel):
    """Someone asked to stop one CodeRun; the others keep running."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    context_id: ContextId
    reason: str = Field(min_length=1, max_length=500)


class RemindCodeRun(RecordCodeRunTransition):
    reminder: CodeRunStillRunning


class CancelCodeRun(RecordCodeRunTransition):
    cancellation: CodeRunCancelRequested


class SettleCodeRun(RecordCodeRunTransition):
    settlement: CodeRunSettlement
    # Whether the submitting inference waited in this code's window when the
    # settlement was decided. The window lives only in the Host that runs the
    # inference, so the settler reads it there and states it here.
    awaited: bool = False
    # The consecutive no-progress limit this settlement is judged against.
    progress_limit: int = Field(default=5, ge=1)
    # The resident namespace observed after this CodeRun published it, as the
    # sandbox reported it.
    namespace: Annotated[
        JsonValue, ExternalProtocolData(protocol="sandbox.namespace-observation")
    ] = None


# The refusals the end of cancelled code tells, the latest ones.
_REFUSALS_TOLD = 3


def with_refusals(
    fact: CodeRunSettlement, operations: tuple[OperationRecord, ...]
) -> CodeRunSettlement:
    """Cancelled code with why its last calls were refused.

    It may have ended before it read a refusal, and it leaves no traceback.
    """

    if fact.outcome is not CodeRunOutcome.CANCELLED or fact.traceback:
        return fact
    refused = dict.fromkeys(
        operation.error.agent_sentence
        for operation in operations
        if operation.error is not None
        and operation.error.category is SyscallErrorCategory.POLICY
    )
    if not refused:
        return fact
    reasons = " ".join(list(refused)[-_REFUSALS_TOLD:])
    return fact.model_copy(
        update={"detail": f"{fact.detail}. {reasons}" if fact.detail else reasons}
    )
