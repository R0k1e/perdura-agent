"""Reviewed persisted shapes of the Context delivery partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_DELIVERY: PersistedStructure(
        digest="e864b44cd87e91a618848d41cf51196dbc9808e4f5a51ca6d6f0eb9e3b33f4c1"
    ),
    ActorStatePartition.CONTEXT_DELIVERY_CIRCUIT: PersistedStructure(
        digest="5857ef1142c9a725b2ae3b49e742dc5b801976e1542c2eb76d9d81405799df6d"
    ),
    MessageName("communication.delivery_abandoned"): PersistedStructure(
        digest="8c87f1fe9b910fb063bd6d13562e9ce166594d10743604a396cc6c317d2fd069"
    ),
    MessageName("communication.delivery_attempted"): PersistedStructure(
        digest="31a464a075b5ce511ee5a0cad5ea8a8b40bdbee91d953d2061c8bdf72a02b2d5"
    ),
    MessageName("communication.delivery_failed"): PersistedStructure(
        digest="6cbe149b0891d195965de01194a532c3ee6b10487ab314a586f42379b21960bf"
    ),
    MessageName("communication.delivery_requested"): PersistedStructure(
        digest="6746800205d9a22d51ea2f120868d4c7571c39206dd3cba5c2b12e1e7ebe4d6d"
    ),
    MessageName("communication.delivery_succeeded"): PersistedStructure(
        digest="bc8453bd4bcc373b03b2827962508d666ced3242e28355be028057ee4b6dcaba"
    ),
}
