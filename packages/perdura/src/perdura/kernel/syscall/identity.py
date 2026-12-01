"""Deterministic identities for one durable syscall operation lifecycle."""

from perdura.primitive.identities import CommandId, OperationId


def derive_syscall_command_id(
    operation_id: OperationId,
    stage: str,
) -> CommandId:
    normalized_stage = stage.strip()
    if normalized_stage == "":
        raise ValueError(
            "syscall.identity.derive_syscall_command_id: stage must be non-empty; "
            f"operation_id={operation_id!r} stage={stage!r}"
        )
    return CommandId(f"syscall:{operation_id}:{normalized_stage}")


__all__ = ["derive_syscall_command_id"]
