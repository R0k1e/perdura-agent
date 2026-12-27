"""Reviewed persisted shapes of the Context section rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "sections": PersistedStructure(
        digest="1cce70d127e038f1b3c20b51f8aba0bcef2191104a8522e9a04fdd66a8bc32c2"  # pragma: allowlist secret
    ),
    "section_entry": PersistedStructure(
        digest="424ce9314469a0238d44cf063fc89ce88eeff6110fffe5e6a819ea64dcc94573"  # pragma: allowlist secret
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
