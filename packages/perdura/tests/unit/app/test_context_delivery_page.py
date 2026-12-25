"""Deliveries: what Agents sent the reader, merged across Contexts and paged by key."""

from __future__ import annotations

from functools import partial

import pytest
from helpers.communication_state import complete_communication, with_messages
from helpers.history_rows import HeldRows
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_delivery_page import (
    DeliverySource,
    delivery_excerpts,
    delivery_page,
)
from perdura.contracts.dashboard.deliveries import DashboardDeliveryPage
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelReadCursor,
    EndpointProjection,
)
from perdura.kernel.communication.deliveries import (
    DELIVERY_ENTRY_BOUND,
    delivered_messages,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
)

_READER = im_session_endpoint_id("dashboard", "operator", "current")


def _endpoints(context_id: ContextId) -> tuple[EndpointProjection, ...]:
    agent = CommunicationEndpoint(
        endpoint_id=context_endpoint_id(context_id),
        descriptor=ContextEndpointDescriptor(
            kind=EndpointKind.CONTEXT,
            context_id=context_id,
            display_name=str(context_id),
            role="Research",
            driver=LlmDriverSpec(description="Test Agent"),
        ),
    )
    person = CommunicationEndpoint(
        endpoint_id=_READER,
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform="dashboard",
            connection="operator",
            session="current",
            name="Operator",
            owner_context_id=context_id,
            profile_id=None,
            profile_owner=None,
        ),
    )
    return tuple(
        EndpointProjection(endpoint=endpoint, registered_at=OccurredAt(0))
        for endpoint in (agent, person)
    )


def _message(
    context_id: ContextId, index: int, at: float, *, from_person: bool = False
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(f"{context_id}-{index}"),
        channel_id=ChannelId(f"{context_id}-channel"),
        sender_endpoint_id=_READER if from_person else context_endpoint_id(context_id),
        content=TextMessageContent(
            kind=MessageContentKind.TEXT, text=f"{context_id} says {index}"
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(at),
        origin=None,
    )


def _state(
    context_id: str,
    times: tuple[float, ...],
    *,
    read_through: int | None = None,
    person_at: tuple[int, ...] = (),
) -> ContextState:
    """A Context whose Agent posts at `times`; the person posts at the indexes `person_at`."""

    identity = ContextId(context_id)
    channel = ChannelId(f"{context_id}-channel")
    messages = tuple(
        _message(identity, index, at, from_person=index in person_at)
        for index, at in enumerate(times)
    )
    cursors = (
        ()
        if read_through is None
        else (
            ChannelReadCursor(
                channel_id=channel,
                reader_endpoint_id=_READER,
                through_message_id=messages[read_through].message_id,
                through_index=read_through,
            ),
        )
    )
    return ContextState(
        record=ContextRecord(
            context_id=identity,
            parent_context_id=ContextId("personal"),
            layer=AgentRole.WORKSPACE,
            title=context_id,
            instructions="Deliver",
            opened_message_id=MessageId(f"{context_id}-opened"),
        ),
        communication=complete_communication(
            endpoints=_endpoints(identity),
            memberships=(
                ChannelMembership(channel_id=channel, endpoint_id=_READER),
                ChannelMembership(
                    channel_id=channel, endpoint_id=context_endpoint_id(identity)
                ),
            ),
            messages=messages,
            channel_read_cursors=cursors,
        ),
    )


type _Sources = tuple[tuple[DeliverySource, HeldRows], ...]


def _sources(*states: ContextState) -> _Sources:
    held = {state.record.context_id: HeldRows.of(state) for state in states}
    return tuple(
        (DeliverySource(context_id, rows.ask(delivered_messages)), rows)
        for context_id, rows in held.items()
    )


def _page(
    sources: _Sources,
    *,
    since: float | None = None,
    until: float | None = None,
    limit: int = 50,
    cursor: str | None = None,
    unreadable: bool = False,
) -> DashboardDeliveryPage:
    page = delivery_page(
        tuple(source for source, _ in sources),
        since=since,
        until=until,
        limit=limit,
        cursor=cursor,
    )
    rows = {source.context_id: held for source, held in sources}
    return page.view(
        {
            (owner, entry.message_id): text
            for _, owner, entry in page.entries
            for text in rows[owner]
            .ask(partial(delivery_excerpts, identities=(entry.message_id,)))
            .values()
        },
        unreadable=unreadable,
        observed_at=OccurredAt(1000),
    )


def _order(page: DashboardDeliveryPage) -> list[tuple[str, bool]]:
    return [(str(item.message_id), item.unread) for item in page.items]


def test_the_persons_own_posts_are_not_deliveries_and_the_cursor_decides_unread() -> (
    None
):
    state = _state("work", (1, 2, 3, 4), read_through=1, person_at=(2,))
    delivered = HeldRows.of(state).ask(delivered_messages)
    assert [str(entry.message_id) for entry in delivered.unread] == ["work-3"]
    assert [str(entry.message_id) for entry in delivered.read] == ["work-0", "work-1"]
    assert not delivered.truncated


def test_another_agents_message_in_the_conversation_is_not_a_delivery() -> None:
    state = _state("work", (1, 2))
    other = ContextId("parent")
    foreign = _message(other, 0, 3).model_copy(
        update={
            "message_id": MessageId("instruction"),
            "channel_id": ChannelId("work-channel"),
        }
    )
    state = state.model_copy(
        update={
            "communication": with_messages(
                state.communication.model_copy(
                    update={
                        "endpoints": (
                            *state.communication.endpoints,
                            *_endpoints(other)[:1],
                        )
                    }
                ),
                (foreign, *state.communication.all_messages()),
            )
        }
    )
    delivered = HeldRows.of(state).ask(delivered_messages)
    assert [str(entry.message_id) for entry in delivered.unread] == ["work-0", "work-1"]


def test_unread_comes_first_then_read_newest_first_across_contexts() -> None:
    sources = _sources(
        _state("a", (10, 30), read_through=1),
        _state("b", (20, 40), read_through=0),
        _state("c", (5,)),
    )
    page = _page(sources)
    assert _order(page) == [
        ("b-1", True),
        ("c-0", True),
        ("a-1", False),
        ("b-0", False),
        ("a-0", False),
    ]
    assert (page.unread_count, page.period_count) == (2, 5)
    assert page.next_cursor is None and not page.incomplete


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a_page_continues_where_the_last_stopped_without_repeating(limit: int) -> None:
    sources = _sources(
        _state("a", (10, 30, 30), read_through=2),
        _state("b", (30, 40), read_through=0),
        _state("c", (5, 30)),
    )
    whole = _order(_page(sources))
    walked: list[tuple[str, bool]] = []
    cursor: str | None = None
    while True:
        step = _page(sources, limit=limit, cursor=cursor)
        walked.extend(_order(step))
        cursor = step.next_cursor
        if cursor is None:
            break
    assert walked == whole
    assert len({key for key, _ in walked}) == len(walked) == 7


def test_the_period_bounds_read_deliveries_and_the_count_but_not_unread_ones() -> None:
    sources = _sources(
        _state("a", (10, 20, 30), read_through=2),
        _state("b", (15, 25)),
    )
    inside = _page(sources, since=15, until=30)
    # Unread messages are current attention; the bound applies to the read ones.
    assert _order(inside) == [("b-1", True), ("b-0", True), ("a-1", False)]
    assert (inside.unread_count, inside.period_count) == (2, 3)
    empty = _page(sources, since=100, until=200)
    assert [item.unread for item in empty.items] == [True, True]
    assert empty.period_count == 0 and empty.unread_count == 2


def test_a_context_with_more_than_the_bound_states_the_answer_is_not_complete() -> None:
    many = _state(
        "many", tuple(float(index) for index in range(DELIVERY_ENTRY_BOUND + 5))
    )
    sources = _sources(many)
    assert sources[0][0].deliveries.truncated
    assert len(sources[0][0].deliveries.unread) == DELIVERY_ENTRY_BOUND
    assert _page(sources).incomplete
    # A period that starts after the oldest examined message loses nothing.
    assert not _page(sources, since=float(DELIVERY_ENTRY_BOUND)).incomplete
    assert _page(
        sources, since=float(DELIVERY_ENTRY_BOUND), limit=1, unreadable=True
    ).incomplete


def test_a_cursor_that_is_not_one_is_refused() -> None:
    with pytest.raises(ValueError, match="cursor"):
        _page(_sources(_state("a", (1,))), cursor="not-a-cursor")
