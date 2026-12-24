"""Reviewed persisted shapes of the Context code run partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_CODE_RUN: PersistedStructure(
        digest="ca1d8dd2658c5ca6f8338a837f2b0257fa703e55d79432cbdac6d9c47fa3a0bb"  # pragma: allowlist secret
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
        digest="6005ee342cef5ee21f79b71b2baa73d317a2a960ad92c1b8e1db69700795dd2d"  # pragma: allowlist secret
    ),
}
