"""Read one Inbox input of a Context by its message id.

An entry is what the Inbox holds for one input: the fact's name, time and
committed body, where it came from and which consumer, if any, claimed it.
A read by id finds the live entry, or the settled one when the input has
ended; on the state a Context opens with, a settled one is history and the
read refuses with `ContextHistoryNotLoaded`. Every reader outside the Inbox
reads inputs through these functions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    ContextMessageReceived,
)
from perdura.kernel.inbox.inputs import inbox_id
from perdura.kernel.inbox.models import InboxEntry
from perdura.primitive.identities import MessageId

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


def inbox_entry(state: ContextState, message_id: MessageId) -> InboxEntry | None:
    """The Inbox input with this id, live or settled, if the Inbox has one."""

    return state.inbox.get(message_id)


def live_inbox_entry(state: ContextState, message_id: MessageId) -> InboxEntry | None:
    """The input with this id while it is live: unclaimed or claimed and in use."""

    return state.inbox.live(message_id)


def require_inbox_entry(state: ContextState, message_id: MessageId) -> InboxEntry:
    """The Inbox input with this id, which the caller knows was received."""

    entry = inbox_entry(state, message_id)
    if entry is None:
        raise ValueError(f"Inbox input does not exist; message_id={message_id!r}")
    return entry


def inbox_entry_named(
    state: ContextState, message_id: MessageId, name: MessageName
) -> InboxEntry | None:
    """The Inbox input with this id when it is a fact of this name."""

    entry = inbox_entry(state, message_id)
    return entry if entry is not None and entry.name == name else None


def inbox_entries_named(
    state: ContextState, name: MessageName
) -> tuple[InboxEntry, ...]:
    """Every Inbox input of one fact name, settled ones included."""

    return tuple(entry for entry in state.inbox.all_entries() if entry.name == name)


def said_input(state: ContextState, input_message_id: MessageId) -> InboxEntry | None:
    """What an input says: a received message as its sender wrote it.

    The input is named by the id an inference answers, which for a message
    from another Agent's store is its id there.
    """

    entry = inbox_entry(state, inbox_id(state, input_message_id))
    if entry is None or entry.name != CONTEXT_MESSAGE_RECEIVED:
        return entry
    source = ContextMessageReceived.model_validate(entry.body).source_frame
    # Named still by the id it was received under.
    return entry.model_copy(update={"frame": source})


def require_said_input(state: ContextState, input_message_id: MessageId) -> InboxEntry:
    """What an input the caller knows was received says."""

    entry = said_input(state, input_message_id)
    if entry is None:
        raise ValueError(f"Inbox input does not exist; message_id={input_message_id!r}")
    return entry


__all__ = [
    "InboxEntry",
    "inbox_entries_named",
    "inbox_entry",
    "inbox_entry_named",
    "live_inbox_entry",
    "require_inbox_entry",
    "require_said_input",
    "said_input",
]
