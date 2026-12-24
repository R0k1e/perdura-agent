"""Routing between Agents: which Agent one message goes to, and on what basis.

The Runtime decides it deterministically, with no model and no Agent code, in
a fixed order: an explicit target, then the reply chain back to a delegation
anchor, then Personal. A routed message is claimed in Personal's Inbox by the
router (``context.input_routed``), so it does not wake Personal, and arrives
in the target as a ``context.message_received`` that states the same basis.
A route that cannot be followed is recorded with its reason and leaves the
input to Personal; it never silently picks another target.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.events import (
    EventSubscriptionStatus,
    MessageEventSource,
    MessageEventValue,
    SubscriptionId,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

ROUTE_INPUT = CommandName("context.route_input")
INPUT_ROUTED = parse_message_name("context.input_routed")

ROUTE_REFUSAL_CHARS = 400


class DeliveryBasis(StrEnum):
    """Why a message reached the Agent it reached."""

    # The receiving Agent is a member of the message's own channel.
    CHANNEL = "channel"
    # The message's reply chain reached a delegation this Agent owns.
    REPLY_CHAIN = "reply_chain"


class DeliveryRouting(BaseModel):
    """Source, target and basis of one delivery between Agents.

    ``delegation_id`` and ``reply_to`` are set for a reply-chain delivery:
    the delegation the chain reached and the receiver's own message the
    delivered copy answers.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_context_id: ContextId
    source_message_id: MessageId
    target_context_id: ContextId
    basis: DeliveryBasis
    delegation_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    reply_to: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class InputRouted(BaseModel):
    """The router's decision for one input of this Agent.

    Without ``refused`` the input was passed to ``target_context_id`` and is
    claimed; with it, the route failed for that reason and the input stays
    this Agent's own.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_message_id: MessageId
    target_context_id: ContextId
    basis: DeliveryBasis
    delegation_id: MessageId | None = None
    refused: str | None = Field(
        default=None,
        max_length=ROUTE_REFUSAL_CHARS,
        exclude_if=lambda value: value is None,
    )


class RouteInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    routed: InputRouted
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _state(state: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="routing.state"
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=RouteInput, location="routing.route"
    )
    context = _state(state)
    pending = next(
        (
            item
            # A settled input was taken: only a live one can be pending.
            for item in context.inbox.entries
            if item.source_message_id == command.routed.input_message_id
        ),
        None,
    )
    # The claim is decided here, against the state it commits on.
    if pending is None or not pending.unowned:
        raise ContextCommandRefused("The input has already been taken")
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=INPUT_ROUTED,
                source=command.source,
                at=command.occurred_at,
            ),
            data=command.routed,
        ),
    )


def _retained(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def routing_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=ROUTE_INPUT,
            actor_scope=ActorScope.CONTEXT,
            input_model=RouteInput,
            fingerprint_projector=default_fingerprint_projector(RouteInput),
            authorizer=lambda data, state: isinstance(data, RouteInput)
            and isinstance(state, ContextState),
            decision=_decide,
            emitted_message_names=(INPUT_ROUTED,),
        ),
    )


def routing_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=INPUT_ROUTED,
            scope=MessageScope.CONTEXT,
            payload=InputRouted,
            schema_version=SchemaVersion(1),
            reducer=_retained,
        ),
    )


CLAIM_MESSAGE_FOR_SUBSCRIPTION = CommandName("events.claim_message")


class ClaimMessageForSubscription(BaseModel):
    """A message-source subscription takes one received message.

    The claim is decided against the state it commits on: the input is still
    unassigned and unclaimed, and the subscription is active and matches.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    input_message_id: MessageId
    value: MessageEventValue
    event_message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _decide_claim(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data, model_type=ClaimMessageForSubscription, location="routing.claim"
    )
    context = _state(state)
    pending = next(
        (
            item
            # A settled input was taken: only a live one can be pending.
            for item in context.inbox.entries
            if item.message_id == command.input_message_id
        ),
        None,
    )
    if pending is None or not pending.unowned:
        raise ContextCommandRefused("The input has already been taken")
    record = context.events.require(command.subscription_id)
    source = record.subscription.source
    value = command.value
    if (
        record.status is not EventSubscriptionStatus.ACTIVE
        or not isinstance(source, MessageEventSource)
        or not source.matches(
            channel=value.channel, sender=value.sender, reply_to=value.reply_to
        )
    ):
        raise ContextCommandRefused("The subscription does not take this message")
    return (
        Message(
            meta=MessageMeta(
                id=command.event_message_id,
                name=EVENT_FIRED,
                source=command.source,
                at=command.occurred_at,
                caused_by=command.input_message_id,
            ),
            data=EventFired(
                subscription_id=command.subscription_id,
                source=value,
                action=record.subscription.action,
                claimed_input=command.input_message_id,
            ),
        ),
    )


def subscription_claim_command_definitions() -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=CLAIM_MESSAGE_FOR_SUBSCRIPTION,
            actor_scope=ActorScope.CONTEXT,
            input_model=ClaimMessageForSubscription,
            fingerprint_projector=default_fingerprint_projector(
                ClaimMessageForSubscription
            ),
            authorizer=lambda data, state: isinstance(data, ClaimMessageForSubscription)
            and isinstance(state, ContextState),
            decision=_decide_claim,
            emitted_message_names=(EVENT_FIRED,),
        ),
    )


__all__ = [
    "CLAIM_MESSAGE_FOR_SUBSCRIPTION",
    "INPUT_ROUTED",
    "ROUTE_INPUT",
    "ClaimMessageForSubscription",
    "DeliveryBasis",
    "DeliveryRouting",
    "InputRouted",
    "RouteInput",
    "routing_command_definitions",
    "routing_message_definitions",
    "subscription_claim_command_definitions",
]
