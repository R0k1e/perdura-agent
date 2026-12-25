"""Reviewed persisted shapes of the Context namespace rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "namespace": PersistedStructure(
        digest="88b1e7ce35d982637b1fa154a506c7d2585c0361043b3262be916be73c485fa8"  # pragma: allowlist secret
    ),
    "namespace_view": PersistedStructure(
        digest="d847ad693e81bf2d8a3bdc9761be25a435660d9a9e2da095ed7f5f3f60d52baf"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("code_run.namespace_observed"): PersistedStructure(
        digest="d847ad693e81bf2d8a3bdc9761be25a435660d9a9e2da095ed7f5f3f60d52baf"  # pragma: allowlist secret
    ),
}
