"""What a refused Run boundary stated about the WorkItems holding it.

A Step-path ``return`` was once refused while any WorkItem of the Context
was open. No admission refuses one now; these models remain the shape of
``StepError.boundary_refusal`` on ``step.failed`` facts recorded before, so
retained history still decodes.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Self

from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import WorkItemId
from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class RunBoundaryKind(StrEnum):
    """The Run boundary held by open WorkItems."""

    SUCCEED = "succeed"


@unique
class RunBoundaryNextAction(StrEnum):
    """The next action a WorkItem's phase and availability admit."""

    NEVER_STARTED = "never_started"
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
