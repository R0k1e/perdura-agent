"""Context partition names as the revision 1 to 5 upgrade steps read them.

Those steps rewrite stores written before the current revision, whose partitions keep
these names whatever the current partition catalog calls them.
"""

from __future__ import annotations

from enum import StrEnum, unique


@unique
class RetiredPartition(StrEnum):
    CONVERSATION_INPUT = "context.conversation_input"
    CURRENT_OPERATION = "context.current_operation"
    CURRENT_STEP = "context.current_step"
    EVENT_SUBSCRIPTION = "context.event_subscription"
    GROUNDED_WRITE_VERSION = "context.grounded_write_version"
    OPERATION = "context.operation"
    RESULT_STORE = "context.result_store"
    RUN = "context.execution"
    RUN_INBOX_DELIVERY = "context.run_inbox_delivery"
    RUN_INBOX_FRAME = "context.run_inbox_frame"
    SCHEDULE = "context.schedule"
    STEP = "context.step"
    STEP_PROMPT = "context.step_prompt"
    WORK_ITEM = "context.work_item"


__all__ = ["RetiredPartition"]
