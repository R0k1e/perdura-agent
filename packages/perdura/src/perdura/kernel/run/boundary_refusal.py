"""What a refused Run boundary states about the WorkItems holding it.

``admit_run_boundary`` (kernel/run/boundary_admission.py) refuses a
``suspend()`` that leaves an ACTIVE WorkItem with nothing to wake its Run and
a ``return`` while any WorkItem of the Context is open. The models here
are what that refusal carries on its ``StepError``: every WorkItem that holds
the boundary, why each one does, how many other open WorkItems are not a
reason, and the one class of next action each named item's phase and
availability admit.

They live beside ``StepError`` rather than inside kernel/task/models.py only
because that module is at its size budget; ``StepError.boundary_refusal``
imports from here, and the refusal is durable on the ``step.failed`` fact.
Nothing parses these facts back out of ``StepError.summary`` -- the summary is
rendered *from* this value, never read into one.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Self

from perdura.abi.execution.run_owned_operations import WorkWaitKind
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import WorkItemId
from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class RunBoundaryKind(StrEnum):
    """The Run boundary held by open WorkItems."""

    WAIT = "wait"
    SUCCEED = "succeed"


@unique
class RunBoundaryNextAction(StrEnum):
    """The next action a WorkItem's phase and availability admit."""

    NEVER_STARTED = "never_started"
    ACTIVE_WITH_NO_WAKER = "active_with_no_waker"
    OPEN_AT_RETURN = "open_at_return"


class RunBoundaryHeldBy(BaseModel):
    """One WorkItem that holds a refused Run boundary, and why it does.

    ``work_item_id`` is the same identity ``WorkItemHandle`` declares as
    its ``identity_fields``, so the Agent joins this entry to a public name by
    reading the ``[Handles]`` section it already holds. ``goal`` is a bounded
    excerpt taken with the shared ``build_value_excerpt`` discipline: display
    evidence, never the authority for the WorkItem's goal.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    goal: str = Field(min_length=1)
    phase: WorkPhase
    # None is the single representation of "this WorkItem has no registered
    # wait".
    wait_kind: WorkWaitKind | None = None
    # The unfinished prerequisites that make this item unavailable, empty for
    # every availability that is not BLOCKED or BLOCKED_BY_CANCELLED.
    next_action: RunBoundaryNextAction


class RunBoundaryRefusal(BaseModel):
    """Every WorkItem holding a refused boundary, plus the compliant count."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    boundary: RunBoundaryKind
    held_by: tuple[RunBoundaryHeldBy, ...]
    compliant_open_items: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _require_a_named_holder(self) -> Self:
        if not self.held_by:
            raise ValueError(
                "RunBoundaryRefusal.held_by: a refusal names at least one "
                "WorkItem; an unheld boundary is admitted, not refused"
            )
        return self


__all__ = [
    "RunBoundaryHeldBy",
    "RunBoundaryKind",
    "RunBoundaryNextAction",
    "RunBoundaryRefusal",
]
