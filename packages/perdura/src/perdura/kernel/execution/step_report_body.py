"""Stored Step report and its independently addressed mailbox view."""

from enum import StrEnum, unique
from typing import Self

from perdura.abi.execution.run_wait_reason import PendingHandleReference
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.execution.models import StepError
from perdura.kernel.execution.step_sentences import AgentSentence
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq
from pydantic import BaseModel, ConfigDict, Field, model_validator

STEP_REPORT = parse_message_name("step.report")


@unique
class StepReportOutcome(StrEnum):
    """How the Step a report describes ended.

    Two members, because a report exists only for a Step whose Task
    continues. An errored exit must fail its Task
    (`RecordStepExit._validate_task_message_id`) and a cancelled Step is
    minted by `decide_cancel_task` rather than by a Step exit at all, so
    neither can reach a report. A third member would be unreachable rather
    than merely unused.
    """

    COMPLETED = "completed"
    FAILED = "failed"


class StepReportBody(BaseModel):
    """Everything one Step did, as one fact its own Task reads next."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: StepSeq
    mode: StepMode
    outcome: StepReportOutcome
    error: StepError | None = None
    completion_notice: AgentSentence | None = None
    executed_boundary: str | None = None
    # The bounded view of the Step's output, already reduced to
    # OBSERVATION_TEXT_CHAR_LIMIT by fold_text before the report is
    # built. This is the whole field, not an excerpt beside a longer one: the
    # unbounded source stays on StepExecutionRecord.text_output, which the
    # Dashboard reads and no Agent path carries. `text_truncated` states that
    # this view omits characters the source held.
    text_output: str = ""
    text_truncated: bool = False
    # Structured files (json, yaml, toml, csv and kin) this Step's own Python
    # code read and that this Task never showed with file.show and never wrote:
    # the shape in which code branches on a data shape nobody looked at.
    # Decided at Step exit from the Operation authority, because a guide reads
    # no Job state. Read capture is the Python interception layer, so a file
    # read through the Shell never appears here.
    assert_executed: bool = False
    discarded_variable: str | None = None
    unshown_structured_inputs: tuple[str, ...] = ()
    # How many wake-eligible deliveries this Step left unread when it parked
    # its Task with no declared waker (parked_waker.unread_at_park). WakeNever
    # pending is mailbox context, not a bounce.
    unread_at_park: int = Field(default=0, ge=0)
    # Historical Step-report field. get() never parks; new Steps leave this None.
    parked_on_not_ready_handle: PendingHandleReference | None = None
    # The index of the first Step of a no-progress streak that this Step
    # brings one short of the limit (kernel/run/no_progress.py); None otherwise.
    no_progress_since: StepSeq | None = None
    # Whether the Step ended by parking its Task with suspend(). A parking
    # Step's own output is read on the Task's next wake rather than being one.
    parked: bool = False
    # Whether the Step ended parked because a call of its own was still waiting
    # for an approval. That call did not run; the card is pending.
    parked_for_approval: bool = False
    # Historical Step-report field: a parking Step's own output no longer
    # wakes it, so no new report sets this.
    own_output_woke: bool = False

    @model_validator(mode="after")
    def _require_failure_evidence(self) -> Self:
        if self.outcome is StepReportOutcome.COMPLETED and self.error is not None:
            raise ValueError("StepReport.error belongs to a failed outcome only")
        if self.outcome is StepReportOutcome.FAILED and self.error is None:
            raise ValueError("StepReport.error is required for a failed outcome")
        return self


class StepReport(StepReportBody):
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    handles_now_reachable: tuple[str, ...] = ()
