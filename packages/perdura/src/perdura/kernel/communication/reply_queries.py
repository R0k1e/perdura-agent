"""Pure reply-thread queries over one materialized communication state."""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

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
from perdura.kernel.communication.stored_messages import ReplyEdge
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
) -> CommunicationReplyThreadPage:
    """Resolve one anchor to its root and recursively page its descendants."""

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
    root = _reply_root(selected, index=index, channel_id=channel_id)
    descendants = _reply_descendants(root, index, channel_id=channel_id)
    start = 0
    if cursor is not None:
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
        message = current.all_messages()[position]
        root = _reply_root(message, index=index, channel_id=channel_id)
        if root.message_id == message.message_id:
            continue
        counts[root.message_id] = counts.get(root.message_id, 0) + 1
    return dict(index.hold_reply_counts(channel_id, counts))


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


def stored_reply_counts(edges: Iterable[ReplyEdge]) -> dict[MessageId, int]:
    """`reply_descendant_counts` from one Channel's stored reply edges.

    A Message that is no edge's source replies to nothing: it is a root.
    """

    replies = tuple(edges)
    parents = {edge.message_id: edge.reply_to for edge in replies}
    counts: dict[MessageId, int] = {}
    for edge in replies:
        root = _stored_root(edge.message_id, parents)
        counts[root] = counts.get(root, 0) + 1
    return counts


class StoredReplyThread(NamedTuple):
    """The identities of one reply-thread page, read from stored reply edges."""

    root: MessageId
    replies: tuple[MessageId, ...]
    has_more: bool
    next_cursor: MessageId | None


def stored_reply_thread(
    edges: Iterable[ReplyEdge],
    anchor: MessageId,
    *,
    limit: int,
    cursor: MessageId | None = None,
) -> StoredReplyThread:
    """`reply_thread_for_channel` over one Channel's stored reply edges.

    The anchor must be a Message of the Channel; its caller checks that.
    """

    if limit < 1:
        raise CommunicationQueryError(
            f"reply_thread_for_channel: limit must be positive; limit={limit}"
        )
    replies = tuple(edges)
    parents = {edge.message_id: edge.reply_to for edge in replies}
    root = _stored_root(anchor, parents)
    children: dict[MessageId, list[ReplyEdge]] = {}
    for edge in replies:
        children.setdefault(edge.reply_to, []).append(edge)
    descendants: list[ReplyEdge] = []
    pending = [root]
    while pending:
        for child in children.get(pending.pop(0), ()):
            descendants.append(child)
            pending.append(child.message_id)
    ordered = tuple(edge.message_id for edge in sorted(descendants))
    start = 0
    if cursor is not None:
        if cursor not in ordered:
            raise CommunicationQueryError(
                "reply_thread_for_channel: cursor is outside this reply thread; "
                f"anchor={anchor!r} cursor={cursor!r}"
            )
        start = ordered.index(cursor) + 1
    selected = ordered[start : start + limit]
    has_more = start + len(selected) < len(ordered)
    return StoredReplyThread(
        root=root,
        replies=selected,
        has_more=has_more,
        next_cursor=selected[-1] if has_more else None,
    )


def _stored_root(
    message_id: MessageId, parents: dict[MessageId, MessageId]
) -> MessageId:
    current = message_id
    visited: set[MessageId] = set()
    while current in parents:
        if current in visited:
            raise CommunicationQueryError(
                "reply_thread_for_channel: reply ancestry contains a cycle; "
                f"message_id={current!r}"
            )
        visited.add(current)
        current = parents[current]
    return current


__all__ = [
    "CommunicationReplyThreadPage",
    "StoredReplyThread",
    "reply_descendant_counts",
    "reply_thread_for_channel",
    "stored_reply_counts",
    "stored_reply_thread",
]
