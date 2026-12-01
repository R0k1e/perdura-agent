"""Canonical Message evidence accepted by Work tools."""

from perdura.abi.notice.message_transform import (
    AgentVisibleMessageCarrier,
    ContextGoalReference,
)


def _message_id_from_tool_value(value: object) -> str:
    if isinstance(value, ContextGoalReference):
        return str(value.opened_message_id)
    if isinstance(value, AgentVisibleMessageCarrier):
        return str(value.meta["message_id"])
    raise ValueError(
        f"A Work ref must be this Context goal or a mailbox Message; received {type(value).__name__}"
    )
