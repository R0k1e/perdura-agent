"""The refusals of a read that asks current state for what it does not hold.

They live apart from the Context state so that the communication slice, which
the Context state is built from, can raise them too.
"""

from __future__ import annotations

from perdura.primitive.identities import ContextId, MessageId


class ContextHistoryNotLoaded(LookupError):
    """A read asked current state for history the Context has not loaded."""

    def __init__(self, context_id: ContextId | None, subject: str) -> None:
        self.context_id = context_id
        self.subject = subject
        super().__init__(
            f"Context history is not loaded: context_id={context_id!r} "
            f"subject={subject!r}"
        )


class MessageNotLoaded(ContextHistoryNotLoaded):
    """A Message exists, but the current view holds only some Messages.

    It is history to the reader: a caller that falls back to the complete
    state on `ContextHistoryNotLoaded` does so for it too, and one that needs
    only this Message reads it by id.
    """

    def __init__(self, message_id: MessageId) -> None:
        self.message_id = message_id
        super().__init__(None, f"message:{message_id}")


def messages_not_loaded() -> ContextHistoryNotLoaded:
    """The refusal of a walk over every Message of a current view."""

    return ContextHistoryNotLoaded(None, "communication.messages")


__all__ = ["ContextHistoryNotLoaded", "MessageNotLoaded", "messages_not_loaded"]
