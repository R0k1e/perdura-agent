"""Canonical sender ownership of provider delivery notices."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.message_transform import (
    IMActivationUserAction,
    IMActivationUserActionBinding,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM, context_endpoint_id
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
)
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

    A Dashboard send already holds the message. Interaction requests have
    their own replies, and an activation greeting its activation's result,
    except a greeting the provider refused until the person writes first:
    that notice tells the Agent the action its pending activation needs.
    An ordinary external send returns a queued receipt and has no Delivery
    awaiter.
    """
    if not isinstance(data, DeliverySucceeded | DeliveryAbandoned):
        return False
    delivery = state.delivery.require(data.delivery_id)
    if data.message_id != delivery.message_id:
        return False
    if isinstance(data, DeliveryAbandoned) and (
        delivery.phase is DeliveryPhase.ABANDONED
        and activation_user_action(state, data) is not None
    ):
        return True
    posted = message_by_id(state.communication, delivery.message_id)
    if (
        posted is None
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


def activation_user_action(
    state: ContextState, abandoned: DeliveryAbandoned
) -> IMActivationUserAction | None:
    """The action an activation greeting refused before inbound asks of a person.

    It is read from facts that never change once the greeting is abandoned,
    so the notice stays the same input whatever the activation does later.
    """
    if (
        abandoned.error.category is not DeliveryErrorCategory.UNSUPPORTED_CAPABILITY
        or abandoned.error.possibly_delivered
    ):
        return None
    delivery = state.delivery.require(abandoned.delivery_id)
    target = delivery.provider_target
    if (
        not isinstance(target, ImDeliveryTarget)
        or not target.setup_person
        or not isinstance(target.binding, PreparedAccountDeliveryBinding)
    ):
        return None
    if not any(
        _activation_greeting(operation) == delivery.message_id
        and _greeted_person(operation) == target.setup_person
        for operation in state.operations.operations
    ):
        return None
    return IMActivationUserAction(
        platform=target.provider, name=target.binding.account.profile_name
    )


def pending_activation_user_action(
    state: ContextState, abandoned: DeliveryAbandoned
) -> IMActivationUserActionBinding | None:
    """The action an abandoned greeting names while its activation still needs it."""
    action = activation_user_action(state, abandoned)
    if action is None:
        return None
    delivery = state.delivery.require(abandoned.delivery_id)
    target = delivery.provider_target
    if not isinstance(target, ImDeliveryTarget) or not isinstance(
        target.binding, PreparedAccountDeliveryBinding
    ):
        return None
    if any(
        isinstance((descriptor := row.endpoint.descriptor), ImEndpointDescriptor)
        and descriptor.session is not None
        and descriptor.setup_person == target.setup_person
        and descriptor.setup_account == target.binding.account
        for row in state.communication.endpoints
    ):
        return None
    if not any(
        operation.outcome is None
        and _activation_greeting(operation) == delivery.message_id
        for operation in state.operations.operations
    ):
        return None
    return IMActivationUserActionBinding(
        delivery_id=delivery.delivery_id, action=action
    )


def _activation_identity(operation: OperationRecord) -> IMActivationIdentity | None:
    if operation.request.name != IMOperation.ACTIVATION.value:
        return None
    arguments = operation.request.arguments
    identity = arguments.get("identity") if isinstance(arguments, dict) else None
    if not isinstance(identity, dict):
        return None
    return IMActivationIdentity.model_validate(identity)


def _activation_greeting(operation: OperationRecord) -> MessageId | None:
    activation = _activation_identity(operation)
    if activation is None or activation.delivery is None:
        return None
    return activation.delivery.message_id


def _greeted_person(operation: OperationRecord) -> str | None:
    activation = _activation_identity(operation)
    if activation is None or activation.delivery is None:
        return None
    return activation.delivery.setup_person
