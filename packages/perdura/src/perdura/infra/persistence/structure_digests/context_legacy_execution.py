"""Reviewed persisted shapes of the Context legacy execution partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_LEGACY_EXECUTION: PersistedStructure(
        digest="ed026333ccbd826468bd65b73b31157cc2e318f0a74421acae23cffc9fd8867b"  # pragma: allowlist secret
    ),
    MessageName("context.maintenance.history_committed"): PersistedStructure(
        digest="734d77f5af24c48131d48dbdd1c1735b2f69af67f074fdf9275c26357b5e0e43"  # pragma: allowlist secret
    ),
    MessageName("context.steps_carried"): PersistedStructure(
        digest="dcbe42412f3c5c84e41b25c53e3eb1d4abaa432f6259f16266abf799ced6f468"  # pragma: allowlist secret
    ),
    MessageName("run.admitted"): PersistedStructure(
        digest="c3a1141e4bce715d810cbb8ceea39270af34168a399c899f67b5f9701626b996"  # pragma: allowlist secret
    ),
    MessageName("run.cancel_requested"): PersistedStructure(
        digest="c3a1141e4bce715d810cbb8ceea39270af34168a399c899f67b5f9701626b996"  # pragma: allowlist secret
    ),
    MessageName("run.compression_requested"): PersistedStructure(
        digest="c44d7df56dea774e0c97c1b7f2a7831e4a9219509db64d447ab7c2304efba32f"
    ),
    MessageName("run.context_budget_unrelievable"): PersistedStructure(
        digest="5d2aaa4ea4d3225040a13c6fa484067a7f810d153696607ae19f0d235d86b006"
    ),
    MessageName("run.failed"): PersistedStructure(
        digest="c3a1141e4bce715d810cbb8ceea39270af34168a399c899f67b5f9701626b996"  # pragma: allowlist secret
    ),
    MessageName("run.maintenance_requested"): PersistedStructure(
        digest="2d4c86c1fdc9d44cfd13e715023e8ae64d62ba9ddb18eaecd19aea8abf9ed8f6"
    ),
    MessageName("run.named"): PersistedStructure(
        digest="d9d910ce00cfe9b0cc4459a442dfe948f4caa479c003f21764722705535c8c35"
    ),
    MessageName("run.opening_brief"): PersistedStructure(
        digest="bac19f63af0efaf5314f8ab583c13bdb4020199be05b6396dc33f9c88d4c2333"
    ),
    MessageName("run.pause_requested"): PersistedStructure(
        digest="c3a1141e4bce715d810cbb8ceea39270af34168a399c899f67b5f9701626b996"  # pragma: allowlist secret
    ),
    MessageName("run.skill_activated"): PersistedStructure(
        digest="b7019d8872c2b5b53f6449a9be6575f67d01901e5d4186cca57ccc467ce3eae4"
    ),
    MessageName("run.skill_deactivated"): PersistedStructure(
        digest="753540bf41a5fea64910b9d698d84f2f18a47a8c8f54067adf195257282f4012"
    ),
    MessageName("run.started"): PersistedStructure(
        digest="85fe4c72bbedd972c195d8b2ddc8601d68e7a8ec1793343a65963fb448d02378"  # pragma: allowlist secret
    ),
    MessageName("step.check_receipt"): PersistedStructure(
        digest="23fb351f9a9b0f1f91fabe535d131f32730c1ce7e37bdaa68e552ff2ce32a3f3"
    ),
    MessageName("step.exit_recorded"): PersistedStructure(
        digest="428473255f3b207ec565e4e27092015c11b7288dafe6217ad6eb7be09e50f434"  # pragma: allowlist secret
    ),
    MessageName("step.started"): PersistedStructure(
        digest="8ae2f7e2c6b462b776a25c07d07f3486955b779daaf4d08728477993f7975b7f"  # pragma: allowlist secret
    ),
}
