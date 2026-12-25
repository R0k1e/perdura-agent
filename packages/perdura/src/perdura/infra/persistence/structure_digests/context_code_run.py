"""Reviewed persisted shapes of the Context code run partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_CODE_RUN: PersistedStructure(
        digest="5583676f914ee4df52df913955bf809061ca1dd8ffbc8b855d6e76351713339c"  # pragma: allowlist secret
    ),
    MessageName("code_run.submitted"): PersistedStructure(
        digest="88908117c8ef9b60fdbf74e3cd89c2a9c7d6ff9782ff617ed8dab3f5da0c63cd"  # pragma: allowlist secret
    ),
    MessageName("code_run.claimed"): PersistedStructure(
        digest="e34675e53b680b9e5cd89d578ae2c1b90f34c8a04dd3009dcfd5106e4738d4ff"  # pragma: allowlist secret
    ),
    MessageName("code_run.released"): PersistedStructure(
        digest="e9a82a528463df5e48c2abd2039ca2d434380b633172fbcb6b60325c6bb9cf76"  # pragma: allowlist secret
    ),
    MessageName("code_run.cancel_requested"): PersistedStructure(
        digest="eba68fceb40c13c56c770aacfd7c1f1ccdbba43e09f4c04ab56562c6e4a9e3b7"  # pragma: allowlist secret
    ),
    MessageName("code_run.still_running"): PersistedStructure(
        digest="d08bba06c4bc36bb51e86d4c6d02caab5f2a7ca585434ffcf9f4cc7ef3722ebf"  # pragma: allowlist secret
    ),
    MessageName("code_run.settled"): PersistedStructure(
        digest="c16ec3e7d9436ddb3750810d4ff5b905c495d9989b262ff1639f0d85169f54de"  # pragma: allowlist secret
    ),
}
