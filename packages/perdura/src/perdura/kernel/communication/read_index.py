"""The identity lookups one communication state answers its readers from.

Every read model asks the same few questions of a Job's communication state --
the Message with this id, the response a request received, whether an Endpoint
is in a Channel, where a reader's cursor stands -- and each is a scan of a
history-sized tuple when asked of the model directly. A state value is
immutable, so each answer is indexed once per value (`DerivedIndex`) and every
later question of that value is a lookup. Each map is built the first time a
question of its kind is asked, and the index holds the state's tuples rather
than the state, so it dies with the value it describes.

The Message lookups by identity come from the state's own `MessageIndex`,
which a commit carries forward over the Messages it appends, so they cost a
commit nothing in the length of its history.
"""

from __future__ import annotations

from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.reducer import (
    ChannelReadCursor,
    CommunicationState,
    EndpointProjection,
    HeldMessages,
    MessageIndex,
    message_index,
)
from perdura.kernel.context.history_not_loaded import (
    MessageNotLoaded,
    messages_not_loaded,
)
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import ChannelId, EndpointId, MessageId


class CommunicationReadIndex:
    """Lookups over one `CommunicationState` value; the first match wins."""

    __slots__ = (
        "_complete",
        "_cursors",
        "_endpoints",
        "_endpoints_by_id",
        "_held",
        "_index",
        "_members",
        "_memberships",
        "_messages",
        "_read_cursors",
        "_reply_counts",
    )

    def __init__(self, state: CommunicationState) -> None:
        self._messages = state.messages
        self._held: HeldMessages | None = state.held
        self._complete = state.is_complete
        self._memberships = state.memberships
        self._cursors = state.channel_read_cursors
        self._endpoints = state.endpoints
        self._index: MessageIndex = message_index(state)
        self._members: dict[ChannelId, frozenset[EndpointId]] | None = None
        self._read_cursors: (
            dict[tuple[ChannelId, EndpointId], ChannelReadCursor] | None
        ) = None
        self._endpoints_by_id: dict[EndpointId, EndpointProjection] | None = None
        self._reply_counts: dict[ChannelId, dict[MessageId, int]] = {}

    @property
    def messages(self) -> tuple[PostedCommunicationMessage, ...]:
        """Every Message; a current view that holds only some refuses."""

        if not self._complete:
            raise messages_not_loaded()
        return self._messages

    @property
    def held_messages(self) -> tuple[PostedCommunicationMessage, ...]:
        """The Messages this value holds: all of them unless it is a current view."""

        return self._messages

    def _refuse_unheld(self, message_id: MessageId) -> None:
        if self._held is not None and self._held.may_store(message_id):
            raise MessageNotLoaded(message_id)

    def position(self, message_id: MessageId) -> int | None:
        """The Message's index among the held Messages, or None when absent.

        Raises `MessageNotLoaded` for one a current view does not hold.
        """

        position = self._index.position(message_id)
        if position is None:
            self._refuse_unheld(message_id)
        return position

    def channel_positions(self, channel_id: ChannelId) -> tuple[int, ...]:
        """The positions of one Channel's Messages, in the state's order."""

        if not self._complete:
            raise messages_not_loaded()
        return tuple(self._index.channel_positions_after(channel_id, -1, None))

    def message(self, message_id: MessageId) -> PostedCommunicationMessage | None:
        position = self.position(message_id)
        return None if position is None else self._messages[position]

    def response_for(
        self,
        request_message_id: MessageId,
    ) -> PostedCommunicationMessage | None:
        """The first interaction response whose `reply_to` names the request.

        A current view holds the response of every request it holds.
        """

        if self._held is not None and self.position(request_message_id) is None:
            return None
        position = self._index.response(request_message_id)
        return None if position is None else self._messages[position]

    def members(self, channel_id: ChannelId) -> frozenset[EndpointId]:
        if self._members is None:
            grouped: dict[ChannelId, set[EndpointId]] = {}
            for membership in self._memberships:
                grouped.setdefault(membership.channel_id, set()).add(
                    membership.endpoint_id
                )
            self._members = {
                channel: frozenset(endpoints) for channel, endpoints in grouped.items()
            }
        return self._members.get(channel_id, frozenset())

    def is_member(self, channel_id: ChannelId, endpoint_id: EndpointId) -> bool:
        return endpoint_id in self.members(channel_id)

    def read_cursor(
        self,
        channel_id: ChannelId,
        reader_endpoint_id: EndpointId,
    ) -> ChannelReadCursor | None:
        if self._read_cursors is None:
            cursors: dict[tuple[ChannelId, EndpointId], ChannelReadCursor] = {}
            for cursor in self._cursors:
                cursors.setdefault(
                    (cursor.channel_id, cursor.reader_endpoint_id), cursor
                )
            self._read_cursors = cursors
        return self._read_cursors.get((channel_id, reader_endpoint_id))

    def endpoint(self, endpoint_id: EndpointId) -> EndpointProjection | None:
        if self._endpoints_by_id is None:
            endpoints: dict[EndpointId, EndpointProjection] = {}
            for projection in self._endpoints:
                endpoints.setdefault(projection.endpoint.endpoint_id, projection)
            self._endpoints_by_id = endpoints
        return self._endpoints_by_id.get(endpoint_id)

    def held_reply_counts(self, channel_id: ChannelId) -> dict[MessageId, int] | None:
        """A Channel's reply counts, when this value has already derived them."""

        return self._reply_counts.get(channel_id)

    def hold_reply_counts(
        self,
        channel_id: ChannelId,
        counts: dict[MessageId, int],
    ) -> dict[MessageId, int]:
        self._reply_counts[channel_id] = counts
        return counts


_INDEXES: DerivedIndex[CommunicationState, CommunicationReadIndex] = DerivedIndex()


def communication_index(state: CommunicationState) -> CommunicationReadIndex:
    """The read index of this communication state value."""

    return _INDEXES.of(state, lambda: CommunicationReadIndex(state))


__all__ = ["CommunicationReadIndex", "communication_index"]
