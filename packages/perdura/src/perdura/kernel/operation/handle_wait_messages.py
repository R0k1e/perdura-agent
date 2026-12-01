"""Previously delivered readiness facts addressed by a Handle wait."""

from perdura.kernel.context.work.wait import MessageWorkWait
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.inbox_models import RunInboxDelivery, RunInboxState
from perdura.primitive.identities import LogPosition, MessageId


def prior_handle_readiness(
    inbox: RunInboxState, wait: MessageWorkWait, registration_position: LogPosition
) -> tuple[RunInboxDelivery, ...]:
    """A Handle's readiness stays addressable after an earlier delivery.

    Generated Agent-goal waits constrain the exact outcome, or exclude the
    outcomes already observed before reopening. Their conditions still decide
    which of these facts matches; delivery position cannot erase the result.
    """
    if not any(match.awaited_identity is not None for match in wait.matches):
        return ()
    unique: dict[MessageId, RunInboxDelivery] = {}
    for frame in inbox.frames_named(HANDLE_READY):
        for delivery in inbox.deliveries_of_message(frame.message_id):
            if delivery.position <= registration_position:
                unique.setdefault(delivery.message_id, delivery)
    return tuple(sorted(unique.values(), key=lambda delivery: delivery.position))
