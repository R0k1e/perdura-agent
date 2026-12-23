"""Deterministic identities of one retired Step-exit batch and its runtime."""

from __future__ import annotations

from hashlib import sha256
from json import dumps

from perdura.kernel.messaging.projected_identity import projected_id
from perdura.primitive.identities import CommandId, ContextId, MessageId, RunId


def derive_run_runtime_identity(
    context_id: ContextId, run_id: RunId, attempt: int
) -> str:
    """The transport and artifact identity of one native Run attempt."""
    return sha256(
        dumps((str(context_id), str(run_id), int(attempt))).encode("utf-8")
    ).hexdigest()


def derive_step_exit_command_id(step_started_message_id: MessageId) -> CommandId:
    return CommandId(_derive("command", step_started_message_id))


def derive_step_terminal_message_id(
    step_started_message_id: MessageId,
) -> MessageId:
    return MessageId(_derive("step-message", step_started_message_id))


def derive_step_execution_message_id(
    step_started_message_id: MessageId,
) -> MessageId:
    return MessageId(_derive("execution-message", step_started_message_id))


def derive_run_transition_message_id(
    step_started_message_id: MessageId,
) -> MessageId:
    return MessageId(_derive("run-message", step_started_message_id))


def derive_run_idle_message_id(step_message_id: MessageId) -> MessageId:
    """Derive the one idle checkpoint for a settled Step."""

    return projected_id(step_message_id, "idle")


def derive_step_report_message_id(step_message_id: MessageId) -> MessageId:
    """One id per Step exit that mints a report.

    The producing Step terminal supplies the report identity.
    """

    return projected_id(step_message_id, "report")


def derive_step_write_receipt_message_id(step_message_id: MessageId) -> MessageId:
    """The one id for the one write receipt a Step exit may mint.

    Seeded off the Step's own terminal `step_message_id`, like the
    handle-type id above and for the same reason. There is exactly one
    receipt per Step, so the domain carries no discriminator.
    """

    return projected_id(step_message_id, "write_receipt")


def derive_step_check_receipt_message_id(step_message_id: MessageId) -> MessageId:
    """The one id for the one check receipt a Step exit may mint.

    Seeded off the Step's own terminal `step_message_id`, like the write
    receipt above and for the same reason. There is exactly one receipt per
    Step, so the domain carries no discriminator.
    """

    return MessageId(_derive("step-check-receipt", step_message_id))


def _derive(domain: str, step_started_message_id: MessageId) -> str:
    digest = sha256(
        bytes(
            f"perdura.run-actor.v1\x00{domain}\x00{step_started_message_id}",
            encoding="utf-8",
        )
    ).hexdigest()
    return f"run-step-exit:{domain}:{digest}"


__all__ = [
    "derive_run_idle_message_id",
    "derive_run_runtime_identity",
    "derive_run_transition_message_id",
    "derive_step_check_receipt_message_id",
    "derive_step_execution_message_id",
    "derive_step_exit_command_id",
    "derive_step_report_message_id",
    "derive_step_terminal_message_id",
    "derive_step_write_receipt_message_id",
]
