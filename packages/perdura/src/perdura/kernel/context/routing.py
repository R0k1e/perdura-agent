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
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.events import (
    MessageEventValue,
    SubscriptionId,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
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


__all__ = [
    "CLAIM_MESSAGE_FOR_SUBSCRIPTION",
    "INPUT_ROUTED",
    "ROUTE_INPUT",
    "ClaimMessageForSubscription",
    "DeliveryBasis",
    "DeliveryRouting",
    "InputRouted",
    "RouteInput",
]
