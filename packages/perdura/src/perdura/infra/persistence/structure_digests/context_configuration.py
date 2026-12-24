"""Reviewed persisted shapes of the Context configuration partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_CONFIGURATION: PersistedStructure(
        digest="a14d96b8404faf9cb784ff3e9efee4eccb01cd64c686753fa0e7d28a41f0f94c"  # pragma: allowlist secret
    ),
}
