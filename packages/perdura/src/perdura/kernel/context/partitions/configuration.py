"""Content-addressed execution configurations and their parts."""

from __future__ import annotations

from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import (
    UnreadRunConfiguration,
    configuration_digest,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionContract,
    ActorStatePartitionDeclaration,
    KindedPartitionDeclaration,
    adapted_partition_contract,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import (
    ActorStatePartitionProjection,
    KeptRecord,
    PartitionSegment,
)
from perdura.kernel.run.configuration_parts import (
    RunConfigurationPart,
    StoredRunConfiguration,
    configuration_parts,
    stored_configuration,
    stored_configuration_digest,
)
from pydantic import BaseModel, TypeAdapter

# A record is the whole configuration only where it was written before its long
# fields were kept once; such a record stays as it is.
CONTEXT_RUN_CONFIGURATION: ActorStatePartitionContract[
    ResolvedContext | StoredRunConfiguration
] = adapted_partition_contract(
    ActorStatePartition.CONTEXT_CONFIGURATION,
    ResolvedContext | StoredRunConfiguration,
    TypeAdapter(ResolvedContext | StoredRunConfiguration),
    lambda item: actor_state_record_key(stored_configuration_digest(item)),
    kind="configuration",
    retired="context.run_configuration",
)

CONTEXT_RUN_CONFIGURATION_PART = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CONFIGURATION,
    RunConfigurationPart,
    lambda item: actor_state_record_key(item.sha256),
    kind="part",
    retired="context.run_configuration_part",
)


def _configuration_key(configuration: ResolvedContext) -> ActorStateRecordKey:
    return CONTEXT_RUN_CONFIGURATION.key(configuration_digest(configuration))


def _configuration_segment(state: ContextState) -> PartitionSegment:
    configurations = state.run_configurations()

    def payload(index: int) -> BaseModel:
        configuration = configurations[index]
        if isinstance(configuration, UnreadRunConfiguration):
            return KeptRecord(record_key=_configuration_key(configuration))
        return stored_configuration(configuration)

    return PartitionSegment(
        context=(),
        members=configurations,
        key_at=lambda index: _configuration_key(configurations[index]),
        payload_at=payload,
    )


def _configuration_part_segment(state: ContextState) -> PartitionSegment:
    """The parts the store holds, then those only newer configurations name."""

    stored = state.stored_configurations
    held = {part.record_key for part in stored.parts}
    added = tuple(
        part
        for part in configuration_parts(
            item
            for item in state.run_configurations()
            if configuration_digest(item) not in stored.digests
        )
        if CONTEXT_RUN_CONFIGURATION_PART.key(part.sha256) not in held
    )
    members: tuple[KeptRecord | RunConfigurationPart, ...] = (*stored.parts, *added)

    def key(index: int) -> ActorStateRecordKey:
        member = members[index]
        return (
            member.record_key
            if isinstance(member, KeptRecord)
            else CONTEXT_RUN_CONFIGURATION_PART.key(member.sha256)
        )

    return PartitionSegment(
        context=(),
        members=members,
        key_at=key,
        payload_at=lambda index: members[index],
    )


CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = (
    KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_CONFIGURATION,
        (
            CONTEXT_RUN_CONFIGURATION,
            CONTEXT_RUN_CONFIGURATION_PART,
        ),
    ),
)
_KIND_PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RUN_CONFIGURATION.partition,
        read_segments=lambda state: (_configuration_segment(state),),
    ),
    ActorStatePartitionProjection[ContextState](
        partition=CONTEXT_RUN_CONFIGURATION_PART.partition,
        read_segments=lambda state: (_configuration_part_segment(state),),
    ),
)
PROJECTIONS: tuple[ActorStatePartitionProjection[ContextState], ...] = (
    ActorStatePartitionProjection[ContextState](
        partition=ActorStatePartition.CONTEXT_CONFIGURATION,
        read_segments=lambda state: tuple(
            segment
            for projection in _KIND_PROJECTIONS
            for segment in projection.read_segments(state)
        ),
    ),
)
