"""Whether each canonical Run and Step fact is an Inbox input.

None is: each is shown where its Run's record is read. A Run recorded before
native execution reads no further input, so none of them wakes the model.
"""

from __future__ import annotations

from perdura.abi.notice.message_visibility import MessageVisibility, WakeNever

RUN_COMPRESSION_REQUEST_VISIBILITY = MessageVisibility(inbox=False, wake=WakeNever())

RUN_MAINTENANCE_REQUEST_VISIBILITY = MessageVisibility(inbox=False, wake=WakeNever())

STEP_WRITE_RECEIPT_VISIBILITY = MessageVisibility(inbox=False, wake=WakeNever())

STEP_CHECK_RECEIPT_VISIBILITY = MessageVisibility(inbox=False, wake=WakeNever())

__all__ = [
    "RUN_COMPRESSION_REQUEST_VISIBILITY",
    "RUN_MAINTENANCE_REQUEST_VISIBILITY",
    "STEP_CHECK_RECEIPT_VISIBILITY",
    "STEP_WRITE_RECEIPT_VISIBILITY",
]
