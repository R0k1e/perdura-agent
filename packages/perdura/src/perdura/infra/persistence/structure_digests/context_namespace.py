"""Reviewed persisted shapes of the Context namespace rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "namespace": PersistedStructure(
        digest="88b1e7ce35d982637b1fa154a506c7d2585c0361043b3262be916be73c485fa8"  # pragma: allowlist secret
    ),
    "namespace_view": PersistedStructure(
        digest="636e04ebde9dc6cb7daadb37b5b985db69ee19cd04456d3ac34cf8364fe16b06"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("code_run.namespace_observed"): PersistedStructure(
        digest="51b372eb341dc1b107a2d1ad0a5ac30d043655a79f0bffab8ef23c46e627f0fb"  # pragma: allowlist secret
    ),
}
