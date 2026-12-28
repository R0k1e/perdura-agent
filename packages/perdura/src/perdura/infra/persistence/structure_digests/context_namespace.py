"""Reviewed persisted shapes of the Context namespace rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "namespace": PersistedStructure(
        digest="88b1e7ce35d982637b1fa154a506c7d2585c0361043b3262be916be73c485fa8"  # pragma: allowlist secret
    ),
    "namespace_view": PersistedStructure(
        digest="17e82f22d75e7b8d4b033b85f1681a3cb3b462d2f4de5a36d9078ab6da694563"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("code_run.namespace_observed"): PersistedStructure(
        digest="85a2130dfd5803b0a400214595d42bdeb97b63ddad9f557cd8e1e24ea3903319"  # pragma: allowlist secret
    ),
}
