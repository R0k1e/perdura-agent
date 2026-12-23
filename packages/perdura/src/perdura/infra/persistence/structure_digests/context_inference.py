"""Reviewed persisted shapes of the Context inference partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_INFERENCE_TURN: PersistedStructure(
        digest="12ca73eea5dadfbfd08de5b10450274d0ae029cf32afe6745d705fb3210c7f27"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_INFERENCE_ADMISSION: PersistedStructure(
        digest="371e6d26665311d91109e6299d111a74572a12ea05dc5a8817a4c20c34d14171"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_INFERENCE_NOTE: PersistedStructure(
        digest="3b6c403807007cd880971f0d27729349c86af9ebffa7833aba18b9f4805bbbc5"  # pragma: allowlist secret
    ),
    MessageName("inference.admitted"): PersistedStructure(
        digest="371e6d26665311d91109e6299d111a74572a12ea05dc5a8817a4c20c34d14171"  # pragma: allowlist secret
    ),
    MessageName("inference.terminated"): PersistedStructure(
        digest="8db524e39daff8f087c74d015ef150c7bc0c01902cbe694fd4e86c3ebc02e9fc"  # pragma: allowlist secret
    ),
    MessageName("inference.reply_recorded"): PersistedStructure(
        digest="d2dfaebf8ce0f11c55297d8c6938baa6f15d266c32351e4aaeefe4cbdc48d2bd"  # pragma: allowlist secret
    ),
    MessageName("inference.prompt_recorded"): PersistedStructure(
        digest="e2358472af1e67aad26ca2d879c9871285b5ab764d46de5736b0c2efa386a605"  # pragma: allowlist secret
    ),
    MessageName("inference.context_full"): PersistedStructure(
        digest="82714a5f97574eba75db850002bcb1fc87755991d6e793dd1415130a091cd8fc"  # pragma: allowlist secret
    ),
    MessageName("inference.request_recorded"): PersistedStructure(
        digest="f92386266f898de799d0334c2771b5f779fb8269134e8a3d3e9de3c52699cdf5"  # pragma: allowlist secret
    ),
    MessageName("context.inference_skill_activated"): PersistedStructure(
        digest="28ef2a12caefc8a25e23b233d7de4c15e177995a70c56d6e9c06bc0ad0b713b5"  # pragma: allowlist secret
    ),
    MessageName("context.inference_skill_deactivated"): PersistedStructure(
        digest="7fa61252d35e324a6b72b6fbac32bf17983475596b554acc148f32f1a82ea4f6"  # pragma: allowlist secret
    ),
}
