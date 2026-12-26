"""Reviewed persisted shapes of the Context metadata rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "context": PersistedStructure(
        digest="cdd46053f56d9d27c28b41e3c761861d96e08597289a33d728409c3d72e8d1b8"  # pragma: allowlist secret
    ),
    "reclaim_archive": PersistedStructure(
        digest="193853ad4855406537a1898d67e2801c0ef78c544018058a05b7b9bfd3bb32bb"  # pragma: allowlist secret
    ),
    "goal_revision": PersistedStructure(
        digest="ee37472e22b01ae92ba8bb3932978bbf05ebb7c2cedd004bf65ac00f87fc034d"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("context.changed"): PersistedStructure(
        digest="15a7d8d9fa2584e71f90161338c678ba4c255ed4d522bad6f780c848f8801cce"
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
    MessageName("context.agent_not_created"): PersistedStructure(
        digest="1b27c616af3b9726d6cc81376844934c312bab55b7e0c272a6a3a61bd39672b4"  # pragma: allowlist secret
    ),
    MessageName("context.creation_activated"): PersistedStructure(
        digest="c80e68bb256de574a4355c012ef8235e0e319cde0c0c01b04905bd6f6a28a376"
    ),
}
