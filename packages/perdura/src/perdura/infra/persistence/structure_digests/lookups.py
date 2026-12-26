"""Reviewed definitions of what the rows of each kind are found by.

A changed digest needs a step that gives the rows of earlier stores their new
lookups.
"""

from __future__ import annotations

from perdura.infra.persistence.structure_digests.structure import PersistedStructure

CONTEXT_LOOKUPS: dict[str, PersistedStructure] = {
    "section_entry": PersistedStructure(
        digest="72d3f25d02f70e217ddf020817617fc6be7dec6b92f13577564189050f1da821"  # pragma: allowlist secret
    ),
    "namespace_view": PersistedStructure(
        digest="c28d28fe9cef8e68cd85396e4a48aa9431ce85149f64e926ac760e801b5727a0"  # pragma: allowlist secret
    ),
    "membership": PersistedStructure(
        digest="13c51f2c3a30031b9858b5e53fba82e563bfc15d2563d8c227be5cc1075a9629"  # pragma: allowlist secret
    ),
    "message": PersistedStructure(
        digest="d272259cdb475abb993a2eea6d7bea37b86d4e232e716527ab1a37168d680727"  # pragma: allowlist secret
    ),
    "input": PersistedStructure(
        digest="d8b7e1eea8c26721cc3145e1bb8c938935b9e448b478fb62c3ef3a46153a4808"  # pragma: allowlist secret
    ),
    "inference": PersistedStructure(
        digest="f5424930329a04c80faa2753fc8efd2b0c957b9ed430a06dd7dea9686248dfc4"  # pragma: allowlist secret
    ),
    "turn": PersistedStructure(
        digest="008423e147e522f246ed6b5653ae57ebe465bd293894357dd1a43315ef8142cb"  # pragma: allowlist secret
    ),
    "code_run_claim": PersistedStructure(
        digest="fb7cbf5af5b1105b3a81e19cac98911333b92691effc2d822b880a81f49d4437"  # pragma: allowlist secret
    ),
    "code_run_settlement": PersistedStructure(
        digest="d239cc53cd9e41a9cfbb701940455d7c8c82272ba411f64599b0bb2152992d16"  # pragma: allowlist secret
    ),
    "code_run_record": PersistedStructure(
        digest="3f8cdba2c9b55a5fe9552f71b6fe0c0516962d664161f925000902c89e0503ad"  # pragma: allowlist secret
    ),
    "code_run_archive": PersistedStructure(
        digest="545c166cf2c9d995d3c70458f4f520a3c241e2bc17c986f100fcb03d286c9661"  # pragma: allowlist secret
    ),
    "operation": PersistedStructure(
        digest="dad6e6754070c105f20a600128741dd2a94b5e852dd3fb24e8e513290b9be1c2"  # pragma: allowlist secret
    ),
    "work_item": PersistedStructure(
        digest="ab4606b3dd99e4a5a249e04b6bc1da6199b171cfab6b5b34342811f8240d661c"  # pragma: allowlist secret
    ),
    "work_terminal": PersistedStructure(
        digest="eabad21101387f7a0671b7f98298c506e399a0dcd1a3a9655edada07ab7c8edf"  # pragma: allowlist secret
    ),
    "delegation": PersistedStructure(
        digest="feb16b02170c22b37724ea39e01bb1daa7d3534eff9c09b90e03b5711e09d383"  # pragma: allowlist secret
    ),
    "result_version": PersistedStructure(
        digest="21a91c08d0bdf16b73c320bd266a764d5c7673594d1dc7790c6b9733087beb7e"  # pragma: allowlist secret
    ),
    "result_publication": PersistedStructure(
        digest="5f4c8a079a59cb4e8559f7515165d64ad24e991bfad8439bd05bac1027e59982"  # pragma: allowlist secret
    ),
    "subscription": PersistedStructure(
        digest="ac5808d9ed37d52c0f8e839f0a21b5a08ab48057cc6cdebe9e93b4bcdb840848"  # pragma: allowlist secret
    ),
    "event_occurrence": PersistedStructure(
        digest="d6d10e9e55471bdfe3839bf522e496eba2a33412b7e3ddb262a8dad41136642d"  # pragma: allowlist secret
    ),
}

INSTANCE_LOOKUPS: dict[str, PersistedStructure] = {}

__all__ = ["CONTEXT_LOOKUPS", "INSTANCE_LOOKUPS"]
