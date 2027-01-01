"""Durable Task inbox delivery phases shared across Perdura boundaries."""

from __future__ import annotations

from enum import StrEnum, unique

from pydantic import BaseModel, ConfigDict, Field


@unique
class RunInboxDeliveryPhase(StrEnum):
    """How far one Message has travelled into its owner Task's inbox.

    One vocabulary for every surface that names a delivery: the Job reducer that
    advances it, the channel view an Agent reads back, and the public Event
    activity view that reports whether a msg action reached its owner.
    """

    PENDING = "pending"
    RESERVED = "reserved"
    CONSUMED = "consumed"


class InputClaimKind(StrEnum):
    """Which consumer took one Inbox input, in the order they are asked."""

    # A coroutine awaiting it: a reply, a card answer or a delegated result.
    CODE = "code"
    # A subscription whose source is this Agent's messages.
    SUBSCRIPTION = "subscription"
    # The router passed it on to the Agent its reply chain names.
    ROUTED = "routed"
    # The admitted model request is the one consumer of its input.
    INFERENCE = "inference"
    # A Run recorded before native execution, which read it then.
    RUN = "run"


class InputClaim(BaseModel):
    """The one consumer that claimed an input, recorded with the claim.

    ``consumer_id`` is the awaiting Operation, the subscription, or the Agent
    the input was routed to, the admitted Inference identity, or the Run that
    read it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: InputClaimKind
    consumer_id: str = Field(min_length=1)


__all__ = ["InputClaim", "InputClaimKind", "RunInboxDeliveryPhase"]
