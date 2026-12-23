"""Reviewed persisted shapes of the Context value partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_HISTORY_BLOB: PersistedStructure(
        digest="84c4eedaa164334bd57917b0e28f7dfe9c696407df8e5986eacb3de44d84feb2"
    ),
}
