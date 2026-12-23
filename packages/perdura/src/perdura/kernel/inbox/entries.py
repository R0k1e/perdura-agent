"""Read one Inbox input of a Context by its message id.

An entry is what the Inbox holds for one input: the fact's name, time and
committed body, where a conversation input came from and which consumer, if
any, claimed it. Every reader outside the Inbox reads inputs through these
functions, so how the Inbox stores them stays its own concern.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.notice.message import MessageMeta
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    ContextMessageReceived,
)
from perdura.kernel.inbox.inputs import conversation_input, inbox_id
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import JsonValue

if TYPE_CHECKING:
    from perdura.abi.execution.run_inbox_delivery import InputClaim
    from perdura.kernel.context.conversation import ContextConversationInput
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.messaging.definition_installation import (
        EffectiveMessageDefinitionRegistry,
    )
    from perdura.kernel.messaging.message_log import FramedMessage
    from perdura.kernel.run.inbox_models import RunInboxFrame


@dataclass(frozen=True, slots=True)
class InboxEntry:
    """One input as the Inbox holds it."""

    message_id: MessageId
    meta: MessageMeta
    schema_version: SchemaVersion
    # The committed Message payload as a JSON value.
    body: JsonValue
    input: ContextConversationInput | None
    _frame: RunInboxFrame

    @property
    def name(self) -> MessageName:
        return self.meta.name

    @property
    def at(self) -> OccurredAt:
        return self.meta.at

    @property
    def claimed_by(self) -> InputClaim | None:
        return None if self.input is None else self.input.claimed_by

    @property
    def source_context_id(self) -> ContextId | None:
        return None if self.input is None else self.input.source_context_id

    @property
    def source_message_id(self) -> MessageId | None:
        return None if self.input is None else self.input.source_message_id

    @property
    def channel_id(self) -> ChannelId | None:
        return None if self.input is None else self.input.channel_id

    @property
    def position(self) -> LogPosition | None:
        return None if self.input is None else self.input.position

    def message(self, definitions: EffectiveMessageDefinitionRegistry) -> FramedMessage:
        """The input decoded as the Message it stands for."""

        return self._frame.framed_message(definitions)


def _entry(
    state: ContextState, message_id: MessageId, frame: RunInboxFrame
) -> InboxEntry:
    return InboxEntry(
        message_id=message_id,
        meta=frame.meta,
        schema_version=frame.schema_version,
        body=frame.payload,
        input=conversation_input(state, message_id),
        _frame=frame,
    )


def inbox_entry(state: ContextState, message_id: MessageId) -> InboxEntry | None:
    """The Inbox input with this id, if the Inbox has one."""

    if not state.inbox.has_frame(message_id):
        return None
    return _entry(state, message_id, state.inbox.frame(message_id))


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
    """Every Inbox input of one fact name, in arrival order."""

    return tuple(
        _entry(state, frame.message_id, frame)
        for frame in state.inbox.frames_named(name)
    )


def said_input(state: ContextState, input_message_id: MessageId) -> InboxEntry | None:
    """What an input says: a received message as its sender wrote it.

    The input is named by the id an inference answers, which for a message
    from another Agent's store is its id there.
    """

    entry = inbox_entry(state, inbox_id(state, input_message_id))
    if entry is None or entry.name != CONTEXT_MESSAGE_RECEIVED:
        return entry
    source = ContextMessageReceived.model_validate(entry.body).source_frame
    return InboxEntry(
        message_id=entry.message_id,
        meta=source.meta,
        schema_version=source.schema_version,
        body=source.payload,
        input=entry.input,
        _frame=source,
    )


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
    "require_inbox_entry",
    "require_said_input",
    "said_input",
]
