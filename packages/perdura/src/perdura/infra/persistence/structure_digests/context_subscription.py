"""Reviewed persisted shapes of the Context subscription partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_SUBSCRIPTION: PersistedStructure(
        digest="a7186a51643f29b7f04b016fb0d96094bbd3fb5785e602187ed7287923ea7818"  # pragma: allowlist secret
    ),
    MessageName("event.fired"): PersistedStructure(
        digest="656d3de959714fd1f0d0314ccfbbd96507b37e9d76953a9fc9b89818089fa82c"
    ),
    MessageName("event.source_condition_failed"): PersistedStructure(
        digest="89738b180dc8fa6c8be0f297d7519d0feda7340b32ccb7df07b82bf17437776b"
    ),
    MessageName("event.timer_missed"): PersistedStructure(
        digest="5cc9d5af84cef5d1336376fdd786ff80ad5653db46ddf28a61ddbae9e7a28131"  # pragma: allowlist secret
    ),
    MessageName("event.source_item_refused"): PersistedStructure(
        digest="21ab18d9bd03e6863831edd90c609ef33cc846e2f83d67613a9e60c63df9fe4d"  # pragma: allowlist secret
    ),
    MessageName("event.source_restored"): PersistedStructure(
        digest="69f70d0e885c62cf883663855e2119cbb98310493439b832d32767f8425d2c3a"  # pragma: allowlist secret
    ),
    MessageName("event.source_unavailable"): PersistedStructure(
        digest="53fe88861f54b30c325d6b564ef3845509a9cd1a757fabd47e551609576eb20e"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_cancelled"): PersistedStructure(
        digest="f78e03deda291509776bef7775950c9f26d0c2a241d3d3fd9b8398e354d91a55"
    ),
    MessageName("event.subscription_registered"): PersistedStructure(
        digest="c3121c83a46366457aa1eda2ca48d6000bc1e44c9ea3fbebca3fb6443e549414"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_resumed"): PersistedStructure(
        digest="f78e03deda291509776bef7775950c9f26d0c2a241d3d3fd9b8398e354d91a55"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_updated"): PersistedStructure(
        digest="8e5f2b60bec87b7123ef0b28ce5e0c841ee54ef410e6125082456b478b535d30"  # pragma: allowlist secret
    ),
    MessageName("schedule.cancelled"): PersistedStructure(
        digest="190b4cc397e19c24a3bd3014590975e6c3fabace88a4f57d8fc18e78e6494e5b"
    ),
    MessageName("schedule.fired"): PersistedStructure(
        digest="ac97ae0371a5952cd45bf77d4b96186c6c888dc00b234173b4f5a2540bcc81fd"
    ),
    MessageName("schedule.registered"): PersistedStructure(
        digest="8c2fa9c9a20dcf66ef020a80765937c7b861684eaa100231a577590308d5876a"
    ),
}
