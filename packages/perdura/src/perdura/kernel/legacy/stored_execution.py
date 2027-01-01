"""Values the retired execution records hold as revisions 1 to 5 stored them.

The upgrade steps that read those records compare against these stored
values, so a change to a current model does not change what an older store
means.
"""

from __future__ import annotations

# A Run in one of these phases had ended or was not executing.
STORED_SETTLED_RUN_PHASES = frozenset(
    {"succeeded", "failed", "cancelled", "waiting", "paused"}
)
# A Run in one of these phases was executing when the store was written.
STORED_EXECUTING_RUN_PHASES = frozenset({"running", "pausing", "cancelling"})
# An Inbox delivery its Run had not yet read; a delivery without a phase is one.
STORED_PENDING_DELIVERY_PHASE = "pending"

__all__ = [
    "STORED_EXECUTING_RUN_PHASES",
    "STORED_PENDING_DELIVERY_PHASE",
    "STORED_SETTLED_RUN_PHASES",
]
