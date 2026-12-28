"""Reviewed persisted shapes of the Context section rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "sections": PersistedStructure(
        digest="f0f2e8472e64f6244ecac62190fe05e8653be760827c73654e8b33f522a878b1"  # pragma: allowlist secret
    ),
    "section_entry": PersistedStructure(
        digest="289337015b6a757507fe43481282e700ef0ec5d7ef575d084d073fe57879782f"  # pragma: allowlist secret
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
