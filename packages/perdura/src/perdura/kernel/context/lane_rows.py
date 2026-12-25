"""What the lanes of a Context ask its rows before they start or end work.

The lanes ask again after every commit, so each answer rests on rows that a
lookup finds and that do not grow with what the Context did.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunSubmission,
    InferenceAdmission,
)
from perdura.kernel.context.events.firing_rows import (
    dispatchable_firings,
    subscription_row,
)
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.pending_firings import PendingEventFiring
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.open_code import open_code_runs
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    INFERENCE,
    OPERATION,
    active_inference,
    context_of,
)
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord


@dataclass(frozen=True, slots=True)
class LaneWork:
    """The work of one Context that has not ended."""

    now: ContextNow
    goal_revision: int
    inference: InferenceAdmission | None
    submitted: tuple[CodeRunSubmission, ...]
    running: tuple[CodeRunClaim, ...]

    @property
    def unclaimed(self) -> tuple[CodeRunSubmission, ...]:
        """The code nothing runs yet, in the order it was submitted."""

        claimed = {claim.code_run_id for claim in self.running}
        return tuple(item for item in self.submitted if item.code_run_id not in claimed)

    def submission_of(self, claim: CodeRunClaim) -> CodeRunSubmission | None:
        return next(
            (item for item in self.submitted if item.code_run_id == claim.code_run_id),
            None,
        )


def lane_work(rows: ContextRows) -> LaneWork:
    return LaneWork(
        now=context_now(rows),
        goal_revision=goal_revision(rows),
        inference=active_inference(rows),
        submitted=open_code_runs(rows),
        running=rows.all(CODE_RUN_CLAIM),
    )


def open_calls(rows: RowReader) -> tuple[NativeOperationRecord, ...]:
    """Every call that has not ended, in the order they were made."""

    return rows.where(OPERATION, "open", "1")


def controlled_inference(rows: RowReader) -> InferenceAdmission | None:
    """The Inference a person paused, cancelled or retried last, if any."""

    context = context_of(rows)
    if context.control_inference_id is not None:
        admission = rows.get(INFERENCE, str(context.control_inference_id))
        if admission is None:
            raise ValueError("Context control names an absent Inference")
        return admission
    if context.control_execution_id is None:
        return None
    ran = rows.where(INFERENCE, "legacy_run", str(context.control_execution_id))
    return next(iter(ran), None)


def interrupted_maintenance(rows: RowReader) -> InferenceAdmission | None:
    """The Maintenance that had staged an edit and has not ended."""

    active = active_inference(rows)
    if (
        active is None
        or not active.maintenance
        or not read_sections(rows).staged_edits_of(
            inference_id=active.origin.operation_id
        )
    ):
        return None
    return active


def firings_to_start(
    rows: RowReader, *, limit: int
) -> tuple[tuple[PendingEventFiring, EventSubscriptionRecord], ...]:
    """The oldest firings whose code may start, each with its subscription."""

    return tuple(
        (firing, subscription_row(rows, firing.subscription_id))
        for firing in dispatchable_firings(rows)[:limit]
    )


__all__ = [
    "LaneWork",
    "controlled_inference",
    "firings_to_start",
    "interrupted_maintenance",
    "lane_work",
    "open_calls",
]
