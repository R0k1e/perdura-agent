"""Reviewed persisted shapes of the Context work rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "work_item": PersistedStructure(
        digest="7e7dc0900155aaeb12bd5c2f4e5a1ff64602f42fda11875649f703164b6193f8"  # pragma: allowlist secret
    ),
    "work_terminal": PersistedStructure(
        digest="fe6cc18b424c129e34d469b1e403ca158729250bf4bc351cfcd513323248449b"  # pragma: allowlist secret
    ),
    "delegation": PersistedStructure(
        digest="5691f7417dd4b8450202d65ebd88d3e37b5bc20be0b2e3e4efea843aa2dc4cc1"  # pragma: allowlist secret
    ),
    "result_version": PersistedStructure(
        digest="f155a49f98f1717ef538013f3803f131467ac1969984b6ce221690c59dd7f8ca"  # pragma: allowlist secret
    ),
    "result_publication": PersistedStructure(
        digest="9a0346ea5a159ba55e150db1d12369930266b2e4242c5806bfba44f790f6672d"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("work.delegated"): PersistedStructure(
        digest="b6eede1fc7b80eb9746932944d3263f3300afe95484eae525f5cd4f300805f91"  # pragma: allowlist secret
    ),
    MessageName("work.delegation_settled"): PersistedStructure(
        digest="b1d91534e6e2960abcadd5a2604bc939143b22a5535e80070834e9881617d8eb"  # pragma: allowlist secret
    ),
    MessageName("work.delegation_owner_lost"): PersistedStructure(
        digest="73289ca5f5868f064671b1c47849a9ba2ac8d206b9a38e7f3d6c5c72fab9500e"  # pragma: allowlist secret
    ),
    MessageName("work.delegation_owner_stopped"): PersistedStructure(
        digest="c137eb1b47f8bccb18bdd21dc621121395783a6f6a44163857de702b3fc30d3b"  # pragma: allowlist secret
    ),
    MessageName("work.cancel_requested"): PersistedStructure(
        digest="68509364f57f2727276668c6fb22d81fff6554eedc82d34bd143e7c50f8d2f83"  # pragma: allowlist secret
    ),
    MessageName("work.idle_reminded"): PersistedStructure(
        digest="0253a25cd925d9a2c5dc19ca7364b916cd97fb82e593ad73ea1a7072a20ebf77"  # pragma: allowlist secret
    ),
    MessageName("result.version_published"): PersistedStructure(
        digest="572af82f8dad9d0724f63acec7d4ece0aa4c9e8fd270306fe5d661b9da064c7e"  # pragma: allowlist secret
    ),
    MessageName("context.result_delivered"): PersistedStructure(
        digest="6925297d9c54c8caec1bd89ea7d3559cca50b22bdad71a6073c969e3f573739f"  # pragma: allowlist secret
    ),
    MessageName("work.cancelled"): PersistedStructure(
        digest="da4bcf654abd697f179f171322b79ebc1f88a83e64f7555eeb87a7936412bf80"
    ),
    MessageName("work.completed"): PersistedStructure(
        digest="42a81b21b1e5ae3ebb45684bd2be82b5e33911a7c0b4246fa1a09eeac00b03c3"
    ),
    MessageName("work.created"): PersistedStructure(
        digest="6f8f5df35b83fe266b24ff31df71796a44a166302b1cf5874f02d95ec8236de8"
    ),
    MessageName("work.updated"): PersistedStructure(
        digest="6a9573e95359425e1a888922d0a238aa856a496ccb904931b0eb1e8ef94fadb2"
    ),
    MessageName("work.started"): PersistedStructure(
        digest="5f92bd1b629408218acf1a709e8550b417e808d40065c6614bfe305c8f1b756a"
    ),
}
