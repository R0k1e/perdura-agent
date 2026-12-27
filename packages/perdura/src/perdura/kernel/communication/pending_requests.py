"""Which cards wait for the person, asked of the rows by whoever shows them.

A card is posted into one Context and may ask for another: the first says that
the person sees it and nobody answered, the second whether its call still waits.
"""

from __future__ import annotations

from typing import NamedTuple

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.card_queries import approval_still_applies
from perdura.kernel.communication.channel_rows import endpoint_row, is_member
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.reads import ContextRows, StandingQuestion
from perdura.kernel.context.rows import ENDPOINT, MESSAGE, context_of
from perdura.kernel.messaging.rows import RowReader, RowSet
from perdura.primitive.identities import EndpointId, MessageId

_DASHBOARD = "dashboard"


def responsible_endpoint(rows: RowReader) -> ContextEndpointDescriptor:
    """The endpoint that answers for this Context and the ones it creates."""

    endpoint_id = context_of(rows).responsible_endpoint_id
    if endpoint_id is None:
        raise ValueError("The Context has no responsible endpoint")
    descriptor = endpoint_row(rows, endpoint_id).endpoint.descriptor
    if not isinstance(descriptor, ContextEndpointDescriptor):
        raise ValueError("The responsible endpoint is not a Context endpoint")
    return descriptor


def dashboard_endpoints(rows: RowReader) -> frozenset[EndpointId]:
    """The endpoints the person reads this Context through in the Dashboard."""

    context_id = context_of(rows).context_id
    return frozenset(
        held.endpoint.endpoint_id
        for held in rows.all(ENDPOINT)
        if isinstance(descriptor := held.endpoint.descriptor, ImEndpointDescriptor)
        and descriptor.platform == _DASHBOARD
        and descriptor.owner_context_id == context_id
    )


def unanswered_requests(rows: RowReader) -> tuple[PostedCommunicationMessage, ...]:
    """The cards here that wait for the person, whoever sees them, oldest first."""

    cards = rows.where(MESSAGE, "request", "1")
    rows.read_ahead(
        RowSet(
            lookups=tuple((MESSAGE, "reply_to", str(card.message_id)) for card in cards)
        )
    )
    return tuple(
        posted
        for posted in cards
        if isinstance(content := posted.content, InteractionRequestContent)
        # A card that waits for nobody only explains a refusal.
        and not (
            isinstance(content.request, ApprovalRequest)
            and not content.request.waits_for_decision
        )
        and response_to(rows, posted.message_id) is None
    )


def open_requests(rows: RowReader) -> tuple[PostedCommunicationMessage, ...]:
    """The cards the person sees here and has not answered, oldest first."""

    readers = dashboard_endpoints(rows)
    return tuple(
        posted
        for posted in unanswered_requests(rows)
        if any(is_member(rows, posted.channel_id, reader) for reader in readers)
    )


class ShownRequests(NamedTuple):
    cards: tuple[PostedCommunicationMessage, ...]
    # Those that ask for this Context itself and that an answer still reaches.
    answerable: frozenset[MessageId]


@StandingQuestion
def shown_requests(rows: ContextRows) -> ShownRequests:
    cards = open_requests(rows)
    return ShownRequests(cards, answerable(rows, cards))


def answerable(
    rows: RowReader, cards: tuple[PostedCommunicationMessage, ...]
) -> frozenset[MessageId]:
    """Which of these cards, all asked for this Context, an answer still reaches."""

    context = context_of(rows)
    if context.lifecycle is not ContextLifecycle.OPEN:
        return frozenset()
    return frozenset(
        card.message_id
        for card in cards
        if isinstance(content := card.content, InteractionRequestContent)
        and content.context_id == context.context_id
        and approval_still_applies(rows, context, content, card.message_id)
    )


__all__ = [
    "ShownRequests",
    "answerable",
    "dashboard_endpoints",
    "open_requests",
    "responsible_endpoint",
    "shown_requests",
    "unanswered_requests",
]
