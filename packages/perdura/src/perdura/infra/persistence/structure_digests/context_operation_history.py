"""Reviewed persisted shapes of the Context operation history partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_OPERATION_HISTORY: PersistedStructure(
        digest="b2ff2718d119b92680ac9982408e860bab7b017f3abb54198002429eb41d5a8a"  # pragma: allowlist secret
    ),
}
