"""Reviewed persisted shapes of the Context section rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "sections": PersistedStructure(
        digest="1bdfb2232c887eddd6920f220a682ad8cc9e8c058dc8da1728fb6d65b231070a"  # pragma: allowlist secret
    ),
    "section_entry": PersistedStructure(
        digest="31361d501d75ff0e64f0463eb5ce7132e4b3393206a9802a0abf6224ae8ac014"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("context.edited"): PersistedStructure(
        digest="0349ec741bead039efef2fafa46933cc3bb469f434640ab27f7263e9e1c83da1"  # pragma: allowlist secret
    ),
    MessageName("context.maintenance_requested"): PersistedStructure(
        digest="9c83ec9fcd8fe6cbafa8d1fdcc761460cd1504fed227d4545d167f0e75056317"  # pragma: allowlist secret
    ),
}
