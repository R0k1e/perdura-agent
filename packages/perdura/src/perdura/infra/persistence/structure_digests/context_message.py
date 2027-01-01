"""Reviewed persisted shapes of the Context message rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "message": PersistedStructure(
        digest="f0c252d3714d3cdd467b816c21fefdc3523db6d72dfee29e91074da6d39906e2"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("communication.message_posted"): PersistedStructure(
        digest="2f165b44694d8453179077be1305bddf4cf86bf232b3019efd72aa08b9f5cbdf"  # pragma: allowlist secret
    ),
}
