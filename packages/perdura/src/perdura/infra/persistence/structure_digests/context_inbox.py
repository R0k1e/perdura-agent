"""Reviewed persisted shapes of the Context inbox rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "input": PersistedStructure(
        digest="1093ccf0384a920653f240ddd84693ec54281a5dbc62d25d8ca2145a127544bf"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("context.input_routed"): PersistedStructure(
        digest="67b4952175658e5b1f8195a0da268957585260d4ebd5870c367622b8e5f0f9de"  # pragma: allowlist secret
    ),
    MessageName("context.conversation_input_assigned"): PersistedStructure(
        digest="c57fd942187b31cd1d3136abfd5a9c58bc5bb1fcddb68e16d79f0fea0d08b14e"
    ),
    MessageName("inbox.input_unreadable"): PersistedStructure(
        digest="d2cc411cb9299abe95f7290230577543a574455120b9e2926b8126afe45ffbf2"  # pragma: allowlist secret
    ),
    MessageName("context.message_received"): PersistedStructure(
        digest="2224f63441879767fbc0521f143d144ace7992ce873df5bdbb20c1e8bbcff3e7"
    ),
}
