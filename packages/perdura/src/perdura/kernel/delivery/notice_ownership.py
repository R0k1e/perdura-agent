"""Canonical sender ownership of provider delivery notices."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM, context_endpoint_id
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.kernel.communication.messages import ImDeliveryTarget
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.delivery.messages import DeliveryAbandoned, DeliverySucceeded
from perdura.kernel.delivery.models import DeliveryPhase, DeliveryRecord
from perdura.primitive.identities import MessageId
from pydantic import BaseModel

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


def ordinary_external_send(state: ContextState, delivery: DeliveryRecord) -> bool:
    target = delivery.provider_target
    if isinstance(target, ImDeliveryTarget) and target.provider == DASHBOARD_PLATFORM:
        return False
    posted = message_by_id(state.communication, delivery.message_id)
    if posted is None or isinstance(posted.content, InteractionRequestContent):
        return False
    return not any(
        _activation_greeting(operation) == delivery.message_id
        for operation in state.operations.operations
    )


def native_delivery_notice(state: ContextState, data: BaseModel) -> bool:
    """A queued CodeRun send has no Step audience; its sender takes the result.

    A Dashboard send already holds the message. Interaction requests and
    activation greetings have their own replies or results. An ordinary
    external send returns a queued receipt and has no Delivery awaiter.
    """
    if not isinstance(data, DeliverySucceeded | DeliveryAbandoned):
        return False
    delivery = state.delivery.require(data.delivery_id)
    posted = message_by_id(state.communication, delivery.message_id)
    if (
        posted is None
        or data.message_id != delivery.message_id
        or posted.code_run_id is None
        or posted.sender_endpoint_id != context_endpoint_id(state.record.context_id)
    ):
        return False
    terminal = (
        DeliveryPhase.SUCCEEDED
        if isinstance(data, DeliverySucceeded)
        else DeliveryPhase.ABANDONED
    )
    return delivery.phase is terminal and ordinary_external_send(state, delivery)


def admitted_delivery_notice(state: ContextState, data: BaseModel) -> bool:
    """Whether the Context's own inbox admits this terminal delivery notice.

    Every abandoned delivery reaches its sender, an interaction request
    included; a succeeded one only when it was an ordinary external send.
    """
    if not isinstance(data, DeliverySucceeded | DeliveryAbandoned):
        return False
    delivery = state.delivery.require(data.delivery_id)
    if isinstance(data, DeliveryAbandoned):
        return delivery.phase is DeliveryPhase.ABANDONED
    return delivery.phase is DeliveryPhase.SUCCEEDED and ordinary_external_send(
        state, delivery
    )


def _activation_greeting(operation: OperationRecord) -> MessageId | None:
    if operation.request.name != IMOperation.ACTIVATION.value:
        return None
    arguments = operation.request.arguments
    identity = arguments.get("identity") if isinstance(arguments, dict) else None
    if not isinstance(identity, dict):
        return None
    activation = IMActivationIdentity.model_validate(identity)
    if activation.delivery is None:
        return None
    return activation.delivery.message_id
