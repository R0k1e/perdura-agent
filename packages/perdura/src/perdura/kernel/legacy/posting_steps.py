"""The retired Steps that posted a Context's Messages.

A Message posted by a Step names it as its origin. Only reads of Step history
ask which Steps posted; the native path never maintains it, so it is derived
from the complete Messages once per Message list and carried nowhere else.
"""

from __future__ import annotations

from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.history_not_loaded import messages_not_loaded
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import ContextId, StepId

_POSTING_STEPS: DerivedIndex[
    CommunicationState, frozenset[tuple[ContextId, StepId]]
] = DerivedIndex()


def posting_steps(
    communication: CommunicationState,
) -> frozenset[tuple[ContextId, StepId]]:
    """The (Context, Step) origins of every Message; a partial view refuses."""

    if not communication.is_complete:
        raise messages_not_loaded()
    messages = communication.all_messages()
    return _POSTING_STEPS.of(
        communication,
        lambda: frozenset(
            (message.origin.context_id, message.origin.step_id)
            for message in messages
            if message.origin is not None
        ),
    )


__all__ = ["posting_steps"]
