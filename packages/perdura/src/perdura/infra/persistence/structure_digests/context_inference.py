"""Reviewed persisted shapes of the Context inference rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "inference": PersistedStructure(
        digest="940eccf1aa6abbf9ef5a29b1a7c0bc9b3c7274a6cbe5eb637185ebf4efa8a893"  # pragma: allowlist secret
    ),
    "note": PersistedStructure(
        digest="3b6c403807007cd880971f0d27729349c86af9ebffa7833aba18b9f4805bbbc5"  # pragma: allowlist secret
    ),
    "turn": PersistedStructure(
        digest="7c71219b0f73d7c809eed3c68a186dfe70f7c9fccd3272cf69fe8e5e50d5486f"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("inference.admitted"): PersistedStructure(
        digest="940eccf1aa6abbf9ef5a29b1a7c0bc9b3c7274a6cbe5eb637185ebf4efa8a893"  # pragma: allowlist secret
    ),
    MessageName("inference.terminated"): PersistedStructure(
        digest="8db524e39daff8f087c74d015ef150c7bc0c01902cbe694fd4e86c3ebc02e9fc"  # pragma: allowlist secret
    ),
    MessageName("inference.reply_recorded"): PersistedStructure(
        digest="8d00f1f253a252a92c2ab2058ff9df89ca07846cf4db6cc1d955eac7d550fb95"  # pragma: allowlist secret
    ),
    MessageName("inference.prompt_recorded"): PersistedStructure(
        digest="40af49d5c5f2ba132eef05a9710d1069371ce429210c11257106fbd087584b03"  # pragma: allowlist secret
    ),
    MessageName("inference.context_full"): PersistedStructure(
        digest="2f203993ae11329d0048473dba97129a8c2b8c566f6331e4b912b9b251a6bf9e"  # pragma: allowlist secret
    ),
    MessageName("inference.request_recorded"): PersistedStructure(
        digest="1b14caaaa255e7797861df75004cd4f7fa91b3ab11d28d4d0d4213cb881afec9"  # pragma: allowlist secret
    ),
    MessageName("context.inference_skill_activated"): PersistedStructure(
        digest="28ef2a12caefc8a25e23b233d7de4c15e177995a70c56d6e9c06bc0ad0b713b5"  # pragma: allowlist secret
    ),
    MessageName("context.inference_skill_deactivated"): PersistedStructure(
        digest="7fa61252d35e324a6b72b6fbac32bf17983475596b554acc148f32f1a82ea4f6"  # pragma: allowlist secret
    ),
}
