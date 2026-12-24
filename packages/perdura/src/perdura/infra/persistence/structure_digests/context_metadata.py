"""Reviewed persisted shapes of the Context metadata partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_METADATA: PersistedStructure(
        digest="8424cc80ecbc24ee12f1e65ba8234dee90ee055ad53c677907cfaeb7468aba72"  # pragma: allowlist secret
    ),
    MessageName("context.changed"): PersistedStructure(
        digest="030fc953bdd40d1a9a7eea3226cca3013407b2d3dbea641128a8241530438123"
    ),
    MessageName("context.close_requested"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"  # pragma: allowlist secret
    ),
    MessageName("context.closed"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"
    ),
    MessageName("context.controlled"): PersistedStructure(
        digest="b1123e115fdf3b23948b507c1de2ddbb06cb6bd04131d860d1f4953104e91f17"
    ),
    MessageName("context.metadata_changed"): PersistedStructure(
        digest="005712fa754bb30df197c7117351eb3564dade3ea4f9928a8b2894a42f817825"
    ),
    MessageName("context.opened"): PersistedStructure(
        digest="652df8c93565508d1589e54f1433a3e3c54c2d2fe5ab794666b9ea32d15a7436"
    ),
    MessageName("context.reclaim_archived"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"
    ),
    MessageName("context.reopened"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"
    ),
    MessageName("context.creation_activated"): PersistedStructure(
        digest="c80e68bb256de574a4355c012ef8235e0e319cde0c0c01b04905bd6f6a28a376"
    ),
}
