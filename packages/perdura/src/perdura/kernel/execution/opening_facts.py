"""Everything the runtime knew about one Task when it started, resolved once.

The facts each grew as their own change did and each answers the same
question: what did the runtime already know when this Task began. They arrive
together on `StartTask`, so a later opening fact extends this value and
registers a contributor in `task_opening_brief`, and adds no field to the
command.
"""

from __future__ import annotations

from perdura.kernel.execution.capability_listing import RunBoundCapabilityListing
from perdura.kernel.execution.input_listing import RunInputListing
from perdura.kernel.execution.workdir_listing import WorkdirListing
from pydantic import BaseModel, ConfigDict, Field


class RunOpeningFacts(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    inputs: RunInputListing = Field(default_factory=RunInputListing)
    workdir: WorkdirListing = Field(default_factory=WorkdirListing)
    capabilities: RunBoundCapabilityListing = Field(
        default_factory=RunBoundCapabilityListing
    )


__all__ = ["RunOpeningFacts"]
