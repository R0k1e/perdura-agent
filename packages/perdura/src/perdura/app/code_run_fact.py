"""The one fact every execution reader orders, counts, links and opens by."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunId,
    DashboardCodeRunOrigin,
    DashboardCodeRunRef,
    DashboardCodeRunStatus,
)
from perdura.kernel.context.code_run_state import (
    CodeRunSettlement,
    InferenceTurnRecord,
    UnreadableRow,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceChangeCounts
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    SubscriptionId,
    WorkItemId,
)


@dataclass(frozen=True, slots=True)
class CodeRunFact:
    """What every reader orders, counts, links and opens a CodeRun by."""

    context_id: ContextId
    code_run_id: DashboardCodeRunId
    number: int
    inference_id: InferenceAddress | None
    origin: DashboardCodeRunOrigin
    title: str | None
    status: DashboardCodeRunStatus
    submitted_message_id: MessageId
    submitted_at: OccurredAt
    started_at: OccurredAt | None
    settled_message_id: MessageId | None
    settled_at: OccurredAt | None
    work_item_ids: tuple[WorkItemId, ...]
    error: str | None
    # How long the code itself ran, where that was measured.
    execution_ms: int | None
    subscription_id: SubscriptionId | None = None
    # The damaged row it only tells of, for a notice of the Host.
    unreadable: UnreadableRow | None = None
    claim_id: MessageId | None = None
    settlement: CodeRunSettlement | None = None
    turn: InferenceTurnRecord | None = None
    head_call: str | None = None
    namespace_change_counts: StepNamespaceChangeCounts | None = None
    released_step: bool = False

    @property
    def ref(self) -> DashboardCodeRunRef:
        return DashboardCodeRunRef(
            context_id=self.context_id,
            inference_id=self.inference_id,
            code_run_id=self.code_run_id,
        )

    @property
    def settled(self) -> bool:
        return self.settled_at is not None

    @property
    def failed(self) -> bool:
        return self.status in FAILED_CODE_RUNS


FAILED_CODE_RUNS = frozenset(
    {DashboardCodeRunStatus.FAILED, DashboardCodeRunStatus.INTERRUPTED}
)

__all__ = ["FAILED_CODE_RUNS", "CodeRunFact"]
