"""Visibility declarations for Context test fixtures that do not test visibility.

A presentation cannot be registered without a declaration, so a fixture whose
subject is projection, rendering, or history has to state one anyway. These
two constants say "an Inbox input that wakes" and "not an input". A test whose
subject *is* visibility declares the real value instead.
"""

from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    WakeAlways,
    WakeNever,
)

CONTEXT_BROADCAST_TEST_VISIBILITY = MessageVisibility(inbox=True, wake=WakeAlways())

OWN_RUN_TEST_VISIBILITY = MessageVisibility(inbox=False, wake=WakeNever())

__all__ = [
    "CONTEXT_BROADCAST_TEST_VISIBILITY",
    "OWN_RUN_TEST_VISIBILITY",
]
