"""Reviewed persisted shapes of the Context configuration partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_RUN_CONFIGURATION: PersistedStructure(
        digest="4a7ca6e5e8a5af288061e4a9f18a06268024b98c0f7db31293b3f920d4f05648"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_RUN_CONFIGURATION_PART: PersistedStructure(
        digest="dd1a8ddb88ad4a7ca9bc392292938772fd0aff56239c2553d81ff51db5dfb1c7"  # pragma: allowlist secret
    ),
}
