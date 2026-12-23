"""Reviewed persisted shapes of the Context value index and its Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_HISTORY_BLOB: PersistedStructure(
        digest="a0d740cc155c7439797f7c63043960a9946fb96e3bbb6fbe46bb8b64ca2030de"  # pragma: allowlist secret
    ),
    MessageName("value.adopted"): PersistedStructure(
        digest="ac3a4e1009123c80582f131650485a7b85a0cc83f93c5c0394ff798884fc7864"  # pragma: allowlist secret
    ),
}
