"""Pure state reducer and derived communication views."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Self
from weakref import WeakValueDictionary

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    EndpointAuthorityBinding,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    CHANNEL_RENAMED,
    DELIVERY_REQUESTED,
    ENDPOINT_REGISTERED,
    ENDPOINT_REMOVED,
    MEMBER_ADDED,
    MEMBER_REMOVED,
    READ_CURSOR_ADVANCED,
    ChannelClosed,
    ChannelCreated,
    ChannelRenamed,
    EndpointRegistered,
    EndpointRemoved,
    MemberAdded,
    MemberRemoved,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
    resolve_endpoint_authority,
)
from perdura.kernel.context.history_not_loaded import (
    MessageNotLoaded,
    messages_not_loaded,
)
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    StepId,
)
from perdura.primitive.identity_span import identical_prefix_length
from pydantic import BaseModel, ConfigDict


class CommunicationTransitionError(CommandRefusal, ValueError):
    """A communication Message violates state-transition invariants."""


class ChannelProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    definition: ChannelDefinition
    created_at: OccurredAt
    is_open: bool = True


class EndpointProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint: CommunicationEndpoint
    registered_at: OccurredAt


class ChannelMembership(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId


class ChannelReadCursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    reader_endpoint_id: EndpointId
    through_message_id: MessageId
    # The order of the Message the cursor stands on: see `message_order`.
    through_index: int


class HeldMessages(BaseModel):
    """How a current view holds only some of a Context's Messages.

    Every Message has an order: the place it was posted at among all the
    Context's Messages, which is also its stored ordinal. Messages are never
    removed, so the order of a Message never changes.

    The view does not know the identities of the Messages it does not hold:
    whether one is stored is asked of the store by id, and an identity found
    absent is remembered in `absent`. A Message posted into the view is held
    until the owner selects its view again.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The order of each held Message, parallel to `CommunicationState.messages`.
    orders: tuple[int, ...]
    # How many Messages the Context holds, held here or not.
    count: int
    # Those read by id after the view was selected; not part of the selection.
    read: frozenset[MessageId] = frozenset()
    # Identities read by id that the Context does not have.
    absent: frozenset[MessageId] = frozenset()
    # Those held with every reply to them, whose reply count the view knows.
    counted: frozenset[MessageId] = frozenset()
    # The (Context, Step) origins of every Message, held or not; None when the
    # view was not given them, so a read of them refuses.
    posting_steps: frozenset[tuple[ContextId, StepId]] | None = None
    # How many Messages were posted into the view since it was selected.
    posted: int = 0

    def may_store(self, message_id: MessageId) -> bool:
        """Whether an identity the view does not hold may still be stored.

        A view that holds every Message knows the rest are not.
        """

        return len(self.orders) < self.count and message_id not in self.absent


class CommunicationState(BaseModel):
    """The communication slice owned by one Context.

    The complete state holds every Message, each at its order. A current view
    sets `held` and holds only the Messages its selection names; a read of one
    it does not hold refuses with `MessageNotLoaded`, and a walk over all of
    them, `all_messages()`, refuses with `ContextHistoryNotLoaded`. A Message
    is posted into either (`with_posted`).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoints: tuple[EndpointProjection, ...] = ()
    channels: tuple[ChannelProjection, ...] = ()
    memberships: tuple[ChannelMembership, ...] = ()
    messages: tuple[PostedCommunicationMessage, ...] = ()
    channel_read_cursors: tuple[ChannelReadCursor, ...] = ()
    held: HeldMessages | None = None

    def model_copy(
        self, *, update: Mapping[str, object] | None = None, deep: bool = False
    ) -> Self:
        copied = super().model_copy(update=update, deep=deep)
        if not deep:
            _carry_message_index(self, copied)
        return copied

    def held_channel_messages_after(
        self, channel_id: ChannelId, order: int
    ) -> tuple[tuple[int, PostedCommunicationMessage], ...]:
        """The held Messages of one Channel after an order, with their orders.

        A complete state holds them all. A current view holds those a reader
        with a cursor at `order` has not read (`held_messages`), and every
        Message posted since; a caller that needs any other one reads the
        complete state.
        """

        positions = message_index(self).channel_positions_after(
            channel_id, order, None if self.held is None else self.held.orders
        )
        return tuple(
            (self.order_at(position), self.messages[position]) for position in positions
        )

    def reply_count(self, message_id: MessageId) -> int:
        """How many Messages reply to one Message, read from the index.

        A current view knows it for the Messages it holds with all their
        replies (`HeldMessages.counted`) and refuses the others.
        """

        if not self.is_complete and (
            self.held is None or message_id not in self.held.counted
        ):
            raise MessageNotLoaded(message_id)
        return message_index(self).reply_count(message_id)

    def interaction_requests(self) -> tuple[PostedCommunicationMessage, ...]:
        """Every interaction request this state holds, in order.

        A current view holds every open request and every approval card of
        the current permission goal epoch with its answer, which is all an
        admission asks of the cards.
        """

        return tuple(
            self.messages[position]
            for position in message_index(self).request_positions()
        )

    def open_requests(self) -> tuple[PostedCommunicationMessage, ...]:
        """Every interaction request no response answers yet, in order.

        A current view holds them all, and the response of each request it
        holds, so it answers as the complete state does.
        """

        return tuple(
            self.messages[position] for position in message_index(self).open_requests()
        )

    def replies_to(
        self, message_id: MessageId
    ) -> tuple[PostedCommunicationMessage, ...]:
        """Every reply to one Message, in order; a partial view refuses.

        A complete state answers from its index, reading only the replies.
        """

        if not self.is_complete:
            raise messages_not_loaded()
        return tuple(
            self.messages[position]
            for position in message_index(self).replies(message_id)
        )

    @property
    def is_complete(self) -> bool:
        """Whether this value holds every Message: a current view may too."""

        return self.held is None or len(self.held.orders) == self.held.count

    def all_messages(self) -> tuple[PostedCommunicationMessage, ...]:
        """Every Message in order; a current view that holds only some refuses."""

        if not self.is_complete:
            raise messages_not_loaded()
        return self.messages

    def latest_message(self) -> PostedCommunicationMessage | None:
        """The newest Message; a current view holds each Channel's newest ones."""

        return self.messages[-1] if self.messages else None

    @property
    def message_count(self) -> int:
        """How many Messages the Context holds, held here or not."""

        return len(self.messages) if self.held is None else self.held.count

    def order_at(self, index: int) -> int:
        """The order of the held Message at `index` of `messages`."""

        return index if self.held is None else self.held.orders[index]

    def message_order(self, message_id: MessageId) -> int:
        """The order of one held Message."""

        position = message_index(self).position(message_id)
        if position is None:
            self._refuse_unheld(message_id)
            raise CommunicationTransitionError(
                "CommunicationState.message_order: Message does not exist; "
                f"message_id={message_id!r}"
            )
        return self.order_at(position)

    def find_message(self, message_id: MessageId) -> PostedCommunicationMessage | None:
        """One Message by identity, None when the Context has none.

        Raises `MessageNotLoaded` for one a current view does not hold.
        """

        position = message_index(self).position(message_id)
        if position is None:
            self._refuse_unheld(message_id)
            return None
        return self.messages[position]

    def holds_message(self, message_id: MessageId) -> bool:
        """Whether this value holds the Message, never refusing."""

        return message_index(self).position(message_id) is not None

    def stores_message(self, message_id: MessageId) -> bool:
        """Whether the Context has this Message, held here or not.

        Raises `MessageNotLoaded` for one a current view neither holds nor
        found absent: the store answers it (`ContextActor.read_message`).
        """

        if message_index(self).position(message_id) is not None:
            return True
        self._refuse_unheld(message_id)
        return False

    def posting_steps(self) -> frozenset[tuple[ContextId, StepId]]:
        """The (Context, Step) origins of every Message, held here or not."""

        if self.held is None:
            return frozenset(message_index(self).posting_steps())
        if self.held.posting_steps is None:
            raise messages_not_loaded()
        return self.held.posting_steps

    def _refuse_unheld(self, message_id: MessageId) -> None:
        if self.held is not None and self.held.may_store(message_id):
            raise MessageNotLoaded(message_id)

    def with_read_message(
        self, message: PostedCommunicationMessage, order: int
    ) -> CommunicationState:
        """This view, also holding one Message read by id; what was read stays read."""

        held = self.held
        if held is None or self.holds_message(message.message_id):
            return self
        if not held.may_store(message.message_id) or not 0 <= order < held.count:
            raise CommunicationTransitionError(
                "CommunicationState.with_read_message: the Context has no such "
                f"Message; message_id={message.message_id!r}"
            )
        place = bisect_left(held.orders, order)
        return self.model_copy(
            update={
                "messages": (
                    *self.messages[:place],
                    message,
                    *self.messages[place:],
                ),
                "held": held.model_copy(
                    update={
                        "orders": (*held.orders[:place], order, *held.orders[place:]),
                        "read": held.read | {message.message_id},
                    }
                ),
            }
        )

    def with_absent_message(self, message_id: MessageId) -> CommunicationState:
        """This view, knowing the Context has no Message of this identity."""

        held = self.held
        if held is None or not held.may_store(message_id):
            return self
        if self.holds_message(message_id):
            raise CommunicationTransitionError(
                "CommunicationState.with_absent_message: the view holds it; "
                f"message_id={message_id!r}"
            )
        return self.model_copy(
            update={
                "held": held.model_copy(update={"absent": held.absent | {message_id}})
            }
        )

    def with_posted(self, posted: PostedCommunicationMessage) -> CommunicationState:
        """This slice with one more Message, at the next order.

        A current view holds what is posted into it until its next selection.
        """

        held = self.held
        if held is None:
            return self.model_copy(update={"messages": (*self.messages, posted)})
        origin = posted.origin
        return self.model_copy(
            update={
                "messages": (*self.messages, posted),
                "held": held.model_copy(
                    update={
                        "orders": (*held.orders, held.count),
                        "count": held.count + 1,
                        "absent": held.absent - {posted.message_id},
                        "posted": held.posted + 1,
                        "posting_steps": held.posting_steps
                        if held.posting_steps is None or origin is None
                        else held.posting_steps | {(origin.context_id, origin.step_id)},
                    }
                ),
            }
        )

    def without_read_messages(self) -> CommunicationState:
        """This view as it was selected, without what was read by id since."""

        held = self.held
        if held is None or not (held.read or held.absent):
            return self
        if not held.read:
            return self.model_copy(
                update={"held": held.model_copy(update={"absent": frozenset()})}
            )
        kept = tuple(
            index
            for index, message in enumerate(self.messages)
            if message.message_id not in held.read
        )
        return self.model_copy(
            update={
                "messages": tuple(self.messages[index] for index in kept),
                "held": held.model_copy(
                    update={
                        "orders": tuple(held.orders[index] for index in kept),
                        "read": frozenset(),
                        "absent": frozenset(),
                    }
                ),
            }
        )

    def endpoint(self, endpoint_id: EndpointId) -> EndpointProjection:
        endpoint = next(
            (
                item
                for item in self.endpoints
                if item.endpoint.endpoint_id == endpoint_id
            ),
            None,
        )
        if endpoint is None:
            raise CommunicationTransitionError(
                "CommunicationState.endpoint: endpoint does not exist; "
                f"endpoint_id={endpoint_id!r} endpoint_count={len(self.endpoints)}"
            )
        return endpoint

    def endpoint_authority_bindings(self) -> tuple[EndpointAuthorityBinding, ...]:
        """Every registered endpoint's resolved authority, the sole input
        `AgentViewContext.endpoint_authorities` needs
        (MESSAGE-AUTHORITY-003)."""

        return tuple(
            EndpointAuthorityBinding(
                endpoint_id=projection.endpoint.endpoint_id,
                authority=resolve_endpoint_authority(projection.endpoint.descriptor),
                context_id=projection.endpoint.descriptor.context_id
                if isinstance(projection.endpoint.descriptor, ContextEndpointDescriptor)
                else None,
            )
            for projection in self.endpoints
        )

    def channel(self, channel_id: ChannelId) -> ChannelProjection:
        channel = next(
            (
                item
                for item in self.channels
                if item.definition.channel_id == channel_id
            ),
            None,
        )
        if channel is None:
            raise CommunicationTransitionError(
                "CommunicationState.channel: channel does not exist; "
                f"channel_id={channel_id!r} channel_count={len(self.channels)}"
            )
        return channel

    def is_member(self, channel_id: ChannelId, endpoint_id: EndpointId) -> bool:
        return any(
            membership.channel_id == channel_id
            and membership.endpoint_id == endpoint_id
            for membership in self.memberships
        )

    def channel_read_cursor(
        self,
        channel_id: ChannelId,
        reader_endpoint_id: EndpointId,
    ) -> ChannelReadCursor | None:
        return next(
            (
                item
                for item in self.channel_read_cursors
                if item.channel_id == channel_id
                and item.reader_endpoint_id == reader_endpoint_id
            ),
            None,
        )

    def posted_message(self, message_id: MessageId) -> PostedCommunicationMessage:
        posted = self.find_message(message_id)
        if posted is None:
            raise CommunicationTransitionError(
                "CommunicationState.posted_message: reply parent or cursor target "
                f"does not exist; message_id={message_id!r}"
            )
        return posted

    def interaction_response_for(
        self,
        request_message_id: MessageId,
    ) -> PostedCommunicationMessage | None:
        """The response to one request.

        A current view holds the response of every request it holds, so only
        a request it does not hold refuses.
        """

        if self.held is not None and not self.holds_message(request_message_id):
            self._refuse_unheld(request_message_id)
        position = message_index(self).response(request_message_id)
        return None if position is None else self.messages[position]


class _MessageLedger:
    """The index of one append-only Message list.

    Messages are only ever appended, so every value that holds a prefix of
    the newest list (`tip`) shares one ledger and reads it through its own
    length (`MessageIndex`). A commit that appends to the tip adds only its
    own Messages, so it costs nothing in the length of the history.
    """

    __slots__ = (
        "__weakref__",
        "channel_positions",
        "positions",
        "posting_steps",
        "replies",
        "requests",
        "responses",
        "tip",
        "unanswered",
    )

    def __init__(self) -> None:
        self.tip: tuple[PostedCommunicationMessage, ...] = ()
        # The place of each Message, its first by identity.
        self.positions: dict[MessageId, int] = {}
        # The places of the replies to each Message, in order.
        self.replies: dict[MessageId, list[int]] = {}
        # The place of the first interaction response to each request.
        self.responses: dict[MessageId, int] = {}
        # The first place a Message of each (Context, Step) origin was posted.
        self.posting_steps: dict[tuple[ContextId, StepId], int] = {}
        # The places of each Channel's Messages, in order.
        self.channel_positions: dict[ChannelId, list[int]] = {}
        # The place of every interaction request, answered or not.
        self.requests: dict[MessageId, int] = {}
        # The requests of the tip no response answers yet.
        self.unanswered: dict[MessageId, int] = {}

    def absorb(self, messages: tuple[PostedCommunicationMessage, ...]) -> None:
        """Index `messages` past the tip; it must hold the tip as its prefix.

        The caller then makes `messages` the tip.
        """

        for position in range(len(self.tip), len(messages)):
            message = messages[position]
            self.positions.setdefault(message.message_id, position)
            if message.reply_to is not None:
                self.replies.setdefault(message.reply_to, []).append(position)
                if isinstance(message.content, InteractionResponseContent):
                    self.responses.setdefault(message.reply_to, position)
                    self.unanswered.pop(message.reply_to, None)
            if isinstance(message.content, InteractionRequestContent):
                self.requests.setdefault(message.message_id, position)
                if message.message_id not in self.responses:
                    self.unanswered.setdefault(message.message_id, position)
            if message.origin is not None:
                self.posting_steps.setdefault(
                    (message.origin.context_id, message.origin.step_id), position
                )
            self.channel_positions.setdefault(message.channel_id, []).append(position)


@dataclass(frozen=True, slots=True, eq=False)
class MessageIndex:
    """What readers ask of a communication slice's Messages, by key.

    It reads the shared ledger of its list up to its own length: a place at
    or past `length` belongs to a later value. A value derived by appending
    Messages carries it forward (`CommunicationState.model_copy`), so a
    commit reads only the Messages it adds, never the whole list.
    """

    ledger: _MessageLedger
    length: int

    def position(self, message_id: MessageId) -> int | None:
        """The place of one Message, None when this list has none."""

        position = self.ledger.positions.get(message_id)
        return None if position is None or position >= self.length else position

    def replies(self, message_id: MessageId) -> Sequence[int]:
        """The places of the replies to one Message, in order."""

        places = self.ledger.replies.get(message_id, ())
        return places[: bisect_left(places, self.length)]

    def reply_count(self, message_id: MessageId) -> int:
        return bisect_left(self.ledger.replies.get(message_id, ()), self.length)

    def response(self, request_message_id: MessageId) -> int | None:
        """The place of the first interaction response to one request."""

        position = self.ledger.responses.get(request_message_id)
        return None if position is None or position >= self.length else position

    def posting_steps(self) -> Iterator[tuple[ContextId, StepId]]:
        """The (Context, Step) origins of these Messages."""

        return (
            origin
            for origin, position in self.ledger.posting_steps.items()
            if position < self.length
        )

    def channel_positions_after(
        self, channel_id: ChannelId, order: int, orders: Sequence[int] | None
    ) -> Sequence[int]:
        """The places of one Channel's Messages whose order is past `order`."""

        places = self.ledger.channel_positions.get(channel_id, ())
        stop = bisect_left(places, self.length)
        if orders is None:
            start = bisect_right(places, order, hi=stop)
        else:
            start = bisect_right(places, order, hi=stop, key=orders.__getitem__)
        return places[start:stop]

    def request_positions(self) -> list[int]:
        """The places of every interaction request, in order."""

        return sorted(
            position
            for position in self.ledger.requests.values()
            if position < self.length
        )

    def open_requests(self) -> list[int]:
        """The places of the requests no response answers yet, in order."""

        ledger = self.ledger
        if self.length == len(ledger.tip):
            return sorted(ledger.unanswered.values())
        return sorted(
            position
            for request, position in ledger.requests.items()
            if position < self.length
            and (ledger.responses.get(request, self.length) >= self.length)
        )

    def _facts(self) -> tuple[object, ...]:
        """Everything this index answers, for comparing two of them."""

        ledger = self.ledger
        return (
            {
                key: place
                for key in ledger.positions
                if (place := self.position(key)) is not None
            },
            {
                key: tuple(self.replies(key))
                for key in ledger.replies
                if self.replies(key)
            },
            {
                key: place
                for key in ledger.responses
                if (place := self.response(key)) is not None
            },
            frozenset(self.posting_steps()),
            {
                channel: tuple(self.channel_positions_after(channel, -1, None))
                for channel in ledger.channel_positions
                if self.channel_positions_after(channel, -1, None)
            },
            tuple(self.open_requests()),
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, MessageIndex):
            return NotImplemented
        return self._facts() == other._facts()


_MESSAGE_INDEXES: DerivedIndex[CommunicationState, MessageIndex] = DerivedIndex()
# Each ledger by the identity of the first Message of its tip. Every list of
# one Context's history begins with that same object, so a value rebuilt
# around an equal list (a validated copy) or the value a commit started from
# finds the index already carried; a list found here is checked to begin the
# tip before it is read through the ledger.
_LEDGERS: WeakValueDictionary[int, _MessageLedger] = WeakValueDictionary()
# How many trailing Messages of a found list may be compared by value.
_COMPARED_BY_VALUE = 64


def _built_index(
    messages: tuple[PostedCommunicationMessage, ...], *, shared: bool = True
) -> MessageIndex:
    """A new index of `messages`; `shared` lets later values carry it."""

    ledger = _MessageLedger()
    ledger.absorb(messages)
    if shared:
        _move_tip(ledger, messages)
    else:
        ledger.tip = messages
    return MessageIndex(ledger=ledger, length=len(messages))


def message_index(state: CommunicationState) -> MessageIndex:
    """The index of the Messages this value holds."""

    found = _found_index(state)
    if found is not None:
        return found
    return _MESSAGE_INDEXES.remember(state, _built_index(state.messages))


def retain_message_index(state: CommunicationState) -> None:
    """Keep for `state` the index a live value of an equal list holds.

    A commit installs a validated copy of the value it reduced; the copy
    finds the index while the reduced value still holds it, and keeps it
    after that value is gone, so the next commit does not index every
    Message again.
    """

    _found_index(state)


def _found_index(state: CommunicationState) -> MessageIndex | None:
    """The index this value holds, or the shared one of a list the tip begins with."""

    held = _MESSAGE_INDEXES.held(state)
    if held is not None:
        return held
    messages = state.messages
    ledger = _LEDGERS.get(id(messages[0])) if messages else None
    if ledger is None:
        return None
    if ledger.tip is not messages and not _begins(ledger.tip, messages):
        return None
    return remember_carried(
        _MESSAGE_INDEXES,
        state,
        MessageIndex(ledger=ledger, length=len(messages)),
        rebuilt=lambda: _built_index(messages, shared=False),
        name="Communication message index",
    )


def _begins(
    tip: tuple[PostedCommunicationMessage, ...],
    messages: tuple[PostedCommunicationMessage, ...],
) -> bool:
    """Whether `tip` begins with `messages`.

    Two decisions of one commit append equal Messages as distinct objects,
    so after the identical prefix the rest is compared by value: the index
    of equal Messages is the same.
    """

    if len(messages) > len(tip):
        return False
    same = identical_prefix_length(messages, tip)
    return same == len(messages) or (
        len(messages) - same <= _COMPARED_BY_VALUE
        and messages[same:] == tip[same : len(messages)]
    )


def _move_tip(
    ledger: _MessageLedger, tip: tuple[PostedCommunicationMessage, ...]
) -> None:
    """Make `tip` the ledger's list, found from its first Message."""

    ledger.tip = tip
    if tip:
        _LEDGERS[id(tip[0])] = ledger


def _carry_message_index(
    previous: CommunicationState, resulting: CommunicationState
) -> None:
    """Hand `resulting` the index of `previous`, moved over the Messages it appended."""

    held = _found_index(previous)
    if held is None:
        return
    before = previous.messages
    after = resulting.messages
    ledger = held.ledger
    if after is before:
        carried = held
    elif len(after) <= len(before) or (
        identical_prefix_length(before, after) != len(before)
    ):
        return
    elif ledger.tip is before or (
        len(ledger.tip) == len(before) and _begins(ledger.tip, before)
    ):
        # The tip is `before`, or a list equal to it.
        ledger.absorb(after)
        _move_tip(ledger, after)
        carried = MessageIndex(ledger=ledger, length=len(after))
    elif len(ledger.tip) == len(after) and _begins(ledger.tip, after):
        # A second successor that appends what the first one did, as a
        # decision built again: the index of equal Messages is the same.
        _move_tip(ledger, after)
        carried = MessageIndex(ledger=ledger, length=len(after))
    else:
        # A list that left the tip: its own index is built when first asked.
        return
    remember_carried(
        _MESSAGE_INDEXES,
        resulting,
        carried,
        rebuilt=lambda: _built_index(resulting.messages, shared=False),
        name="Communication message index",
    )


def effective_channel_read_cursor_target(
    state: CommunicationState,
    channel_id: ChannelId,
    reader_endpoint_id: EndpointId,
    through_message_id: MessageId,
) -> MessageId:
    if not state.is_member(channel_id, reader_endpoint_id):
        raise CommunicationTransitionError(
            "effective_channel_read_cursor_target: channel cursor reader membership "
            "required; "
            f"channel_id={channel_id!r} reader_endpoint_id={reader_endpoint_id!r}"
        )
    target = state.posted_message(through_message_id)
    if target.channel_id != channel_id:
        raise CommunicationTransitionError(
            "effective_channel_read_cursor_target: channel cursor target belongs to "
            "another channel; "
            f"target_channel_id={target.channel_id!r} channel_id={channel_id!r}"
        )
    target_order = state.message_order(target.message_id)
    previous = state.channel_read_cursor(channel_id, reader_endpoint_id)
    if previous is not None and target_order < previous.through_index:
        return previous.through_message_id
    return through_message_id


def reduce_communication(state: BaseModel, message: Message) -> CommunicationState:
    """Apply one communication fact and enforce all state invariants."""

    current = require_closed_frozen_model_instance(
        state,
        model_type=CommunicationState,
        location="reduce_communication.state",
    )
    # A current view reduces a fact as the complete state does: what a check
    # reads of a Message it does not hold refuses with `MessageNotLoaded`, and
    # its owner reads that Message by id and decides again.
    return _reduce_message(current, message)


def _reduce_message(
    state: CommunicationState,
    message: Message,
) -> CommunicationState:
    name = message.meta.name
    if name == ENDPOINT_REGISTERED:
        payload = _payload(message, EndpointRegistered)
        if any(
            endpoint.endpoint.endpoint_id == payload.endpoint.endpoint_id
            for endpoint in state.endpoints
        ):
            raise CommunicationTransitionError(
                "reduce_communication: duplicate endpoint registration; "
                f"endpoint_id={payload.endpoint.endpoint_id!r}"
            )
        projection = EndpointProjection(
            endpoint=payload.endpoint,
            registered_at=message.meta.at,
        )
        return state.model_copy(update={"endpoints": (*state.endpoints, projection)})
    if name == ENDPOINT_REMOVED:
        payload = _payload(message, EndpointRemoved)
        state.endpoint(payload.endpoint_id)
        if any(item.endpoint_id == payload.endpoint_id for item in state.memberships):
            raise CommunicationTransitionError(
                "reduce_communication: endpoint removal requires prior membership "
                f"removal facts; endpoint_id={payload.endpoint_id!r}"
            )
        remaining = tuple(
            endpoint
            for endpoint in state.endpoints
            if endpoint.endpoint.endpoint_id != payload.endpoint_id
        )
        return state.model_copy(update={"endpoints": remaining})
    if name == CHANNEL_CREATED:
        payload = _payload(message, ChannelCreated)
        if any(
            channel.definition.channel_id == payload.channel.channel_id
            for channel in state.channels
        ):
            raise CommunicationTransitionError(
                "reduce_communication: duplicate channel creation; "
                f"channel_id={payload.channel.channel_id!r}"
            )
        projection = ChannelProjection(
            definition=payload.channel,
            created_at=message.meta.at,
        )
        return state.model_copy(update={"channels": (*state.channels, projection)})
    if name == CHANNEL_RENAMED:
        payload = _payload(message, ChannelRenamed)
        channel = state.channel(payload.channel_id)
        if not channel.is_open:
            raise CommunicationTransitionError(
                "reduce_communication: channel rename requires an open channel; "
                f"channel_id={payload.channel_id!r}"
            )
        renamed_definition = channel.definition.model_copy(
            update={"name": payload.name}
        )
        channels = tuple(
            item.model_copy(update={"definition": renamed_definition})
            if item.definition.channel_id == payload.channel_id
            else item
            for item in state.channels
        )
        return state.model_copy(update={"channels": channels})
    if name == CHANNEL_CLOSED:
        payload = _payload(message, ChannelClosed)
        channel = state.channel(payload.channel_id)
        if not channel.is_open:
            raise CommunicationTransitionError(
                "reduce_communication: channel already closed; "
                f"channel_id={payload.channel_id!r}"
            )
        channels = tuple(
            item.model_copy(update={"is_open": False})
            if item.definition.channel_id == payload.channel_id
            else item
            for item in state.channels
        )
        return state.model_copy(update={"channels": channels})
    if name == MEMBER_ADDED:
        payload = _payload(message, MemberAdded)
        channel = state.channel(payload.channel_id)
        state.endpoint(payload.endpoint_id)
        if not channel.is_open:
            raise CommunicationTransitionError(
                "reduce_communication: membership requires open channel; "
                f"channel_id={payload.channel_id!r}"
            )
        if state.is_member(payload.channel_id, payload.endpoint_id):
            raise CommunicationTransitionError(
                "reduce_communication: duplicate membership; "
                f"channel_id={payload.channel_id!r} endpoint_id={payload.endpoint_id!r}"
            )
        membership = ChannelMembership(
            channel_id=payload.channel_id,
            endpoint_id=payload.endpoint_id,
        )
        return state.model_copy(
            update={"memberships": (*state.memberships, membership)}
        )
    if name == MEMBER_REMOVED:
        payload = _payload(message, MemberRemoved)
        if not state.is_member(payload.channel_id, payload.endpoint_id):
            raise CommunicationTransitionError(
                "reduce_communication: membership does not exist; "
                f"channel_id={payload.channel_id!r} endpoint_id={payload.endpoint_id!r}"
            )
        memberships = tuple(
            item
            for item in state.memberships
            if not (
                item.channel_id == payload.channel_id
                and item.endpoint_id == payload.endpoint_id
            )
        )
        return state.model_copy(update={"memberships": memberships})
    if name == MESSAGE_POSTED:
        return _reduce_message_posted(state, message)
    if name == READ_CURSOR_ADVANCED:
        return _reduce_channel_cursor(state, _payload(message, ReadCursorAdvanced))
    if name == DELIVERY_REQUESTED:
        return state
    raise CommunicationTransitionError(
        "reduce_communication: expected registered communication Message; "
        f"message_id={message.meta.id!r} name={name!r}"
    )


def _request_is_resolved(
    state: CommunicationState,
    request_message_id: MessageId,
) -> bool:
    return state.interaction_response_for(request_message_id) is not None


def _reduce_message_posted(
    state: CommunicationState,
    message: Message,
) -> CommunicationState:
    payload = _payload(message, MessagePosted)
    if state.stores_message(message.meta.id):
        raise CommunicationTransitionError(
            "reduce_communication: duplicate Message identity; "
            f"message_id={message.meta.id!r}"
        )
    channel = state.channel(payload.channel_id)
    if not channel.is_open:
        raise CommunicationTransitionError(
            "reduce_communication: posting requires open channel; "
            f"channel_id={payload.channel_id!r}"
        )
    if not state.is_member(payload.channel_id, payload.sender_endpoint_id):
        raise CommunicationTransitionError(
            "reduce_communication: sender membership required; "
            f"channel_id={payload.channel_id!r} "
            f"sender_endpoint_id={payload.sender_endpoint_id!r}"
        )
    parent = None
    if message.meta.reply_to is not None:
        parent = state.posted_message(message.meta.reply_to)
        if parent.channel_id != payload.channel_id:
            raise CommunicationTransitionError(
                "reduce_communication: reply parent must belong to same channel; "
                f"parent_channel_id={parent.channel_id!r} "
                f"channel_id={payload.channel_id!r}"
            )
    if isinstance(payload.content, InteractionResponseContent):
        if parent is None or not isinstance(parent.content, InteractionRequestContent):
            raise CommunicationTransitionError(
                "reduce_communication: interaction response reply parent must be "
                f"an interaction request; reply_to={message.meta.reply_to!r}"
            )
        if _request_is_resolved(state, parent.message_id):
            raise CommunicationTransitionError(
                "reduce_communication: interaction request already resolved; "
                f"reply_to={parent.message_id!r}"
            )
        if payload.content.response.intent is not parent.content.request.intent:
            raise CommunicationTransitionError(
                "reduce_communication: interaction response intent mismatch; "
                f"request_intent={parent.content.request.intent.value!r} "
                f"response_intent={payload.content.response.intent.value!r}"
            )
        sender = state.endpoint(payload.sender_endpoint_id).endpoint.descriptor
        if not isinstance(sender, ImEndpointDescriptor) or (
            sender.owner_context_id != parent.content.context_id
        ):
            raise CommunicationTransitionError(
                "reduce_communication: interaction response requires an authorized "
                "IM Endpoint owned by the request Context; "
                f"sender_endpoint_id={payload.sender_endpoint_id!r} "
                f"context_id={parent.content.context_id!r}"
            )
    if isinstance(payload.content, InteractionRequestContent) and (
        payload.sender_endpoint_id != context_endpoint_id(payload.content.context_id)
    ):
        raise CommunicationTransitionError(
            "reduce_communication: interaction request requires its owning Context "
            "Endpoint; "
            f"sender_endpoint_id={payload.sender_endpoint_id!r} "
            f"context_id={payload.content.context_id!r}"
        )
    if isinstance(payload.content, InteractionRequestContent) and not any(
        membership.channel_id == payload.channel_id
        and isinstance(
            descriptor := state.endpoint(membership.endpoint_id).endpoint.descriptor,
            ImEndpointDescriptor,
        )
        and descriptor.owner_context_id == payload.content.context_id
        for membership in state.memberships
    ):
        raise CommunicationTransitionError(
            "Interaction request requires a human IM member owned by its Context"
        )
    posted = PostedCommunicationMessage(
        message_id=message.meta.id,
        channel_id=payload.channel_id,
        sender_endpoint_id=payload.sender_endpoint_id,
        content=payload.content,
        attachments=payload.attachments,
        reply_to=message.meta.reply_to,
        occurred_at=message.meta.at,
        origin=payload.origin,
        addressing=payload.addressing,
        alert=payload.alert,
        code_run_id=payload.code_run_id,
        request_flags=payload.request_flags,
    )
    return state.with_posted(posted)


def _reduce_channel_cursor(
    state: CommunicationState,
    payload: ReadCursorAdvanced,
) -> CommunicationState:
    effective_target_id = effective_channel_read_cursor_target(
        state,
        payload.channel_id,
        payload.reader_endpoint_id,
        payload.through_message_id,
    )
    cursor = ChannelReadCursor(
        channel_id=payload.channel_id,
        reader_endpoint_id=payload.reader_endpoint_id,
        through_message_id=effective_target_id,
        through_index=state.message_order(effective_target_id),
    )
    remaining = tuple(
        item
        for item in state.channel_read_cursors
        if not (
            item.channel_id == payload.channel_id
            and item.reader_endpoint_id == payload.reader_endpoint_id
        )
    )
    return state.model_copy(update={"channel_read_cursors": (*remaining, cursor)})


def _payload[PayloadT: BaseModel](
    message: Message,
    payload_type: type[PayloadT],
) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=payload_type,
        location=(
            "reduce_communication.message.data "
            f"message_id={message.meta.id!r} name={message.meta.name!r}"
        ),
    )


__all__ = [
    "ChannelMembership",
    "ChannelProjection",
    "ChannelReadCursor",
    "CommunicationState",
    "CommunicationTransitionError",
    "EndpointProjection",
    "HeldMessages",
    "MessageIndex",
    "effective_channel_read_cursor_target",
    "message_index",
    "reduce_communication",
    "retain_message_index",
]
