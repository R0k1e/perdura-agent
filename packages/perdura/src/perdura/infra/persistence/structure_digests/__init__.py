"""The reviewed native Context format's partition and core Message shapes.

Keyed uniformly by `ActorStatePartition | MessageName` (message-log-payload-
migration-authority): a persisted Actor-state partition and a persisted core
`MessageDefinition` payload are the same kind of claim -- a reviewed digest of
the shape currently written -- so they share one table instead of two parallel
ones, and the walk covers core Message payloads as well as partitions. Each
object's module declares its own partitions and Messages; this table joins them.

These declarations describe the fresh Context/Run format. They do not admit
retired Job stores or supply a migration reader for their payloads.
The code-has-one-of-each decision requires explicit event origin, current
observation pages, complete prompt capture, measured execution and current
approval and compaction facts in that same fresh format.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests import (
    context_channel,
    context_code_run,
    context_configuration,
    context_declaration,
    context_delivery,
    context_inbox,
    context_inference,
    context_legacy_execution,
    context_message,
    context_metadata,
    context_namespace,
    context_operation,
    context_operation_history,
    context_resource,
    context_section,
    context_subscription,
    context_value,
    context_work,
    instance,
)
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

_OBJECTS: tuple[Mapping[ActorStatePartition | MessageName, PersistedStructure], ...] = (
    context_metadata.STRUCTURES,
    context_declaration.STRUCTURES,
    context_section.STRUCTURES,
    context_namespace.STRUCTURES,
    context_channel.STRUCTURES,
    context_message.STRUCTURES,
    context_delivery.STRUCTURES,
    context_inbox.STRUCTURES,
    context_inference.STRUCTURES,
    context_code_run.STRUCTURES,
    context_operation.STRUCTURES,
    context_operation_history.STRUCTURES,
    context_work.STRUCTURES,
    context_subscription.STRUCTURES,
    context_resource.STRUCTURES,
    context_value.STRUCTURES,
    context_configuration.STRUCTURES,
    context_legacy_execution.STRUCTURES,
    instance.STRUCTURES,
)


def _joined() -> dict[ActorStatePartition | MessageName, PersistedStructure]:
    joined: dict[ActorStatePartition | MessageName, PersistedStructure] = {}
    for structures in _OBJECTS:
        repeated = joined.keys() & structures.keys()
        if repeated:
            raise ValueError(
                "A persisted structure is declared by more than one object; "
                f"names={sorted(str(name) for name in repeated)!r}"
            )
        joined.update(structures)
    return joined


PERSISTED_STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = (
    _joined()
)

INSTANCE_ROW_STRUCTURES = instance.ROWS

__all__ = ["INSTANCE_ROW_STRUCTURES", "PERSISTED_STRUCTURES", "PersistedStructure"]
