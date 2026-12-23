"""Reviewed persisted shapes of the Context subscription partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_PENDING_EVENT_FIRING: PersistedStructure(
        digest="05862cef2f1619ff2b150228503dc38232b2e28e3c3e89c725d95d256ed3fbb7"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_EVENT_SUBSCRIPTION: PersistedStructure(
        digest="4642f3aa679f098d891899c2419485f86363bfd9bf708e392775591e4eac3487"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_SCHEDULE: PersistedStructure(
        digest="e5d4667269dca54ad35e0c5529bbfcfa375872168afcd4be019b5afadb160aa5"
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
        digest="89a25a116c83004b7af3d124425b553b3dfc862dd0e3af927829ccdadba4a8eb"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_resumed"): PersistedStructure(
        digest="f78e03deda291509776bef7775950c9f26d0c2a241d3d3fd9b8398e354d91a55"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_updated"): PersistedStructure(
        digest="e1624e7431448c851c61be8652d8c14e99dacccc335336018f77b6d3e5dd7ceb"  # pragma: allowlist secret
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
