"""Reviewed persisted shapes of the Context subscription rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "subscription": PersistedStructure(
        digest="e3b6e7259fde12f097cf15fe1032efe389bdb4b9184112f01d6cbd4a684f3490"  # pragma: allowlist secret
    ),
    "unavailable_source": PersistedStructure(
        digest="d60148b60e555a6e8219825587de2fd6f44dad486c2681083f93742e9b416ae1"  # pragma: allowlist secret
    ),
    "event_action": PersistedStructure(
        digest="656800f0651fae82a9583ed3a92f33c4fa24d62b2e8db1d22408a33f0d8235ee"  # pragma: allowlist secret
    ),
    "event_occurrence": PersistedStructure(
        digest="238b85e36c278aca1efaed8764bc0900a933957ccdc1c5207994a2099ae00d66"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("event.fired"): PersistedStructure(
        digest="95fadd8d447dd1b094c3419d042eb4d799811fec7d68b9cfbcd113cc916f3c88"
    ),
    MessageName("event.source_condition_failed"): PersistedStructure(
        digest="f78e03deda291509776bef7775950c9f26d0c2a241d3d3fd9b8398e354d91a55"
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
        digest="6ed5d8e90b67a47ae01fcce7d320d16db189a5b9f1f1410465e0f3a995d3a869"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_resumed"): PersistedStructure(
        digest="39c1dbec30bd0e1a05a33db3bee3192a48444773f6894fe85ef59f9b1c93fc72"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_updated"): PersistedStructure(
        digest="522824b59d5bdf1aedf3a491252b26f3b6fb7a7e2c8738ccb00ea651168d76aa"  # pragma: allowlist secret
    ),
    MessageName("schedule.cancelled"): PersistedStructure(
        digest="190b4cc397e19c24a3bd3014590975e6c3fabace88a4f57d8fc18e78e6494e5b"
    ),
    MessageName("schedule.fired"): PersistedStructure(
        digest="ac97ae0371a5952cd45bf77d4b96186c6c888dc00b234173b4f5a2540bcc81fd"
    ),
    MessageName("schedule.registered"): PersistedStructure(
        digest="3e86ce67958f040e872a40c765ef81075d102428669d07b781457722715ca6c1"
    ),
}
