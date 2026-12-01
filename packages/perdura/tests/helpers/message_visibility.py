"""Visibility declarations for Context/Run test fixtures that do not test audience.

A presentation cannot be registered without a declaration, so a fixture whose
subject is projection, rendering, or history has to state one anyway. These
two constants say "every Context" or "this Run, and it wakes". A test whose
subject *is* the audience declares the real value instead.
"""

from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    OwnRunAudience,
    WakeAlways,
)

CONTEXT_BROADCAST_TEST_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    wake=WakeAlways(),
)

OWN_RUN_TEST_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeAlways(),
)

__all__ = [
    "CONTEXT_BROADCAST_TEST_VISIBILITY",
    "OWN_RUN_TEST_VISIBILITY",
]
