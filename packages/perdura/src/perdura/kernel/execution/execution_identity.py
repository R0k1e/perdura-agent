"""Deterministic identities of one retired Step-exit batch and its runtime."""

from __future__ import annotations

from perdura.kernel.messaging.projected_identity import projected_id
from perdura.primitive.identities import MessageId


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


__all__ = [
    "derive_run_idle_message_id",
    "derive_step_report_message_id",
    "derive_step_write_receipt_message_id",
]
