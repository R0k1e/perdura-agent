"""The keyed index one `RunInboxState` answers every lookup from.

A Task inbox only grows: a Message arrives as one frame and its deliveries, and
a Step moves deliveries between phases where they stand. Every question asked
of it -- the frame of a Message, a Task's pending deliveries, what a Step
reserved -- is a lookup by key, so each is answered from a map of positions in
the state's own tuples rather than a walk over them. The index is held beside
the state value (`DerivedIndex`), never inside it, and a state derived from
another carries its predecessor's index forward through the one span where the
two differ (`identity_span`), so a change costs what it changed.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.notice.message_name import MessageName
from perdura.primitive.identities import MessageId, RunId, StepId
from perdura.primitive.identity_span import IdentitySpan

if TYPE_CHECKING:
    from perdura.kernel.run.inbox_models import RunInboxDelivery, RunInboxFrame

type Positions = tuple[int, ...]
type Positioned[MemberT] = list[tuple[int, MemberT]]


@dataclass(frozen=True, slots=True)
class InboxIndex:
    """Positions of every frame and delivery, by each key they are asked by.

    Every positions tuple ascends, which for deliveries is also log order,
    because the deliveries tuple is in log order.
    """

    frame_at: Mapping[MessageId, int]
    frames_named: Mapping[MessageName, Positions]
    frames_replying_to: Mapping[MessageId, Positions]
    frames_naming_operation: Mapping[str, Positions]
    delivery_at: Mapping[tuple[RunId, MessageId], int]
    deliveries_of_message: Mapping[MessageId, Positions]
    unread_first: Mapping[MessageId, int]
    deliveries_of_run: Mapping[RunId, Positions]
    pending_of_run: Mapping[RunId, Positions]
    consumed_of_message: Mapping[MessageId, Positions]
    reserved_by_step: Mapping[StepId, Positions]


def frame_named_operation(frame: RunInboxFrame) -> str | None:
    """The operation a frame's payload names at its top level, if any."""

    payload = frame.payload
    if not isinstance(payload, dict):
        return None
    value = payload.get("operation_id")
    return value if isinstance(value, str) else None


def _frame_name(frame: RunInboxFrame) -> MessageName:
    return frame.meta.name


def _frame_reply_target(frame: RunInboxFrame) -> MessageId | None:
    return frame.meta.reply_to


def _delivery_message(delivery: RunInboxDelivery) -> MessageId:
    return delivery.message_id


def _delivery_identity(delivery: RunInboxDelivery) -> tuple[RunId, MessageId]:
    return delivery.run_id, delivery.message_id


def _delivery_run(delivery: RunInboxDelivery) -> RunId:
    return delivery.run_id


def _pending_run(delivery: RunInboxDelivery) -> RunId | None:
    if delivery.phase is RunInboxDeliveryPhase.PENDING:
        return delivery.run_id
    return None


def _consumed_message(delivery: RunInboxDelivery) -> MessageId | None:
    if delivery.phase is RunInboxDeliveryPhase.CONSUMED:
        return delivery.message_id
    return None


def _reserving_step(delivery: RunInboxDelivery) -> StepId | None:
    if delivery.phase is RunInboxDeliveryPhase.RESERVED:
        return delivery.reserved_by_step_id
    return None


def _grouped[MemberT, KeyT: Hashable](
    members: Positioned[MemberT],
    key: Callable[[MemberT], KeyT | None],
) -> dict[KeyT, list[int]]:
    grouped: dict[KeyT, list[int]] = {}
    for position, member in members:
        member_key = key(member)
        if member_key is not None:
            grouped.setdefault(member_key, []).append(position)
    return grouped


def _positions_by[MemberT, KeyT: Hashable](
    members: tuple[MemberT, ...],
    key: Callable[[MemberT], KeyT | None],
) -> dict[KeyT, Positions]:
    return {
        group: tuple(positions)
        for group, positions in _grouped(list(enumerate(members)), key).items()
    }


def build_inbox_index(
    frames: tuple[RunInboxFrame, ...],
    deliveries: tuple[RunInboxDelivery, ...],
) -> InboxIndex:
    """The whole index of one inbox, read from every member once."""

    deliveries_of_message = _positions_by(deliveries, _delivery_message)
    consumed_of_message = _positions_by(deliveries, _consumed_message)
    return InboxIndex(
        frame_at={frame.message_id: position for position, frame in enumerate(frames)},
        frames_named=_positions_by(frames, _frame_name),
        frames_replying_to=_positions_by(frames, _frame_reply_target),
        frames_naming_operation=_positions_by(frames, frame_named_operation),
        delivery_at={
            _delivery_identity(delivery): position
            for position, delivery in enumerate(deliveries)
        },
        deliveries_of_message=deliveries_of_message,
        unread_first={
            message_id: positions[0]
            for message_id, positions in deliveries_of_message.items()
            if _first_is_unread(
                deliveries, positions, consumed=message_id in consumed_of_message
            )
        },
        deliveries_of_run=_positions_by(deliveries, _delivery_run),
        pending_of_run=_positions_by(deliveries, _pending_run),
        consumed_of_message=consumed_of_message,
        reserved_by_step=_positions_by(deliveries, _reserving_step),
    )


def _first_is_unread(
    deliveries: tuple[RunInboxDelivery, ...],
    positions: Positions,
    *,
    consumed: bool,
) -> bool:
    """Whether no Run consumed a Message and its first delivery still waits."""

    return (
        not consumed
        and bool(positions)
        and deliveries[positions[0]].phase is RunInboxDeliveryPhase.PENDING
    )


def carry_inbox_index(
    index: InboxIndex,
    *,
    previous_frames: tuple[RunInboxFrame, ...],
    frames: tuple[RunInboxFrame, ...],
    frame_span: IdentitySpan | None,
    previous_deliveries: tuple[RunInboxDelivery, ...],
    deliveries: tuple[RunInboxDelivery, ...],
    delivery_span: IdentitySpan | None,
) -> InboxIndex:
    """The index of the inbox one change turns `index`'s inbox into.

    Outside its span a changed tuple holds the same objects at the same
    positions, so only the members inside it are read, and inside it only
    those that are not the same object as the one they replace. A map no
    changed member belongs to is carried by reference.
    """

    carried = index
    if frame_span is not None:
        left, came = _changed_members(previous_frames, frames, frame_span)
        carried = InboxIndex(
            frame_at=_carried_keys(
                index.frame_at,
                {frame.message_id: position for position, frame in left},
                {frame.message_id: position for position, frame in came},
            ),
            frames_named=_carried_positions(
                index.frames_named, left, came, frame_span, _frame_name
            ),
            frames_replying_to=_carried_positions(
                index.frames_replying_to, left, came, frame_span, _frame_reply_target
            ),
            frames_naming_operation=_carried_positions(
                index.frames_naming_operation,
                left,
                came,
                frame_span,
                frame_named_operation,
            ),
            delivery_at=carried.delivery_at,
            deliveries_of_message=carried.deliveries_of_message,
            unread_first=carried.unread_first,
            deliveries_of_run=carried.deliveries_of_run,
            pending_of_run=carried.pending_of_run,
            consumed_of_message=carried.consumed_of_message,
            reserved_by_step=carried.reserved_by_step,
        )
    if delivery_span is not None:
        left, came = _changed_members(previous_deliveries, deliveries, delivery_span)
        deliveries_of_message = _carried_positions(
            index.deliveries_of_message,
            left,
            came,
            delivery_span,
            _delivery_message,
        )
        consumed_of_message = _carried_positions(
            index.consumed_of_message, left, came, delivery_span, _consumed_message
        )
        carried = InboxIndex(
            frame_at=carried.frame_at,
            frames_named=carried.frames_named,
            frames_replying_to=carried.frames_replying_to,
            frames_naming_operation=carried.frames_naming_operation,
            delivery_at=_carried_keys(
                index.delivery_at,
                {_delivery_identity(delivery): at for at, delivery in left},
                {_delivery_identity(delivery): at for at, delivery in came},
            ),
            deliveries_of_message=deliveries_of_message,
            unread_first=_carried_unread_first(
                index.unread_first,
                touched={delivery.message_id for _at, delivery in (*left, *came)},
                deliveries=deliveries,
                deliveries_of_message=deliveries_of_message,
                consumed_of_message=consumed_of_message,
            ),
            deliveries_of_run=_carried_positions(
                index.deliveries_of_run, left, came, delivery_span, _delivery_run
            ),
            pending_of_run=_carried_positions(
                index.pending_of_run, left, came, delivery_span, _pending_run
            ),
            consumed_of_message=consumed_of_message,
            reserved_by_step=_carried_positions(
                index.reserved_by_step, left, came, delivery_span, _reserving_step
            ),
        )
    return carried


def _changed_members[MemberT](
    previous: tuple[MemberT, ...],
    resulting: tuple[MemberT, ...],
    span: IdentitySpan,
) -> tuple[Positioned[MemberT], Positioned[MemberT]]:
    """The members that left the span and those that arrived in it.

    A position holding the same object on both sides is neither: its keys
    are the ones it already had.
    """

    left = [
        (position, previous[position])
        for position in range(span.start, span.previous_stop)
        if position >= span.resulting_stop
        or previous[position] is not resulting[position]
    ]
    came = [
        (position, resulting[position])
        for position in range(span.start, span.resulting_stop)
        if position >= span.previous_stop
        or previous[position] is not resulting[position]
    ]
    return left, came


def _carried_keys[KeyT: Hashable](
    previous: Mapping[KeyT, int],
    left: Mapping[KeyT, int],
    came: Mapping[KeyT, int],
) -> Mapping[KeyT, int]:
    if left == came:
        return previous
    resulting = dict(previous)
    for key, position in left.items():
        if resulting.get(key) == position:
            del resulting[key]
    resulting.update(came)
    return resulting


def _carried_unread_first(
    previous: Mapping[MessageId, int],
    *,
    touched: set[MessageId],
    deliveries: tuple[RunInboxDelivery, ...],
    deliveries_of_message: Mapping[MessageId, Positions],
    consumed_of_message: Mapping[MessageId, Positions],
) -> Mapping[MessageId, int]:
    """The unread Messages after one span changed, reading only its Messages.

    A Message with no delivery inside the span kept every delivery where it
    was, so only the Messages of the span's members can have been read or
    given another first delivery.
    """

    changed: dict[MessageId, int | None] = {}
    for message_id in touched:
        positions = deliveries_of_message.get(message_id, ())
        first = (
            positions[0]
            if _first_is_unread(
                deliveries, positions, consumed=message_id in consumed_of_message
            )
            else None
        )
        if previous.get(message_id) != first:
            changed[message_id] = first
    if not changed:
        return previous
    carried = dict(previous)
    for message_id, first in changed.items():
        if first is None:
            del carried[message_id]
        else:
            carried[message_id] = first
    return carried


def _carried_positions[MemberT, KeyT: Hashable](
    previous: Mapping[KeyT, Positions],
    left: Positioned[MemberT],
    came: Positioned[MemberT],
    span: IdentitySpan,
    key: Callable[[MemberT], KeyT | None],
) -> Mapping[KeyT, Positions]:
    """One positions map after one span changed.

    A group's positions before the span are unchanged. Its positions after
    the span exist only when the tuple kept its length, and then kept their
    places. Inside the span, a position stays unless its member left the
    group, and the members that entered the group join it.
    """

    departed = _grouped(left, key)
    entered = _grouped(came, key)
    changed: dict[KeyT, Positions] = {}
    for group in departed.keys() | entered.keys():
        held = previous.get(group, ())
        gone = frozenset(departed.get(group, ()))
        low = bisect_left(held, span.start)
        high = bisect_left(held, span.previous_stop)
        stayed = tuple(position for position in held[low:high] if position not in gone)
        within = tuple(sorted((*stayed, *entered.get(group, ()))))
        resulting = (*held[:low], *within, *held[high:])
        if resulting != held:
            changed[group] = resulting
    if not changed:
        return previous
    carried = dict(previous)
    for group, positions in changed.items():
        if positions:
            carried[group] = positions
        else:
            del carried[group]
    return carried


__all__ = [
    "InboxIndex",
    "Positions",
    "build_inbox_index",
    "carry_inbox_index",
    "frame_named_operation",
]
