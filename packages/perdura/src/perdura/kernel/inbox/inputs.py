"""Reads of a Context's inputs by the ids they are known under."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.primitive.identities import MessageId

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.inbox.models import InboxEntry


def inbox_id(state: ContextState, input_message_id: MessageId) -> MessageId:
    """The Inbox key of the input an inference answers.

    A message from another Agent's store keeps the id it has there as the
    input; its entry has the id it was received under.
    """

    if state.inbox.live(input_message_id) is not None:
        return input_message_id
    received = state.inbox.received_as(input_message_id)
    return input_message_id if received is None else received


def is_opening_input(state: ContextState, message_id: MessageId) -> bool:
    """Whether this message opened the Context: its first inference's input.

    The opening has no Inbox entry; the Context's instructions are what
    the first inference answers.
    """

    return message_id in {
        state.record.creation_message_id,
        state.record.opened_message_id,
    } and (state.inbox.get(message_id) is None)


def conversation_input(state: ContextState, message_id: MessageId) -> InboxEntry | None:
    """The input with this id, live or settled."""

    return state.inbox.get(message_id)


def read_by_retained_run(state: ContextState, message_id: MessageId) -> bool:
    """Whether a Run recorded before native execution read this input."""

    entry = state.inbox.get(message_id)
    return (
        entry is not None
        and entry.claimed_by is not None
        and entry.claimed_by.kind is InputClaimKind.RUN
    )


def inputs_read_by_retained_runs(state: ContextState) -> frozenset[MessageId]:
    """Every input a Run recorded before native execution read."""

    return frozenset(
        entry.message_id
        for entry in state.inbox.all_entries()
        if entry.claimed_by is not None and entry.claimed_by.kind is InputClaimKind.RUN
    )


__all__ = [
    "conversation_input",
    "inbox_id",
    "inputs_read_by_retained_runs",
    "is_opening_input",
    "read_by_retained_run",
]
