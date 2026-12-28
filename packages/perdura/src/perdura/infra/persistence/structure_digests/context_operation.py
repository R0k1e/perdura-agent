"""Reviewed persisted shapes of the Context operation rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "delivery_breaker": PersistedStructure(
        digest="a1ea34251402a2df8b47ca65da574efb6042162ff97366fb8bb02cf90a510cfa"  # pragma: allowlist secret
    ),
    "operation": PersistedStructure(
        digest="e7ba4628d7992d6a5090db20df6a2d1a32d8faa1630ed15908fb6f6bcaf2c871"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("handle.ready"): PersistedStructure(
        digest="530a0f118c53f04a1ecaeb7a08967fc610bc74d6156e4eb30f9aa5c3e0161b6c"
    ),
    MessageName("observation.show"): PersistedStructure(
        digest="4ac7f1f2f2aab49b95d05f852b44d1810e47df57709da9bab5fd5b535db002b9"
    ),
    MessageName("syscall.authorization_noted"): PersistedStructure(
        digest="3f0f9b3e6a29647ba317069853ab2d62c85cea48ecd611c61e87a7cf2863a821"
    ),
    MessageName("syscall.cancelled"): PersistedStructure(
        digest="19f0f7cebc3bc9a7c6fd548f59383e8aaa14605f46a5f6d2470bdc3083cd36d6"
    ),
    MessageName("syscall.execution_started"): PersistedStructure(
        digest="6facc200b017c5b63cc5c8c62fefc026f38869f1bd4129deac15dfd18759ba53"
    ),
    MessageName("syscall.failed"): PersistedStructure(
        digest="19f0f7cebc3bc9a7c6fd548f59383e8aaa14605f46a5f6d2470bdc3083cd36d6"
    ),
    MessageName("syscall.outcome_unknown"): PersistedStructure(
        digest="19f0f7cebc3bc9a7c6fd548f59383e8aaa14605f46a5f6d2470bdc3083cd36d6"
    ),
    MessageName("syscall.postponed"): PersistedStructure(
        digest="99e43a295ab740c84190e5a54003e93bb03ff53bf9a8f8fdd002a41341a90098"
    ),
    MessageName("syscall.queued"): PersistedStructure(
        digest="9f7e503062556534f2b8b542ed3cee41d530aeb6b78ac89cfbc72ec8f9ffe00f"
    ),
    MessageName("syscall.requested"): PersistedStructure(
        digest="35e5ec332b90069dc10fde4204d44a49a2cfee6a8c7b0833c61887bb595fd524"
    ),
    MessageName("syscall.succeeded"): PersistedStructure(
        digest="19f0f7cebc3bc9a7c6fd548f59383e8aaa14605f46a5f6d2470bdc3083cd36d6"
    ),
    MessageName("syscall.timed_out"): PersistedStructure(
        digest="19f0f7cebc3bc9a7c6fd548f59383e8aaa14605f46a5f6d2470bdc3083cd36d6"
    ),
}
