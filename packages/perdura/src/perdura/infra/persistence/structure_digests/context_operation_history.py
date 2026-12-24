"""Reviewed persisted shapes of the Context operation history partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_OPERATION_HISTORY: PersistedStructure(
        digest="b01f99bc83b40a6df0180cb7b1cf79e9c5a4be5d63d23ac7a7186953c9ee5e4e"  # pragma: allowlist secret
    ),
}
