"""Pure Agent-visible projection for provider delivery failure facts."""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    DeliveryOriginRunAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    NoRunAudience,
    WakeAlways,
    WakeNever,
)
from perdura.abi.plugin.endpoint import (
    DASHBOARD_PLATFORM,
    context_endpoint_id,
    parse_endpoint_id,
)
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.kernel.communication.messages import ImDeliveryTarget
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.message_visibility_state import context_visibility_state
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_FAILED,
    DeliveryAbandoned,
    DeliveryFailed,
    DeliverySucceeded,
)
from perdura.kernel.delivery.models import DeliveryPhase, DeliveryRecord
from perdura.primitive.identities import EndpointId, MessageId
from pydantic import BaseModel, ConfigDict


class VisibleDeliveryAbandoned(BaseModel):
    """The Agent-facing shape of an abandoned delivery: no internal identifiers.

    MBX-004/MBX-013:
    `delivery_id` is the Host's own retry-bookkeeping identity, `reason` is
    an internal classification (`EXHAUSTED`/`TERMINAL_FAILURE`) an Agent
    cannot act on, and the full `DeliveryError.category` is the same kind of
    internal error code MBX-004 bars from an Agent-visible body. What
    belongs in the Task's Mailbox is what was being sent and why it
    stopped, stated in plain words; the canonical `DeliveryAbandoned` fact
    keeps every field for the Dashboard and the audit trail, so this
    projection is what changes, not the persisted record. `outcome_note`
    says so when the last attempt may have reached the provider, because
    whether to send it again is then the Agent's decision.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    subject: str | None
    error_detail: str
    outcome_note: str | None


UNCERTAIN_DELIVERY_NOTE = (
    "This message may or may not have been delivered. Check before sending it again."
)


def project_delivery_failure(
    message: Message,
    context: AgentViewContext,
) -> AgentVisibleMessageProjection:
    if message.meta.name in (DELIVERY_FAILED, DELIVERY_ABANDONED):
        private_payload = require_closed_frozen_model_instance(
            message.data,
            model_type=DeliveryFailed
            if message.meta.name == DELIVERY_FAILED
            else DeliveryAbandoned,
            location="delivery.transform.project_delivery_failure.disclosure",
        )
        model = next(
            (
                item
                for item in context.delivery_model_disclosures
                if item.delivery_id == private_payload.delivery_id
            ),
            None,
        )
        if model is not None:
            # The Operator retains the original canonical error and card. An
            # Agent gets only the Host-proven model and typed failure facts.
            return AgentVisibleMessageProjection(
                data={
                    "model_id": model.model_id,
                    "error": {
                        "category": private_payload.error.category.value,
                        "possibly_delivered": private_payload.error.possibly_delivered,
                    },
                }
            )
    if message.meta.name == DELIVERY_FAILED:
        # communication.delivery_failed is NoTaskAudience (MBX-013): no Task
        # ever reads this projection, only the Job-scope Glance/Dashboard
        # opening summary (has_presentation gate), so it keeps its existing
        # full-fidelity shape unchanged.
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=DeliveryFailed,
            location="delivery.transform.project_delivery_failure.failed",
        )
        # `delivery_id` is the Host's own retry-bookkeeping identity, of no
        # use even to the Dashboard reading through this same shape.
        visible = {
            key: value
            for key, value in normalize_agent_visible_data(payload).items()
            if key != "delivery_id"
        }
        return AgentVisibleMessageProjection(data=visible)
    if message.meta.name == DELIVERY_ABANDONED:
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=DeliveryAbandoned,
            location="delivery.transform.project_delivery_failure.abandoned",
        )
        projection = VisibleDeliveryAbandoned(
            message_id=payload.message_id,
            subject=payload.subject,
            error_detail=payload.error.detail,
            outcome_note=(
                UNCERTAIN_DELIVERY_NOTE if payload.error.possibly_delivered else None
            ),
        )
        visible = normalize_agent_visible_data(projection)
        action = next(
            (
                binding.action
                for binding in context.im_activation_user_actions
                if binding.delivery_id == payload.delivery_id
            ),
            None,
        )
        if action is not None:
            visible["activation"] = action.model_dump(mode="json")
        return AgentVisibleMessageProjection(data=visible)
    raise ValueError(
        "delivery.transform.project_delivery_failure: expected delivery "
        f"failure fact; actual={message.meta.name!r}"
    )


class VisibleRefusedRecipient(BaseModel):
    """One addressee the server refused while it accepted the message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    recipient: str
    reason: str


class VisibleDeliverySucceeded(BaseModel):
    """The Agent-facing shape of an accepted send.

    It names the message as the send's queued receipt did (`message_id`) and
    by its subject, and lists every recipient the server refused while it
    accepted the rest, with the server's own reason. An empty list means the
    server accepted every recipient; an IM delivery has one recipient, so its
    list is always empty.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    subject: str | None
    refused_recipients: tuple[VisibleRefusedRecipient, ...]


def project_delivery_success(
    message: Message,
    context: AgentViewContext,
) -> AgentVisibleMessageProjection:
    del context
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=DeliverySucceeded,
        location="delivery.transform.project_delivery_success",
    )
    projection = VisibleDeliverySucceeded(
        message_id=payload.message_id,
        subject=payload.subject,
        refused_recipients=tuple(
            VisibleRefusedRecipient(
                recipient=_recipient_text(refused.endpoint_id),
                reason=refused.reason,
            )
            for refused in payload.provider_receipt.refused_recipients
        ),
    )
    return AgentVisibleMessageProjection(data=normalize_agent_visible_data(projection))


def _recipient_text(endpoint_id: EndpointId) -> str:
    parsed = parse_endpoint_id(endpoint_id)
    if parsed is None or not parsed.mailbox_address:
        raise ValueError(
            "delivery.transform: a refused email recipient requires a mailbox "
            f"EndpointId; endpoint_id={endpoint_id!r}"
        )
    return parsed.mailbox_address


def _send_delivery_succeeded(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    """An Agent's own send accepted by an external service.

    A Dashboard delivery is the Host's own ledger, which holds the message
    when the send returns. An interaction request is answered by its response,
    and an IM activation greeting by its activation Handle, so neither is
    reported here a second time.
    """

    state = context_visibility_state(
        context, location="delivery.transform.admit.succeeded"
    )
    delivery_id = require_closed_frozen_model_instance(
        message.data,
        model_type=DeliverySucceeded,
        location="delivery.transform.admit.succeeded",
    ).delivery_id
    delivery = state.delivery.require(delivery_id)
    if delivery.phase is not DeliveryPhase.SUCCEEDED:
        return False
    return _ordinary_external_send(state, delivery)


def _ordinary_external_send(state: ContextState, delivery: DeliveryRecord) -> bool:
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


def native_delivery_notice(state: ContextState, message: Message) -> bool:
    """A queued CodeRun send has no Step audience; its sender takes the result.

    A Dashboard send already holds the message. Interaction requests and
    activation greetings have their own replies or results. An ordinary
    external send returns a queued receipt and has no Delivery awaiter.
    """
    data = message.data
    if not isinstance(data, DeliverySucceeded | DeliveryAbandoned):
        return False
    delivery = state.delivery.require(data.delivery_id)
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
    return delivery.phase is terminal and _ordinary_external_send(state, delivery)


def native_delivery_projection(message: Message) -> AgentVisibleMessageProjection:
    """The same public outcome as the existing delivery presentation."""
    if isinstance(message.data, DeliverySucceeded):
        return project_delivery_success(message, AgentViewContext())
    return project_delivery_failure(message, AgentViewContext())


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


def _delivery_is_abandoned(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    """Every abandoned delivery reaches the Task whose send it was.

    MBX-013:
    `DeliveryOriginTaskAudience` already resolves the delivery's originating
    Task on its own; the previous predicate additionally required the
    delivery to be carrying this Task's own `InteractionRequestContent`, so
    an ordinary abandoned send never reached its Task at all. This keeps
    the one defensive check that predicate made -- the delivery has
    actually reached its terminal ABANDONED phase -- and drops the content
    restriction entirely.
    """

    state = context_visibility_state(
        context, location="delivery.transform.admit.abandoned"
    )
    delivery_id = require_closed_frozen_model_instance(
        message.data,
        model_type=DeliveryAbandoned,
        location="delivery.transform.admit.abandoned",
    ).delivery_id
    delivery = state.delivery.require(delivery_id)
    return delivery.phase is DeliveryPhase.ABANDONED


_DELIVERY_ABANDONED_ADMIT_RULE = (
    "Admits the delivery's originating Task once the delivery has reached "
    "ABANDONED. DeliveryOriginTaskAudience already resolves that Task; every "
    "abandoned delivery of its own now reaches it, not only one carrying an "
    "interaction request."
)

_DELIVERY_FAILED_NO_TASK_REASON = (
    "communication.delivery_failed is retry-in-progress context, not a "
    "Task's problem yet: a retryable failure is followed by another attempt, "
    "and a terminal failure is followed by communication.delivery_abandoned, "
    "which is the Task's own Mailbox item for it. The Job-scope Glance/"
    "Dashboard opening summary remains this presentation's reader."
)

DELIVERY_FAILED_VISIBILITY = MessageVisibility(
    audience=NoRunAudience(reason=_DELIVERY_FAILED_NO_TASK_REASON),
    wake=WakeNever(),
)

DELIVERY_ABANDONED_VISIBILITY = MessageVisibility(
    audience=DeliveryOriginRunAudience(delivery_field="delivery_id"),
    wake=WakeAlways(),
    admit=MessageVisibilityCondition(
        predicate=_delivery_is_abandoned,
        rule=_DELIVERY_ABANDONED_ADMIT_RULE,
    ),
)


DELIVERY_SUCCEEDED_VISIBILITY = MessageVisibility(
    audience=DeliveryOriginRunAudience(delivery_field="delivery_id"),
    wake=WakeAlways(),
    admit=MessageVisibilityCondition(
        predicate=_send_delivery_succeeded,
        rule=(
            "Admits the delivery's originating Context once its email or IM "
            "delivery has reached SUCCEEDED, so an accepted send is reported to "
            "its sender as a failed one is. Dashboard deliveries, interaction "
            "requests and IM activation greetings are reported elsewhere."
        ),
    ),
)


__all__ = [
    "DELIVERY_ABANDONED_VISIBILITY",
    "DELIVERY_FAILED_VISIBILITY",
    "DELIVERY_SUCCEEDED_VISIBILITY",
    "UNCERTAIN_DELIVERY_NOTE",
    "VisibleDeliveryAbandoned",
    "VisibleDeliverySucceeded",
    "VisibleRefusedRecipient",
    "native_delivery_notice",
    "native_delivery_projection",
    "project_delivery_failure",
    "project_delivery_success",
]
