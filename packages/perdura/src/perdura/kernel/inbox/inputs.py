"""Reads of a Context's conversation inputs and the Inbox keys they have."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.primitive.identities import MessageId, RunId

if TYPE_CHECKING:
    from perdura.kernel.context.conversation import ContextConversationInput
    from perdura.kernel.context.state import ContextState


def inbox_id(state: ContextState, input_message_id: MessageId) -> MessageId:
    """The Inbox key of the input a Run answers.

    A message from another Agent's store keeps the id it has there as the
    input; its frame and deliveries have the id it was received under.
    """

    if state.inbox.has_frame(input_message_id):
        return input_message_id
    return next(
        (
            item.message_id
            for item in reversed(state.conversation_inputs)
            if item.source_message_id == input_message_id
        ),
        input_message_id,
    )


def is_opening_input(state: ContextState, message_id: MessageId) -> bool:
    """Whether this message opened the Context: its first Run's input.

    The opening has no Inbox frame; the Context's instructions are what
    the first inference answers.
    """

    return not state.inbox.has_frame(message_id) and message_id in {
        state.record.creation_message_id,
        state.record.opened_message_id,
    }


def conversation_input(
    state: ContextState, message_id: MessageId
) -> ContextConversationInput | None:
    position = state.execution_index().conversation_inputs.get(message_id)
    return None if position is None else state.conversation_inputs[position]


def pending_assigned_inputs(
    state: ContextState,
) -> tuple[tuple[ContextConversationInput, RunId], ...]:
    """Each conversation input its assigned Run still holds pending, with that Run.

    Read from an index carried through each change, so the answer costs
    the inputs still waiting, not every input or Run the Context had.
    """
    index = state.execution_index()
    return tuple(
        (state.conversation_inputs[index.conversation_inputs[message_id]], run_id)
        for message_id, run_id in index.pending_assignments.items()
    )


__all__ = [
    "conversation_input",
    "inbox_id",
    "is_opening_input",
    "pending_assigned_inputs",
]
