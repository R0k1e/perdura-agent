"""Canonical Message evidence accepted by Work tools."""

from perdura.abi.notice.message_transform import (
    AgentVisibleMessageCarrier,
    ContextGoalReference,
)
from perdura.abi.tool.handle import BaseHandle


def _message_id_from_tool_value(value: object) -> str:
    if isinstance(value, ContextGoalReference):
        return str(value.opened_message_id)
    if isinstance(value, AgentVisibleMessageCarrier):
        return str(value.meta["message_id"])
    if isinstance(value, str) and value:
        return value
    if isinstance(value, BaseHandle):
        message_id = value.identity_data().get(
            "message_id"
        ) or value.identity_data().get("reply_to_message_id")
        if isinstance(message_id, str) and message_id:
            return message_id
    raise ValueError(
        "A Work ref must be this Context goal, a message Handle or a message id; "
        f"received {type(value).__name__}"
    )
