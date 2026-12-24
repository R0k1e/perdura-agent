"""Reviewed persisted shapes of the Context operation history partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_OPERATION_HISTORY: PersistedStructure(
        digest="d0677154038d4f5ac825c5f7e8e9fc3a644a0a7c6f97bc38e2e38cb381bb1049"  # pragma: allowlist secret
    ),
}
