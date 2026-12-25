"""Reviewed persisted shapes of the Context subscription rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "subscription": PersistedStructure(
        digest="2a1228b869c6b9bc16388bf04e87da2a9040f3917ecaeaebaaf6d9627aeba6ac"  # pragma: allowlist secret
    ),
    "unavailable_source": PersistedStructure(
        digest="d60148b60e555a6e8219825587de2fd6f44dad486c2681083f93742e9b416ae1"  # pragma: allowlist secret
    ),
    "pending_firing": PersistedStructure(
        digest="ab2e2a620b024f3b4c9899e0b5b0ca023a1effd12c1408f397296bafa97b7d86"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("event.fired"): PersistedStructure(
        digest="29881b046a31022828f50d407ff728d6944a28eaa2cb08973f75cc358c32b7a8"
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
        digest="ed6d1ea94fdb91827cf111039922000a6e0745f600c1784d05bb414eb159226f"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_resumed"): PersistedStructure(
        digest="39c1dbec30bd0e1a05a33db3bee3192a48444773f6894fe85ef59f9b1c93fc72"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_updated"): PersistedStructure(
        digest="d72b6e443b9290539d98cd5acbd5cf70f707a3b66748678ac4215d5cb62ebc7b"  # pragma: allowlist secret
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
