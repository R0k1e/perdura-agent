"""The check receipt the Agent reads: the lines, and what did not fit.

The payload already holds the bounded rendering, so this projection carries it
across and drops the count nobody needs to read -- a receipt that left nothing
out says so by not saying anything, the same rule
``step_write_receipt_transform`` follows for its own zero counts.

No identifier of the Step or the Task is carried: the Agent addresses a mailbox
item by its own coordinate, and the item's meta already states its authority
and time.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
)
from perdura.kernel.execution.step_check_receipt import StepCheckReceipt
from perdura.primitive.json import JsonObject


class StepCheckReceiptPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=StepCheckReceipt,
            location="task.step_check_receipt.projection",
        )
        return AgentVisibleMessageProjection(data=agent_visible_check_receipt(payload))


def agent_visible_check_receipt(receipt: StepCheckReceipt) -> JsonObject:
    """What passed, and how many passing calls no line names."""

    data: JsonObject = {"checks": list(receipt.lines)}
    if receipt.checks_not_listed:
        data["checks_not_listed"] = receipt.checks_not_listed
    return data


__all__ = ["StepCheckReceiptPresentation", "agent_visible_check_receipt"]
