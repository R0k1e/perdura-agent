"""Reviewed persisted shapes of the Context work partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_DELEGATION: PersistedStructure(
        digest="b0b9bc5e3e4fc9a9638608c36b7b8c073c15732b0fc8ba925c7fb0af974b80e2"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_RESULT_STORE: PersistedStructure(
        digest="3de8e1e03189342366be7d035824294b3c3e9b7fbc7a1e82d45dcd9ac85da3fe"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_WORK_ITEM: PersistedStructure(
        digest="c92331c80c6eafb234cece92571034e41642a79d87f350344b50ab11df1f61c3"
    ),
    MessageName("work.delegated"): PersistedStructure(
        digest="b6eede1fc7b80eb9746932944d3263f3300afe95484eae525f5cd4f300805f91"  # pragma: allowlist secret
    ),
    MessageName("work.delegation_settled"): PersistedStructure(
        digest="40cc15070b996338b767c654676e937c712f5659279eaed66d4f6e569fcd526c"  # pragma: allowlist secret
    ),
    MessageName("work.delegation_owner_lost"): PersistedStructure(
        digest="73289ca5f5868f064671b1c47849a9ba2ac8d206b9a38e7f3d6c5c72fab9500e"  # pragma: allowlist secret
    ),
    MessageName("work.cancel_requested"): PersistedStructure(
        digest="68509364f57f2727276668c6fb22d81fff6554eedc82d34bd143e7c50f8d2f83"  # pragma: allowlist secret
    ),
    MessageName("work.idle_reminded"): PersistedStructure(
        digest="0253a25cd925d9a2c5dc19ca7364b916cd97fb82e593ad73ea1a7072a20ebf77"  # pragma: allowlist secret
    ),
    MessageName("workspace.handoff"): PersistedStructure(
        digest="9aea765403a5567ca69216e68219db10e7882fcea3c823e303c7b713d86d2568"  # pragma: allowlist secret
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
        digest="b3c9bd10c659644917af4791568f80625e4e9e44fab4993fb048fae091afc2b5"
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
