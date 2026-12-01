from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorCurrentStateRoot,
    ActorStateOwnerId,
    ActorStatePartitionDescriptor,
    ActorStateRecordValue,
    ActorStateStoredRecord,
    actor_state_record_key,
    digest_partition_descriptors,
)
from perdura.kernel.messaging.actor_state_contracts import adapted_partition_contract
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class _PayloadKind(StrEnum):
    FIRST = "first"
    SECOND = "second"


class _FirstPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[_PayloadKind.FIRST] = _PayloadKind.FIRST
    identity: str


class _SecondPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[_PayloadKind.SECOND] = _PayloadKind.SECOND
    identity: str


type _Payload = Annotated[
    _FirstPayload | _SecondPayload,
    Field(discriminator="kind"),
]


def test_adapted_partition_decoder_validates_discriminated_union_payload() -> None:
    partition = ActorStatePartition.CONTEXT_PERMISSION_RULE
    payload = _SecondPayload(identity="policy-2")
    captured = ActorStateRecordValue.capture(
        partition=partition,
        record_key=actor_state_record_key(payload.identity),
        ordinal=0,
        payload=payload,
    )
    record = ActorStateStoredRecord(
        **captured.model_dump(mode="python"),
        last_changed_position=LogPosition(1),
    )
    descriptor = ActorStatePartitionDescriptor(
        partition=partition,
        record_count=1,
        last_changed_position=LogPosition(1),
    )
    descriptors = (descriptor,)
    materialization = ActorCurrentStateMaterialization(
        root=ActorCurrentStateRoot(
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("context-1"),
            position=LogPosition(1),
            partitions=descriptors,
            root_sha256=digest_partition_descriptors(descriptors),
        ),
        records=(record,),
    )

    contract = adapted_partition_contract(
        partition,
        _Payload,
        TypeAdapter(_Payload),
        lambda item: actor_state_record_key(item.identity),
    )

    assert contract.payloads(materialization) == (payload,)
