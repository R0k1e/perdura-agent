"""Context partition names as the upgrade steps of a released store read them.

Those steps rewrite stores written before the current revision, whose partitions keep
these names whatever the current partition catalog calls them.
"""

from __future__ import annotations

from enum import StrEnum, unique


@unique
class RetiredPartition(StrEnum):
    CODE_GOAL_REVISION = "context.code_goal_revision"
    CODE_RUN_ARCHIVE = "context.code_run_archive"
    CODE_RUN_PENDING = "context.code_run_pending"
    CODE_RUN_RECORD = "context.code_run_record"
    CODE_RUN_SETTLED = "context.code_run_settled"
    COMMUNICATION_MESSAGE = "context.communication_message"
    CONVERSATION = "context.conversation"
    CONVERSATION_INPUT = "context.conversation_input"
    CURRENT_OPERATION = "context.current_operation"
    CURRENT_STEP = "context.current_step"
    DELEGATION = "context.delegation"
    EVENT_ACTION = "context.event_action"
    EVENT_OCCURRENCE = "context.event_occurrence"
    EVENT_SUBSCRIPTION = "context.event_subscription"
    GOAL_RESULT_PUBLICATION = "context.goal_result_publication"
    GOAL_RESULT_VERSION = "context.goal_result_version"
    GROUNDED_WRITE_VERSION = "context.grounded_write_version"
    INBOX_ENTRY = "context.inbox_entry"
    INBOX_SETTLED = "context.inbox_settled"
    INFERENCE_ADMISSION = "context.inference_admission"
    INFERENCE_TURN = "context.inference_turn"
    MAINTAINED_HISTORY = "context.maintained_history"
    METADATA = "context.metadata"
    NAMESPACE_HEAD = "context.namespace_head"
    OPERATION = "context.operation"
    PROMPT_DEFINITION = "context.prompt_definition"
    RESULT_STORE = "context.result_store"
    RUN = "context.execution"
    RUN_INBOX_DELIVERY = "context.run_inbox_delivery"
    RUN_INBOX_FRAME = "context.run_inbox_frame"
    RUN_NAME = "context.run_name"
    SCHEDULE = "context.schedule"
    STEP = "context.step"
    STEP_PROMPT = "context.step_prompt"
    WORK_ITEM = "context.work_item"


__all__ = ["RetiredPartition"]
