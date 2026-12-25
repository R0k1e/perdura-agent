"""Reviewed persisted shapes of the Context resource rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "resource": PersistedStructure(
        digest="ef4c5edd079586ad3d43e1dccf51f016b77c611975aab6f304f607cc95b7dcce"  # pragma: allowlist secret
    ),
    "resource_export": PersistedStructure(
        digest="d4253fa7d604e84e0bf76b71db12e14f972dd8373724ad99b3a50a81fa5f6688"  # pragma: allowlist secret
    ),
    "reference": PersistedStructure(
        digest="8f9955b97c75c23c3915a0c11a1db99a82001ccc4f4c102b211393cdcc566c7b"  # pragma: allowlist secret
    ),
    "source_readers": PersistedStructure(
        digest="acc157b38f190411ecc8dced7b47a9ad2d1c55b4c235311d54d5f2c936836610"  # pragma: allowlist secret
    ),
    "source_version_reader": PersistedStructure(
        digest="24dd8a4ae30321307678416abf9f62e6a090da8675aceff558f71874a5173b7d"  # pragma: allowlist secret
    ),
    "grounded_write_version": PersistedStructure(
        digest="bed7a842b8963d369b022297627ced4d17f3e5a346fb63427ef6b6b475eefc8a"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("context.reference_attached"): PersistedStructure(
        digest="8f9955b97c75c23c3915a0c11a1db99a82001ccc4f4c102b211393cdcc566c7b"
    ),
    MessageName("context.reference_unlinked"): PersistedStructure(
        digest="45a8f04a70588ebb9e3a029afa0982c2272e14b1bcb2c48f01d7ff74233b33e2"
    ),
    MessageName("context.resource_exported"): PersistedStructure(
        digest="ddafe525e8c87962fbf2bbb1f8c97ebb9cb51d4a6839d3b0f2a8b30e878fa291"
    ),
    MessageName("context.resource_registered"): PersistedStructure(
        digest="ef4c5edd079586ad3d43e1dccf51f016b77c611975aab6f304f607cc95b7dcce"
    ),
    MessageName("context.resource_removed"): PersistedStructure(
        digest="40d8f01b4512cf976f66f517c7b7b3091a0486d6ca0b1b64c5c3b70d1dd1af9a"
    ),
}
