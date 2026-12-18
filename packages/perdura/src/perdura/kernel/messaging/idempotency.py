"""Deterministic identities for one externally idempotent command chain."""

from __future__ import annotations

from collections.abc import Iterable
from hashlib import sha256

from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    JobId,
    MessageId,
    ResourceId,
    SecretBindingId,
    SecretName,
    TaskId,
    WorkItemId,
)
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest


def derive_ingress_command_id(
    idempotency_key: IdempotencyKey,
    command_name: CommandName,
) -> CommandId:
    """Derive the stable Actor command identity for one external mutation."""

    return CommandId(_digest("ingress-command", str(command_name), idempotency_key))


def derive_message_id(command_id: CommandId, batch_index: int) -> MessageId:
    """Derive one stable Message identity inside a command batch."""

    if batch_index < 0:
        raise ValueError(
            "idempotency.py:derive_message_id: batch_index must be non-negative; "
            f"command_id={command_id!r} batch_index={batch_index}"
        )
    return MessageId(
        short_id_from_digest(
            ObjectKind.MESSAGE,
            _digest("command-message", command_id, str(batch_index)),
        )
    )


def message_id_forms(
    command_id: CommandId, batch_index: int
) -> tuple[MessageId, MessageId]:
    """Return the short Message identity of a command slot and its pre-short form.

    A Command committed before the short form stored the digest itself; its
    retry re-derives the short form while the log still holds the long one.
    """

    return (
        derive_message_id(command_id, batch_index),
        MessageId(_digest("command-message", command_id, str(batch_index))),
    )


def stored_message_id(
    command_id: CommandId, stored_ids: Iterable[MessageId], batch_index: int = 0
) -> MessageId | None:
    """Return whichever form of a command slot's Message identity is stored."""

    stored = tuple(stored_ids)
    return next(
        (form for form in message_id_forms(command_id, batch_index) if form in stored),
        None,
    )


def derive_downstream_command_id(
    triggering_message_id: MessageId,
    command_name: CommandName,
) -> CommandId:
    """Derive a saga continuation solely from its committed trigger fact."""

    return CommandId(
        _digest("downstream-command", triggering_message_id, str(command_name))
    )


def derive_refused_command_settlement_id(
    refused_command_id: CommandId,
    command_name: CommandName,
) -> CommandId:
    """Derive the settlement one refused Command's own identity owns.

    A Command that was never accepted committed no Message, so there is no
    trigger fact `derive_downstream_command_id` could read. Its own identity is
    what stays stable across re-derivation, and this domain keeps the result
    disjoint from the settlement derived from any Message -- including the
    transition Message a `task.start` continuation and its Task's pre-Step
    failure Command both answer.
    """

    return CommandId(
        _digest("refused-command-settlement", refused_command_id, str(command_name))
    )


def derive_job_id(idempotency_key: IdempotencyKey) -> JobId:
    """Allocate the stable Job identity owned by one create intent."""

    return JobId(_digest("job", idempotency_key)[:24])


def derive_root_task_id(job_id: JobId) -> TaskId:
    """Allocate the stable root Task identity owned by one Job."""

    return TaskId(_digest("job-root-task", job_id)[:24])


def derive_job_task_command_id(
    job_id: JobId,
    command_name: CommandName,
) -> CommandId:
    """Derive a stable root-Task lifecycle Command without a transport key."""

    return CommandId(_digest("job-root-task-command", job_id, str(command_name)))


def derive_secret_binding_id(
    command_id: CommandId, name: SecretName
) -> SecretBindingId:
    """Allocate a binding lifetime from its actual creation intent."""
    canonical_name = str(name).strip()
    if not canonical_name:
        raise ValueError("Secret binding creation requires a non-empty name")
    return SecretBindingId(_digest("secret-binding", str(command_id), canonical_name))


def derive_resource_id(idempotency_key: IdempotencyKey) -> ResourceId:
    """Allocate an opaque Resource identity independent of digest and locator."""

    return ResourceId(
        short_id_from_digest(ObjectKind.FILE, _digest("resource", idempotency_key))
    )


def derive_work_item_id(operation_id: str) -> WorkItemId:
    """Allocate the WorkItem identity owned by one ``work.create`` Operation."""

    return WorkItemId(
        short_id_from_digest(
            ObjectKind.WORK_ITEM, _digest("work-item", str(operation_id))
        )
    )


def resource_id_forms(idempotency_key: IdempotencyKey) -> tuple[ResourceId, ResourceId]:
    """Return the short Resource identity of one key and its pre-short form."""

    return (
        derive_resource_id(idempotency_key),
        ResourceId(_digest("resource", idempotency_key)[:24]),
    )


def work_item_id_forms(operation_id: str) -> tuple[WorkItemId, WorkItemId]:
    """Return the short WorkItem identity of an Operation and its pre-short form."""

    return (derive_work_item_id(operation_id), WorkItemId(f"work:{operation_id}"))


def derive_intent_digest(domain: str, *parts: str) -> str:
    """Hash one boundary-validated mutation payload for retry comparison."""

    if not domain.strip():
        raise ValueError(
            "idempotency.py:derive_intent_digest: domain must be non-empty"
        )
    return _digest(f"intent:{domain}", *parts)


def _digest(domain: str, *parts: str) -> str:
    framed = "\x00".join((domain, *parts)).encode("utf-8")
    return sha256(framed).hexdigest()


__all__ = [
    "derive_downstream_command_id",
    "derive_ingress_command_id",
    "derive_intent_digest",
    "derive_job_id",
    "derive_job_task_command_id",
    "derive_message_id",
    "derive_refused_command_settlement_id",
    "derive_resource_id",
    "derive_root_task_id",
    "derive_secret_binding_id",
    "derive_work_item_id",
    "message_id_forms",
    "resource_id_forms",
    "stored_message_id",
    "work_item_id_forms",
]
