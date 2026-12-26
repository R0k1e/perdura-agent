"""Reviewed persisted shapes of the Context inference rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "inference": PersistedStructure(
        digest="4f609f049ecaf031cfee8630c3c441958095e5806413f2aa1e9e43fd9e6e3e55"  # pragma: allowlist secret
    ),
    "note": PersistedStructure(
        digest="3b6c403807007cd880971f0d27729349c86af9ebffa7833aba18b9f4805bbbc5"  # pragma: allowlist secret
    ),
    "turn": PersistedStructure(
        digest="f82b6f6b908e7438e50edfe474263ce07b78723cc14c13df81b7bff2bba4db0f"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("inference.admitted"): PersistedStructure(
        digest="4f609f049ecaf031cfee8630c3c441958095e5806413f2aa1e9e43fd9e6e3e55"  # pragma: allowlist secret
    ),
    MessageName("inference.terminated"): PersistedStructure(
        digest="8db524e39daff8f087c74d015ef150c7bc0c01902cbe694fd4e86c3ebc02e9fc"  # pragma: allowlist secret
    ),
    MessageName("inference.reply_recorded"): PersistedStructure(
        digest="8d00f1f253a252a92c2ab2058ff9df89ca07846cf4db6cc1d955eac7d550fb95"  # pragma: allowlist secret
    ),
    MessageName("inference.prompt_recorded"): PersistedStructure(
        digest="e2358472af1e67aad26ca2d879c9871285b5ab764d46de5736b0c2efa386a605"  # pragma: allowlist secret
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
