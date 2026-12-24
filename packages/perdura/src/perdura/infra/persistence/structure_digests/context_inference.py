"""Reviewed persisted shapes of the Context inference partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_INFERENCE: PersistedStructure(
        digest="d9dcd5425db580521d3d7aafde1f5b9e3c3b38a87550ccc17768f106943a725a"  # pragma: allowlist secret
    ),
    MessageName("inference.admitted"): PersistedStructure(
        digest="ebfd97336cb138046c6e2fa621903188ef34f61310fc82b63d6644aecd71ce68"  # pragma: allowlist secret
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
