"""Reviewed persisted shapes of the Context section partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_SECTIONS_HEAD: PersistedStructure(
        digest="1bdfb2232c887eddd6920f220a682ad8cc9e8c058dc8da1728fb6d65b231070a"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_SECTION_ENTRY: PersistedStructure(
        digest="845f8a64076c03797d20a6ce3b38fdf234655bbf033258ec3b1b33950b091a5f"  # pragma: allowlist secret
    ),
    MessageName("context.edited"): PersistedStructure(
        digest="0349ec741bead039efef2fafa46933cc3bb469f434640ab27f7263e9e1c83da1"  # pragma: allowlist secret
    ),
    MessageName("context.maintenance_requested"): PersistedStructure(
        digest="9c83ec9fcd8fe6cbafa8d1fdcc761460cd1504fed227d4545d167f0e75056317"  # pragma: allowlist secret
    ),
}
