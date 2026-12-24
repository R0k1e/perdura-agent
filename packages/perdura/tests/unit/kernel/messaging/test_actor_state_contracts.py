from __future__ import annotations

from hashlib import sha256

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorCurrentStateRoot,
    ActorStateDigest,
    ActorStateOwnerId,
    ActorStatePartitionDescriptor,
    ActorStatePayload,
    ActorStateRecordKey,
    ActorStateStoredRecord,
    actor_state_record_key,
    digest_partition_descriptors,
    forgetting_partition_kinds,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStateUpgradeFailed,
    KindedPartitionDeclaration,
    contextual_partition_contract,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ConfigDict


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: str
    label: str = ""


def _key(payload: _Payload) -> ActorStateRecordKey:
    return actor_state_record_key(payload.identity)


def _materialization(
    *,
    payload_json: str,
    record_key: str,
    partition: ActorStatePartition = ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
) -> ActorCurrentStateMaterialization:
    stored = ActorStateStoredRecord(
        partition=partition,
        record_key=ActorStateRecordKey(record_key),
        ordinal=0,
        payload_json=ActorStatePayload(payload_json),
        payload_sha256=ActorStateDigest(
            sha256(payload_json.encode("utf-8")).hexdigest()
        ),
        last_changed_position=LogPosition(1),
    )
    descriptors = (
        ActorStatePartitionDescriptor(
            partition=partition,
            record_count=1,
            last_changed_position=LogPosition(1),
        ),
    )
    return ActorCurrentStateMaterialization(
        root=ActorCurrentStateRoot(
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("context-1"),
            position=LogPosition(1),
            partitions=descriptors,
            root_sha256=digest_partition_descriptors(descriptors),
        ),
        records=(stored,),
    )


def test_current_partition_decodes_and_checks_record_identity() -> None:
    contract = keyed_partition_contract(
        ActorStatePartition.CONTEXT_LEGACY_EXECUTION,
        _Payload,
        _key,
    )

    decoded = contract.decode(
        _materialization(
            payload_json='{"identity":"run-1","label":"first"}',
            record_key="run-1",
        )
    )

    assert decoded.payloads == (_Payload(identity="run-1", label="first"),)


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2", "case_value_3"),
    [
        pytest.param(
            "does not satisfy its payload",
            '{"identity":"run-1","unknown":true}',
            "run-1",
            id="current_partition_rejects_a_payload_with_an_invalid_shape",
        ),
        pytest.param(
            "does not match its record key",
            '{"identity":"run-1"}',
            "run-2",
            id="current_partition_rejects_a_payload_with_a_different_record_key",
        ),
    ],
)
def test_current_partition_rejects_a_payload_with_an_invalid_shape(
    case_value_1: str, case_value_2: str, case_value_3: str
) -> None:
    contract = keyed_partition_contract(
        ActorStatePartition.CONTEXT_LEGACY_EXECUTION, _Payload, _key
    )
    with pytest.raises(ActorStateUpgradeFailed, match=case_value_1):
        contract.decode(
            _materialization(payload_json=case_value_2, record_key=case_value_3)
        )


def test_contextual_partition_preserves_context_in_the_record_key() -> None:
    contract = contextual_partition_contract(
        ActorStatePartition.CONTEXT_DECLARATION,
        _Payload,
        lambda payload: (payload.identity,),
    )

    segment = contract.contextual_segment(
        ("context-1",),
        (_Payload(identity="secret"),),
    )

    assert segment.record_at(0)[0] == actor_state_record_key("context-1", "secret")


def test_singleton_partition_requires_one_record() -> None:
    contract = singleton_partition_contract(
        ActorStatePartition.CONTEXT_METADATA,
        _Payload,
    )
    materialization = _materialization(
        payload_json='{"identity":"singleton"}',
        record_key="singleton",
        partition=ActorStatePartition.CONTEXT_METADATA,
    )

    assert contract.singleton(materialization) == _Payload(identity="singleton")


def test_kinds_of_one_partition_keep_apart_by_their_key() -> None:
    with forgetting_partition_kinds():
        _kinds_keep_apart_by_their_key()


def _kinds_keep_apart_by_their_key() -> None:
    first = keyed_partition_contract(
        ActorStatePartition.CONTEXT_WORK, _Payload, _key, kind="item"
    )
    second = singleton_partition_contract(
        ActorStatePartition.CONTEXT_WORK, _Payload, kind="head"
    )
    declaration = KindedPartitionDeclaration(
        ActorStatePartition.CONTEXT_WORK, (first, second)
    )
    materialization = _materialization(
        payload_json='{"identity":"one"}',
        record_key="item\0one",
        partition=ActorStatePartition.CONTEXT_WORK,
    )

    assert first.key("one") == ActorStateRecordKey("item\0one")
    assert first.payloads(materialization) == (_Payload(identity="one"),)
    assert second.record_keys(materialization) == ()
    assert declaration.kind_of(ActorStateRecordKey("item\0one")) is first
    with pytest.raises(ValueError):
        KindedPartitionDeclaration(ActorStatePartition.CONTEXT_WORK, (first, first))
