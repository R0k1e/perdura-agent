"""Reviewed persisted shapes of the Context namespace partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_NAMESPACE: PersistedStructure(
        digest="33c16fa9ccdaf3e0aa5a1691ad0497fa38ba8458caca1f978e7216ec85ac0968"  # pragma: allowlist secret
    ),
    MessageName("code_run.namespace_observed"): PersistedStructure(
        digest="d847ad693e81bf2d8a3bdc9761be25a435660d9a9e2da095ed7f5f3f60d52baf"  # pragma: allowlist secret
    ),
}
