"""Reviewed persisted shapes of the Context channel partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_CHANNEL: PersistedStructure(
        digest="6e5d7bd7554db93e94bf3283379178f9326a698f4b021b51933cf97f81dbb5b5"  # pragma: allowlist secret
    ),
    MessageName("communication.channel_closed"): PersistedStructure(
        digest="2f165b44694d8453179077be1305bddf4cf86bf232b3019efd72aa08b9f5cbdf"
    ),
    MessageName("communication.channel_created"): PersistedStructure(
        digest="00dc94812c6a28d0dfa1f471edc1753c876cd1ad00a8a25547de478b51cc7bbf"
    ),
    MessageName("communication.channel_renamed"): PersistedStructure(
        digest="13dfa7b822e9f2f09fc2969d079c8fabaf32cb82ae39e433233f1b9ff672d669"
    ),
    MessageName("communication.endpoint_registered"): PersistedStructure(
        digest="2be276687f0b514425615bd8fdffb1f9f6ae393454e4639c98c15f61fa8aada6"
    ),
    MessageName("communication.endpoint_removed"): PersistedStructure(
        digest="d300d70d4aa860a4443afe848882e3211d7a39289884f0649adf6f96e7cd86a7"
    ),
    MessageName("communication.member_added"): PersistedStructure(
        digest="c5bf3a0617f250aac93d6ab73b4efbc85f21af288f19d7e2e0ebc3e257456565"
    ),
    MessageName("communication.member_removed"): PersistedStructure(
        digest="c5bf3a0617f250aac93d6ab73b4efbc85f21af288f19d7e2e0ebc3e257456565"
    ),
    MessageName("communication.read_cursor_advanced"): PersistedStructure(
        digest="ebea9e46ad9feb1e2c475652f752698bac3885cbed2cb561a3cff715ed55575a"
    ),
}
