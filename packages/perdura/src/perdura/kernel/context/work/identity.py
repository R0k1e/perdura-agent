"""Deterministic identities shared by manual and automatic Work resolution."""

from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import CommandId, MessageId


def derive_work_wait_resolution_command_id(
    registration_id: MessageId,
    resolution_ids: tuple[MessageId, ...],
) -> CommandId:
    """Derive one Command identity for a whole satisfying assignment.

    Takes every resolving Message, in the wait's own match-declaration order,
    because the resolution is the assignment: two different assignments over
    one registration are two different commands, and a retry of the same one
    must derive the same id. Order is not sorted away -- it is fixed by the
    registration, and sorting would make two genuinely different assignments
    collide.
    """
    if not resolution_ids:
        raise ValueError(
            "work.identity.derive_work_wait_resolution_command_id: a resolution "
            "names at least one Message"
        )
    return CommandId(
        derive_intent_digest(
            "work-wait-resolution",
            str(registration_id),
            *(str(resolution_id) for resolution_id in resolution_ids),
        )
    )


def derive_work_wait_withdrawal_command_id(
    registration_id: MessageId,
) -> CommandId:
    """Derive the command id for retracting one registered wait.

    Takes only the registration: a withdrawal names no resolution Message,
    because it asserts nothing about the world. One registration therefore
    has exactly one withdrawal identity, which is what makes a repeated
    withdrawal of the same wait idempotent rather than a second command.
    """
    return CommandId(
        derive_intent_digest(
            "work-wait-withdrawal",
            str(registration_id),
        )
    )


__all__ = [
    "derive_work_wait_resolution_command_id",
    "derive_work_wait_withdrawal_command_id",
]
