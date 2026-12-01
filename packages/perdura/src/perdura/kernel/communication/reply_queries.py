"""Pure reply-thread queries over one materialized communication state."""

from __future__ import annotations

from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.queries import (
    CommunicationQueryError,
    _require_channel,
    _state,
)
from perdura.kernel.communication.read_index import (
    CommunicationReadIndex,
    communication_index,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.primitive.identities import ChannelId, MessageId
from pydantic import BaseModel, ConfigDict


class CommunicationReplyThreadPage(BaseModel):
    """One rooted reply view with canonical oldest-first descendants."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: PostedCommunicationMessage
    replies: tuple[PostedCommunicationMessage, ...]
    has_more: bool
    next_cursor: MessageId | None


def reply_thread_for_channel(
    state: CommunicationState,
    channel_id: ChannelId,
    anchor: MessageId,
    *,
    limit: int,
    cursor: MessageId | None = None,
    retained_message_ids: frozenset[MessageId] | None = None,
) -> CommunicationReplyThreadPage:
    """Resolve one anchor to its root and recursively page its descendants.

    ``retained_message_ids`` of ``None`` is the unfiltered thread. A set
    refuses an anchor outside it without returning a body. An anchor inside
    the set uses the earliest retained ancestor as the visible root and pages
    only that root's retained descendants. A cursor that belongs to the full
    thread and is outside the set is an admitted-window error, not an
    outside-thread error, and the error does not include a message body.
    """

    current = _state(state)
    _require_channel(current, channel_id)
    if limit < 1:
        raise CommunicationQueryError(
            "reply_thread_for_channel: limit must be positive; "
            f"channel_id={channel_id!r} limit={limit}"
        )
    index = communication_index(current)
    selected = index.message(anchor)
    if selected is None:
        raise CommunicationQueryError(
            "reply_thread_for_channel: anchor Message does not exist; "
            f"channel_id={channel_id!r} anchor={anchor!r}"
        )
    if selected.channel_id != channel_id:
        raise CommunicationQueryError(
            "reply_thread_for_channel: anchor Message belongs to another Channel; "
            f"channel_id={channel_id!r} anchor={anchor!r} "
            f"anchor_channel_id={selected.channel_id!r}"
        )
    full_thread_ids: frozenset[MessageId] | None = None
    if retained_message_ids is None:
        root = _reply_root(selected, index=index, channel_id=channel_id)
        descendants = _reply_descendants(root, index, channel_id=channel_id)
    else:
        if anchor not in retained_message_ids:
            raise CommunicationQueryError(
                "reply_thread_for_channel: anchor Message is outside the admitted "
                f"window; channel_id={channel_id!r} anchor={anchor!r}"
            )
        canonical_root = _reply_root(selected, index=index, channel_id=channel_id)
        full_descendants = _reply_descendants(
            canonical_root, index, channel_id=channel_id
        )
        full_thread_ids = frozenset(
            {
                canonical_root.message_id,
                *(message.message_id for message in full_descendants),
            }
        )
        root = _earliest_retained_ancestor(
            selected, index=index, retained_message_ids=retained_message_ids
        )
        descendants = tuple(
            message
            for message in _reply_descendants(root, index, channel_id=channel_id)
            if message.message_id in retained_message_ids
        )
    start = 0
    if cursor is not None:
        if (
            full_thread_ids is not None
            and retained_message_ids is not None
            and cursor in full_thread_ids
            and cursor not in retained_message_ids
        ):
            raise CommunicationQueryError(
                "reply_thread_for_channel: cursor Message is outside the admitted "
                f"window; channel_id={channel_id!r} anchor={anchor!r} cursor={cursor!r}"
            )
        try:
            start = next(
                index + 1
                for index, message in enumerate(descendants)
                if message.message_id == cursor
            )
        except StopIteration as error:
            raise CommunicationQueryError(
                "reply_thread_for_channel: cursor is outside this reply thread; "
                f"channel_id={channel_id!r} anchor={anchor!r} cursor={cursor!r}"
            ) from error
    selected_replies = descendants[start : start + limit]
    has_more = start + len(selected_replies) < len(descendants)
    return CommunicationReplyThreadPage(
        root=root,
        replies=selected_replies,
        has_more=has_more,
        next_cursor=(selected_replies[-1].message_id if has_more else None),
    )


def reply_descendant_counts(
    state: CommunicationState,
    channel_id: ChannelId,
) -> dict[MessageId, int]:
    """Derive root-only descendant counts from the complete communication fold."""

    current = _state(state)
    _require_channel(current, channel_id)
    index = communication_index(current)
    held = index.held_reply_counts(channel_id)
    if held is not None:
        return dict(held)
    counts: dict[MessageId, int] = {}
    for position in index.channel_positions(channel_id):
        message = current.messages[position]
        root = _reply_root(message, index=index, channel_id=channel_id)
        if root.message_id == message.message_id:
            continue
        counts[root.message_id] = counts.get(root.message_id, 0) + 1
    return dict(index.hold_reply_counts(channel_id, counts))


def _earliest_retained_ancestor(
    selected: PostedCommunicationMessage,
    *,
    index: CommunicationReadIndex,
    retained_message_ids: frozenset[MessageId],
) -> PostedCommunicationMessage:
    """The earliest retained ancestor of an anchor the set already contains.

    A parent outside the set stops the walk. Siblings under that parent stay
    on the canonical thread and are not folded under this visible root.
    """

    visible = selected
    current = selected
    while current.reply_to is not None and current.reply_to in retained_message_ids:
        parent = index.message(current.reply_to)
        if parent is None:
            break
        visible = parent
        current = parent
    return visible


def _reply_root(
    selected: PostedCommunicationMessage,
    *,
    index: CommunicationReadIndex,
    channel_id: ChannelId,
) -> PostedCommunicationMessage:
    current = selected
    visited: set[MessageId] = set()
    while current.reply_to is not None:
        if current.message_id in visited:
            raise CommunicationQueryError(
                "reply_thread_for_channel: reply ancestry contains a cycle; "
                f"channel_id={channel_id!r} message_id={current.message_id!r}"
            )
        visited.add(current.message_id)
        parent = index.message(current.reply_to)
        if parent is None:
            raise CommunicationQueryError(
                "reply_thread_for_channel: reply parent Message is missing; "
                f"channel_id={channel_id!r} message_id={current.message_id!r} "
                f"reply_to={current.reply_to!r}"
            )
        if parent.channel_id != channel_id:
            raise CommunicationQueryError(
                "reply_thread_for_channel: reply parent belongs to another Channel; "
                f"channel_id={channel_id!r} message_id={current.message_id!r} "
                f"parent_channel_id={parent.channel_id!r}"
            )
        current = parent
    return current


def _reply_descendants(
    root: PostedCommunicationMessage,
    index: CommunicationReadIndex,
    *,
    channel_id: ChannelId,
) -> tuple[PostedCommunicationMessage, ...]:
    children: dict[MessageId, tuple[PostedCommunicationMessage, ...]] = {}
    for position in index.channel_positions(channel_id):
        message = index.messages[position]
        if message.reply_to is None:
            continue
        children[message.reply_to] = (*children.get(message.reply_to, ()), message)
    descendants: list[PostedCommunicationMessage] = []
    pending = [root.message_id]
    visited: set[MessageId] = {root.message_id}
    while pending:
        parent_id = pending.pop(0)
        for child in children.get(parent_id, ()):
            if child.message_id in visited:
                raise CommunicationQueryError(
                    "reply_thread_for_channel: reply descendants contain a cycle; "
                    f"channel_id={channel_id!r} message_id={child.message_id!r}"
                )
            visited.add(child.message_id)
            descendants.append(child)
            pending.append(child.message_id)
    descendants.sort(key=lambda message: index.position(message.message_id) or 0)
    return tuple(descendants)


__all__ = [
    "CommunicationReplyThreadPage",
    "reply_descendant_counts",
    "reply_thread_for_channel",
]
