"""One MessageId tests cite when a WorkItem needs a ref.

A create accepts whatever refs the caller passed, including none. This id is
a stable stand-in for a cited message, not a grounding requirement.
"""

from __future__ import annotations

from perdura.primitive.identities import MessageId

GROUNDING_OBSERVATION_ID = MessageId("observation-file-shown")
"""One message id, standing in for a cited mailbox item."""


def grounding_refs(*message_ids: MessageId) -> tuple[MessageId, ...]:
    """The `initial_refs` tuple for a create that cites one message."""

    return message_ids or (GROUNDING_OBSERVATION_ID,)


__all__ = [
    "GROUNDING_OBSERVATION_ID",
    "grounding_refs",
]
