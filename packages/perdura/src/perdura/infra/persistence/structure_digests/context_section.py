"""Reviewed persisted shapes of the Context section rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "sections": PersistedStructure(
        digest="369a22acd70216f9c3dc4fa1a07ba1fd744b5ddd637f66fffb6ca4d99b6dc316"  # pragma: allowlist secret
    ),
    "section_entry": PersistedStructure(
        digest="f59f93dbbb5214863beb7a4ba488bf5c7b30d65a851a4ed32551dcd25e740eca"  # pragma: allowlist secret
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
