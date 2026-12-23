"""The identity lookups one communication state answers its readers from.

Every read model asks the same few questions of a Job's communication state --
the Message with this id, the response a request received, whether an Endpoint
is in a Channel, where a reader's cursor stands -- and each is a scan of a
history-sized tuple when asked of the model directly. A state value is
immutable, so each answer is indexed once per value (`DerivedIndex`) and every
later question of that value is a lookup. Each map is built the first time a
question of its kind is asked, and the index holds the state's tuples rather
than the state, so it dies with the value it describes.

The reducers keep asking the model itself: a command asks a handful of
questions of the state it changes, and building a history-sized map for each
new state would cost a command more than the scan does.
"""

from __future__ import annotations

from perdura.kernel.communication.models import (
    InteractionResponseContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import (
    ChannelReadCursor,
    CommunicationState,
    EndpointProjection,
    HeldMessages,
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
        "_channel_positions",
        "_complete",
        "_cursors",
        "_endpoints",
        "_endpoints_by_id",
        "_held",
        "_members",
        "_memberships",
        "_messages",
        "_positions",
        "_read_cursors",
        "_reply_counts",
        "_responses",
    )

    def __init__(self, state: CommunicationState) -> None:
        self._messages = state.messages
        self._held: HeldMessages | None = state.held
        self._complete = state.is_complete
        self._memberships = state.memberships
        self._cursors = state.channel_read_cursors
        self._endpoints = state.endpoints
        self._positions: dict[MessageId, int] | None = None
        self._responses: dict[MessageId, PostedCommunicationMessage] | None = None
        self._members: dict[ChannelId, frozenset[EndpointId]] | None = None
        self._read_cursors: (
            dict[tuple[ChannelId, EndpointId], ChannelReadCursor] | None
        ) = None
        self._endpoints_by_id: dict[EndpointId, EndpointProjection] | None = None
        self._reply_counts: dict[ChannelId, dict[MessageId, int]] = {}
        self._channel_positions: dict[ChannelId, tuple[int, ...]] | None = None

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
        if self._held is not None and message_id in self._held.stored:
            raise MessageNotLoaded(message_id)

    def position(self, message_id: MessageId) -> int | None:
        """The Message's index among the held Messages, or None when absent.

        Raises `MessageNotLoaded` for one a current view does not hold.
        """

        if self._positions is None:
            positions: dict[MessageId, int] = {}
            for index, message in enumerate(self._messages):
                positions.setdefault(message.message_id, index)
            self._positions = positions
        position = self._positions.get(message_id)
        if position is None:
            self._refuse_unheld(message_id)
        return position

    def channel_positions(self, channel_id: ChannelId) -> tuple[int, ...]:
        """The positions of one Channel's Messages, in the state's order."""

        if not self._complete:
            raise messages_not_loaded()
        if self._channel_positions is None:
            grouped: dict[ChannelId, list[int]] = {}
            for index, message in enumerate(self._messages):
                grouped.setdefault(message.channel_id, []).append(index)
            self._channel_positions = {
                channel: tuple(positions) for channel, positions in grouped.items()
            }
        return self._channel_positions.get(channel_id, ())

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
        if self._responses is None:
            responses: dict[MessageId, PostedCommunicationMessage] = {}
            for message in self._messages:
                if (
                    isinstance(message.content, InteractionResponseContent)
                    and message.reply_to is not None
                ):
                    responses.setdefault(message.reply_to, message)
            self._responses = responses
        return self._responses.get(request_message_id)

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
