"""What was passed to one Task as its inputs, resolved at its start.

A declared input is something passed to the Task. A file that is merely
present in a directory the Task reaches is not one, so nothing here is read
from a mount.

The kernel does no I/O: an impure caller resolves this value from the Task's
definition and puts it on `StartTask`, the same shape
`decide_complete_work_item` uses.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class RunInputListing(BaseModel):
    """The Resources this Task's definition lists as its inputs.

    A registered input Resource is content-addressed, so it has an identity
    here and no path -- the path it was registered from is retained nowhere.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_resource_ids: tuple[str, ...] = ()


__all__ = ["RunInputListing"]
