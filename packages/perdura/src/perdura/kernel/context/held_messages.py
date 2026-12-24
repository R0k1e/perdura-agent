"""Which Messages a Context's current view holds.

The complete state holds every Message a Context has. Its current view, which
an owner opens with and returns to when its history goes unused, holds only:

- per Channel, the `RECENT_MESSAGES_PER_CHANNEL` most recent Messages;
- per read cursor, every Message of its Channel after it that its reader did
  not send: what that reader has not read;
- every Message a current partition names (`message_pins`);
- every interaction request no response answers yet;
- every approval card of the current permission goal epoch, answered or not,
  with its answer: what admits, refuses or allows once in the current work;
- every Message a Message Handle of the namespace names, with all its
  replies, so the Handle's reply count reads from the view
  (`counted_messages`);
- the reply parents of everything held, followed to the root, and the
  interaction response of every interaction request held.

The selection is a pure function of the current partitions and the Messages,
asked through a `MessageCatalog`. The store answers it from its index when a
Context opens (`select_held_messages` over a store catalog), and
`ContextState.current_view()` answers it from the complete state
(`held_communication`), so both give the same view.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import ObjectPermissionRule
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import (
    ChannelProjection,
    ChannelReadCursor,
    CommunicationState,
    HeldMessages,
)
from perdura.kernel.context.code_run_state import (
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
    InferencePhase,
    NamespaceView,
)
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.work.records import WorkItemRecord, WorkWaitKind
from perdura.kernel.delivery.models import DeliveryPhase, DeliveryRecord
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunFacts
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    StepId,
)

# How many of each Channel's newest Messages a current view holds.
RECENT_MESSAGES_PER_CHANNEL = 20


@dataclass(frozen=True, slots=True)
class MessagePinSources:
    """The current partitions whose records name Messages a reader looks up."""

    conversation_inputs: tuple[ContextConversationInput, ...]
    deliveries: tuple[DeliveryRecord, ...]
    current_operations: tuple[OperationRecord, ...]
    permission_rules: tuple[ObjectPermissionRule, ...]
    work_items: tuple[WorkItemRecord, ...]
    delegations: tuple[DelegationRecord, ...]
    runs: tuple[RunFacts, ...]
    admissions: tuple[InferenceAdmission, ...]
    pending_code_runs: tuple[CodeRunSubmission, ...]
    settled_code_runs: tuple[CodeRunSettlement, ...]
    read_cursors: tuple[ChannelReadCursor, ...]
    namespace_view: NamespaceView | None = None
    permission_goal_epoch: int | None = None


# The Handle type whose observation counts the replies to its Message.
MESSAGE_HANDLE_TYPE = "CommunicationMessageHandle"


def counted_messages(view: NamespaceView | None) -> frozenset[MessageId]:
    """The Messages a Message Handle of the namespace names.

    A current view holds each with every reply to it, so the Handle's reply
    count is read from the view (`CommunicationState.reply_count`).
    """

    if view is None:
        return frozenset()
    counted: set[MessageId] = set()
    for handle in view.observed().handles:
        if handle.handle_type != MESSAGE_HANDLE_TYPE:
            continue
        identity = handle.state.identity.get("message_id")
        if isinstance(identity, str) and identity:
            counted.add(MessageId(identity))
    return frozenset(counted)


_MESSAGE_ARGUMENTS = ("message_id", "request_message_id", "reply_to_message_id")
_SETTLED_DELIVERY_PHASES = frozenset((DeliveryPhase.SUCCEEDED, DeliveryPhase.ABANDONED))
_OPEN_INFERENCE_PHASES = frozenset((InferencePhase.QUEUED, InferencePhase.PAUSED))


def message_pins(sources: MessagePinSources) -> frozenset[MessageId]:
    """Every Message a current partition names for a reader to look up by id."""

    pins: set[MessageId] = set()
    for item in sources.conversation_inputs:
        pins.update((item.message_id, item.source_message_id))
    pins.update(
        delivery.message_id
        for delivery in sources.deliveries
        if delivery.phase not in _SETTLED_DELIVERY_PHASES
    )
    for operation in sources.current_operations:
        if operation.outcome is not None:
            continue
        if operation.authorization is not None:
            pins.update(operation.authorization.request_message_ids)
        # The message a call awaits an answer to, or replies to.
        arguments = operation.request.arguments
        if isinstance(arguments, dict):
            pins.update(
                MessageId(value)
                for name in _MESSAGE_ARGUMENTS
                if isinstance(value := arguments.get(name), str) and value
            )
    pins.update(
        rule.approval_message_id
        for rule in sources.permission_rules
        if rule.approval_message_id is not None
    )
    for work in sources.work_items:
        pins.update(ref.message_id for ref in work.refs)
        # The Message an item waits on a reply to, which receipts and rows read.
        wait = work.waiting_for
        if wait is not None and wait.kind is WorkWaitKind.MESSAGE:
            pins.add(MessageId(wait.target_id))
        if work.delegation is not None:
            pins.update(
                (work.delegation.delegation_id, work.delegation.request_message_id)
            )
            if work.delegation.anchor_message_id is not None:
                pins.add(work.delegation.anchor_message_id)
    for delegation in sources.delegations:
        pins.add(delegation.request_message_id)
        if delegation.anchor_message_id is not None:
            pins.add(delegation.anchor_message_id)
    for run in sources.runs:
        if run.phase not in SETTLED_RUN_PHASES:
            identity = run.invocation.input_message_id
            if identity is not None:
                pins.add(identity)
    for admission in sources.admissions:
        if admission.lifecycle is None or admission.lifecycle.phase in (
            _OPEN_INFERENCE_PHASES
        ):
            pins.add(admission.origin.input_message_id)
            if admission.communication_origin is not None:
                pins.add(admission.communication_origin.message_id)
    for submission in sources.pending_code_runs:
        if submission.claimed_message_id is not None:
            pins.add(submission.claimed_message_id)
    for settlement in sources.settled_code_runs:
        pins.update(
            identity
            for identity in (
                settlement.conversation_reply_to,
                settlement.claimed_message_id,
            )
            if identity is not None
        )
    pins.update(cursor.through_message_id for cursor in sources.read_cursors)
    return frozenset(pins)


class MessageCatalog(Protocol):
    """What the selection asks of a Context's Messages, in their order."""

    def recent(self, channel_id: ChannelId, limit: int) -> Iterable[int]:
        """The orders of one Channel's `limit` newest Messages."""
        ...

    def unread(
        self, channel_id: ChannelId, order: int, reader: EndpointId
    ) -> Iterable[int]:
        """The orders of one Channel's Messages after `order` not sent by `reader`."""
        ...

    def order_of(self, message_id: MessageId) -> int | None:
        """The order of one Message, None when the Context has none."""
        ...

    def bodies(self, orders: Iterable[int]) -> Mapping[int, PostedCommunicationMessage]:
        """The Messages at these orders."""
        ...

    def responses_to(
        self, request: PostedCommunicationMessage, order: int
    ) -> Iterable[int]:
        """The orders of the interaction responses that reply to one request."""
        ...

    def open_requests(self, channel_ids: Iterable[ChannelId]) -> Iterable[int]:
        """The orders of these Channels' requests no response answers yet."""
        ...

    def replies(self, message: PostedCommunicationMessage, order: int) -> Iterable[int]:
        """The orders of every reply to one Message."""
        ...

    def approval_cards(self, channel_id: ChannelId, goal_epoch: int) -> Iterable[int]:
        """The orders of one Channel's approval cards of one goal epoch."""
        ...


def select_held_messages(
    *,
    channels: Iterable[ChannelProjection],
    read_cursors: Iterable[ChannelReadCursor],
    pins: frozenset[MessageId],
    catalog: MessageCatalog,
    counted: frozenset[MessageId] = frozenset(),
    goal_epoch: int | None = None,
) -> dict[int, PostedCommunicationMessage]:
    """The Messages a current view holds, by order."""

    channels = tuple(channels)
    chosen: set[int] = set()
    for channel in channels:
        chosen.update(
            catalog.recent(channel.definition.channel_id, RECENT_MESSAGES_PER_CHANNEL)
        )
    for cursor in sorted(
        read_cursors,
        key=lambda item: (item.channel_id, item.reader_endpoint_id),
    ):
        chosen.update(
            catalog.unread(
                cursor.channel_id, cursor.through_index, cursor.reader_endpoint_id
            )
        )
    for message_id in sorted(pins):
        order = catalog.order_of(message_id)
        if order is not None:
            chosen.add(order)
    chosen.update(
        catalog.open_requests(channel.definition.channel_id for channel in channels)
    )
    for channel in channels:
        if goal_epoch is not None:
            chosen.update(
                catalog.approval_cards(channel.definition.channel_id, goal_epoch)
            )
    counted_orders = {
        order
        for message_id in sorted(counted)
        if (order := catalog.order_of(message_id)) is not None
    }
    for order, message in catalog.bodies(sorted(counted_orders)).items():
        chosen.add(order)
        chosen.update(catalog.replies(message, order))
    return held_with(chosen, catalog)


def held_with(
    orders: Iterable[int], catalog: MessageCatalog
) -> dict[int, PostedCommunicationMessage]:
    """These Messages and what a view holds with them, by order.

    That is, to a fixed point, the reply parents of each one up to the root
    and the interaction responses of each interaction request. A Message read
    by id joins a view with these, so the view keeps its rule.
    """

    held: dict[int, PostedCommunicationMessage] = {}
    frontier = set(orders)
    while frontier:
        read = catalog.bodies(sorted(frontier))
        held.update(read)
        found: set[int] = set()
        for order, message in read.items():
            if message.reply_to is not None:
                parent = catalog.order_of(message.reply_to)
                if parent is not None:
                    found.add(parent)
            if isinstance(message.content, InteractionRequestContent):
                found.update(catalog.responses_to(message, order))
        frontier = found - held.keys()
    return held


class _CompleteCatalog:
    """The catalog of a complete state, whose Messages stand at their orders."""

    def __init__(self, messages: tuple[PostedCommunicationMessage, ...]) -> None:
        self._messages = messages
        self._orders: dict[MessageId, int] = {}
        self._channels: dict[ChannelId, list[int]] = {}
        self._responses: dict[MessageId, list[int]] = {}
        self._requests: list[int] = []
        self._approvals: list[int] = []
        self._replies: dict[MessageId, list[int]] = {}
        for order, message in enumerate(messages):
            if message.reply_to is not None:
                self._replies.setdefault(message.reply_to, []).append(order)
            if isinstance(message.content, InteractionRequestContent):
                self._requests.append(order)
                if isinstance(message.content.request, ApprovalRequest):
                    self._approvals.append(order)
            self._orders.setdefault(message.message_id, order)
            self._channels.setdefault(message.channel_id, []).append(order)
            if (
                isinstance(message.content, InteractionResponseContent)
                and message.reply_to is not None
            ):
                self._responses.setdefault(message.reply_to, []).append(order)

    def recent(self, channel_id: ChannelId, limit: int) -> Iterable[int]:
        return self._channels.get(channel_id, [])[-limit:]

    def unread(
        self, channel_id: ChannelId, order: int, reader: EndpointId
    ) -> Iterable[int]:
        return (
            item
            for item in self._channels.get(channel_id, ())
            if item > order and self._messages[item].sender_endpoint_id != reader
        )

    def order_of(self, message_id: MessageId) -> int | None:
        return self._orders.get(message_id)

    def bodies(self, orders: Iterable[int]) -> Mapping[int, PostedCommunicationMessage]:
        return {order: self._messages[order] for order in orders}

    def responses_to(
        self, request: PostedCommunicationMessage, order: int
    ) -> Iterable[int]:
        return (
            item
            for item in self._responses.get(request.message_id, ())
            if self._messages[item].channel_id == request.channel_id
        )

    def replies(self, message: PostedCommunicationMessage, order: int) -> Iterable[int]:
        return self._replies.get(message.message_id, ())

    def approval_cards(self, channel_id: ChannelId, goal_epoch: int) -> Iterable[int]:
        return (
            order
            for order in self._approvals
            if (message := self._messages[order]).channel_id == channel_id
            and isinstance(content := message.content, InteractionRequestContent)
            and isinstance(request := content.request, ApprovalRequest)
            and request.goal_epoch == goal_epoch
        )

    def open_requests(self, channel_ids: Iterable[ChannelId]) -> Iterable[int]:
        wanted = frozenset(channel_ids)
        return (
            order
            for order in self._requests
            if self._messages[order].channel_id in wanted
            and not any(True for _ in self.responses_to(self._messages[order], order))
        )


_CATALOGS: DerivedIndex[CommunicationState, _CompleteCatalog] = DerivedIndex()


def held_communication(
    communication: CommunicationState,
    pins: frozenset[MessageId],
    counted: frozenset[MessageId] = frozenset(),
    goal_epoch: int | None = None,
) -> CommunicationState:
    """The current view of a complete communication slice."""

    if communication.held is not None:
        return communication
    messages = communication.all_messages()
    selected = select_held_messages(
        channels=communication.channels,
        read_cursors=communication.channel_read_cursors,
        pins=pins,
        catalog=_CATALOGS.of(communication, lambda: _CompleteCatalog(messages)),
        counted=counted,
        goal_epoch=goal_epoch,
    )
    return held_view(
        communication,
        selected,
        count=len(messages),
        counted=counted,
        posting_steps=communication.posting_steps(),
    )


def held_view(
    communication: CommunicationState,
    selected: Mapping[int, PostedCommunicationMessage],
    *,
    count: int,
    counted: frozenset[MessageId] = frozenset(),
    posting_steps: frozenset[tuple[ContextId, StepId]] | None = None,
) -> CommunicationState:
    """A communication slice that holds these Messages of all `count` stored.

    `counted` names the Messages the selection held with all their replies;
    `posting_steps` the (Context, Step) origins of every stored Message.
    """

    orders = tuple(sorted(selected))
    return CommunicationState.model_construct(
        endpoints=communication.endpoints,
        channels=communication.channels,
        memberships=communication.memberships,
        messages=tuple(selected[order] for order in orders),
        channel_read_cursors=communication.channel_read_cursors,
        held=HeldMessages.model_construct(
            orders=orders,
            count=count,
            read=frozenset(),
            absent=frozenset(),
            counted=counted,
            posting_steps=posting_steps,
            posted=0,
        ),
    )


__all__ = [
    "MESSAGE_HANDLE_TYPE",
    "RECENT_MESSAGES_PER_CHANNEL",
    "MessageCatalog",
    "MessagePinSources",
    "counted_messages",
    "held_communication",
    "held_view",
    "held_with",
    "message_pins",
    "select_held_messages",
]
