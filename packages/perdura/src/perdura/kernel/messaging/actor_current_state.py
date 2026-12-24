"""Immutable contracts for atomically materialized Actor current state."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from hashlib import sha256
from typing import NewType, Self

from perdura.abi.notice.message_definition import MessageScope
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .actor_state_partitions import (
    ActorStatePartition,
)
from .json_codec import canonical_model_json

ActorStateOwnerId = NewType("ActorStateOwnerId", str)
ActorStateRecordKey = NewType("ActorStateRecordKey", str)
ActorStatePayload = NewType("ActorStatePayload", str)
ActorStateDigest = NewType("ActorStateDigest", str)
type ActorStatePartitionValues = tuple[
    tuple[ActorStateRecordKey, BaseModel],
    ...,
]

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


class StoredPayloadDamaged(ValueError):
    """The payload of one stored record is not the one its digest was taken of."""

    def __init__(
        self,
        *,
        partition: ActorStatePartition,
        record_key: ActorStateRecordKey,
        expected: ActorStateDigest,
        actual: ActorStateDigest,
    ) -> None:
        self.partition = partition
        self.record_key = record_key
        super().__init__(
            "ActorStateRecordValue.payload_sha256: payload digest mismatch; "
            f"partition={partition.value!r} record_key={record_key!r} "
            f"expected={expected!r} actual={actual!r}"
        )


class ActorStateRecordValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    partition: ActorStatePartition
    record_key: ActorStateRecordKey
    ordinal: int = Field(ge=0)
    payload_json: ActorStatePayload
    payload_sha256: ActorStateDigest

    @classmethod
    def capture(
        cls,
        *,
        partition: ActorStatePartition,
        record_key: ActorStateRecordKey,
        ordinal: int,
        payload: BaseModel,
    ) -> ActorStateRecordValue:
        payload_json = ActorStatePayload(canonical_model_json(payload))
        digest = ActorStateDigest(sha256(payload_json.encode("utf-8")).hexdigest())
        return cls(
            partition=partition,
            record_key=record_key,
            ordinal=ordinal,
            payload_json=payload_json,
            payload_sha256=digest,
        )

    @model_validator(mode="after")
    def _validate_integrity(self) -> Self:
        _require_non_empty(
            str(self.record_key),
            location="ActorStateRecordValue.record_key",
        )
        _require_digest(
            self.payload_sha256,
            location="ActorStateRecordValue.payload_sha256",
        )
        actual = ActorStateDigest(sha256(self.payload_json.encode("utf-8")).hexdigest())
        if actual != self.payload_sha256:
            raise StoredPayloadDamaged(
                partition=self.partition,
                record_key=self.record_key,
                expected=self.payload_sha256,
                actual=actual,
            )
        return self


class ActorStateRecordMove(BaseModel):
    """A stored record that keeps its payload and takes another ordinal.

    Kinds share one partition's ordinals, so a kind that grows moves the
    records of the kinds after it, read or not.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_key: ActorStateRecordKey
    ordinal: int = Field(ge=0)


class ActorStatePartitionDelta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    partition: ActorStatePartition
    record_count: int = Field(ge=0)
    upserts: tuple[ActorStateRecordValue, ...] = ()
    deletes: tuple[ActorStateRecordKey, ...] = ()
    moves: tuple[ActorStateRecordMove, ...] = ()

    @model_validator(mode="after")
    def _validate_delta(self) -> Self:
        upsert_keys = tuple(record.record_key for record in self.upserts)
        if len(upsert_keys) != len(frozenset(upsert_keys)):
            raise ValueError(
                "ActorStatePartitionDelta.upserts: duplicate record key; "
                f"partition={self.partition.value!r} keys={upsert_keys!r}"
            )
        if len(self.deletes) != len(frozenset(self.deletes)):
            raise ValueError(
                "ActorStatePartitionDelta.deletes: duplicate record key; "
                f"partition={self.partition.value!r} keys={self.deletes!r}"
            )
        moved = tuple(move.record_key for move in self.moves)
        if len(moved) != len(frozenset(moved)) or frozenset(moved) & (
            frozenset(upsert_keys) | frozenset(self.deletes)
        ):
            raise ValueError(
                "ActorStatePartitionDelta.moves: a moved record is moved once and "
                f"neither written nor deleted; partition={self.partition.value!r}"
            )
        overlap = frozenset(upsert_keys) & frozenset(self.deletes)
        if overlap:
            raise ValueError(
                "ActorStatePartitionDelta: one record cannot be upserted and "
                "deleted; "
                f"partition={self.partition.value!r} overlap={sorted(overlap)!r}"
            )
        for record in self.upserts:
            if record.partition is not self.partition:
                raise ValueError(
                    "ActorStatePartitionDelta.upserts: record partition mismatch; "
                    f"delta_partition={self.partition.value!r} "
                    f"record_partition={record.partition.value!r} "
                    f"record_key={record.record_key!r}"
                )
        return self


class ActorStateCommitPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: MessageScope
    owner_id: ActorStateOwnerId
    expected_position: LogPosition
    resulting_position: LogPosition
    required_partitions: tuple[ActorStatePartition, ...]
    partition_deltas: tuple[ActorStatePartitionDelta, ...]

    @model_validator(mode="after")
    def _validate_plan(self) -> Self:
        _require_non_empty(
            str(self.owner_id),
            location="ActorStateCommitPlan.owner_id",
        )
        if self.resulting_position <= self.expected_position:
            raise ValueError(
                "ActorStateCommitPlan.resulting_position: expected an advancing "
                "position; "
                f"expected_position={self.expected_position} "
                f"resulting_position={self.resulting_position}"
            )
        canonical_required = tuple(
            sorted(frozenset(self.required_partitions), key=lambda item: item.value)
        )
        if canonical_required != self.required_partitions:
            raise ValueError(
                "ActorStateCommitPlan.required_partitions: expected one sorted "
                "closed partition set; "
                f"actual={[item.value for item in self.required_partitions]!r}"
            )
        changed = tuple(delta.partition for delta in self.partition_deltas)
        if len(changed) != len(frozenset(changed)):
            raise ValueError(
                "ActorStateCommitPlan.partition_deltas: duplicate partition; "
                f"partitions={[item.value for item in changed]!r}"
            )
        if tuple(sorted(changed, key=lambda item: item.value)) != changed:
            raise ValueError(
                "ActorStateCommitPlan.partition_deltas: expected sorted "
                f"partitions; actual={[item.value for item in changed]!r}"
            )
        unexpected = frozenset(changed) - frozenset(self.required_partitions)
        if unexpected:
            raise ValueError(
                "ActorStateCommitPlan.partition_deltas: partition is outside "
                "the required catalog; "
                f"unexpected={sorted(item.value for item in unexpected)!r}"
            )
        return self


class ActorStateInitialPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: MessageScope
    owner_id: ActorStateOwnerId
    required_partitions: tuple[ActorStatePartition, ...]
    partition_deltas: tuple[ActorStatePartitionDelta, ...]

    @model_validator(mode="after")
    def _validate_initial_plan(self) -> Self:
        _require_non_empty(
            str(self.owner_id),
            location="ActorStateInitialPlan.owner_id",
        )
        canonical_required = tuple(
            sorted(frozenset(self.required_partitions), key=lambda item: item.value)
        )
        if canonical_required != self.required_partitions:
            raise ValueError(
                "ActorStateInitialPlan.required_partitions: expected one sorted "
                f"closed set; actual={self.required_partitions!r}"
            )
        changed = tuple(delta.partition for delta in self.partition_deltas)
        if changed != self.required_partitions:
            raise ValueError(
                "ActorStateInitialPlan.partition_deltas: every initial partition "
                "must have exactly one ordered delta; "
                f"required={[item.value for item in self.required_partitions]!r} "
                f"actual={[item.value for item in changed]!r}"
            )
        return self


class ActorStatePartitionDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    partition: ActorStatePartition
    record_count: int = Field(ge=0)
    last_changed_position: LogPosition


class ActorStateStoredRecord(ActorStateRecordValue):
    last_changed_position: LogPosition


class ActorCurrentStateRoot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: MessageScope
    owner_id: ActorStateOwnerId
    position: LogPosition
    partitions: tuple[ActorStatePartitionDescriptor, ...]
    root_sha256: ActorStateDigest

    @model_validator(mode="after")
    def _validate_root(self) -> Self:
        expected_order = tuple(
            sorted(self.partitions, key=lambda item: item.partition.value)
        )
        if expected_order != self.partitions:
            raise ValueError(
                "ActorCurrentStateRoot.partitions: descriptors must be ordered; "
                f"actual={[item.partition.value for item in self.partitions]!r}"
            )
        partition_names = tuple(item.partition for item in self.partitions)
        if len(partition_names) != len(frozenset(partition_names)):
            raise ValueError(
                "ActorCurrentStateRoot.partitions: duplicate descriptor; "
                f"partitions={[item.value for item in partition_names]!r}"
            )
        expected_digest = digest_partition_descriptors(self.partitions)
        if expected_digest != self.root_sha256:
            raise ValueError(
                "ActorCurrentStateRoot.root_sha256: descriptor digest mismatch; "
                f"expected={self.root_sha256!r} actual={expected_digest!r}"
            )
        return self


class ActorStatePartialPartition(BaseModel):
    """A partition of which a read left some records unread on purpose.

    `record_keys` are the keys of all its records, in stored order, for a
    partition whose readers find a record by its position. A partition whose
    records the store finds by key itself, such as the Messages, names none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    partition: ActorStatePartition
    record_keys: tuple[ActorStateRecordKey, ...]


class ActorCurrentStateMaterialization(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    root: ActorCurrentStateRoot | None
    records: tuple[ActorStateStoredRecord, ...]
    # Partitions whose records this read left out on purpose; their descriptors
    # stay in the root, so the root and its digest are still checked whole.
    omitted_partitions: tuple[ActorStatePartition, ...] = ()
    # Partitions read in part. An absent record of one is found by the read
    # that needs it, so their counts are not checked here.
    partial_partitions: tuple[ActorStatePartialPartition, ...] = ()
    # Derived from the Context message log when its legacy revision partition
    # is absent. This value is not part of the persisted Actor root.
    context_goal_revision: int = Field(default=0, ge=0)
    # The (Context, Step) origins of every Message of a Context whose Messages
    # were read in part, from its Message index; None for any other read.
    message_posting_steps: tuple[tuple[str, str], ...] | None = None

    def records_for_partition(
        self, partition: ActorStatePartition
    ) -> tuple[ActorStateStoredRecord, ...]:
        """Locate a single partition in the validated partition/ordinal order."""
        records = self.records
        first = bisect_left(records, partition.value, key=_record_partition_name)
        last = bisect_right(
            records, partition.value, lo=first, key=_record_partition_name
        )
        return records[first:last]

    def record_keys(
        self, partition: ActorStatePartition
    ) -> tuple[ActorStateRecordKey, ...]:
        """The keys of every record of a partition, read or not."""
        for partial in self.partial_partitions:
            if partial.partition is partition:
                return partial.record_keys
        return tuple(
            record.record_key for record in self.records_for_partition(partition)
        )

    @model_validator(mode="after")
    def _validate_materialization(self) -> Self:
        if self.root is None:
            if self.records:
                raise ValueError(
                    "ActorCurrentStateMaterialization.records: records require "
                    f"a root; record_count={len(self.records)}"
                )
            if self.omitted_partitions:
                raise ValueError(
                    "ActorCurrentStateMaterialization.omitted_partitions: "
                    "omitted partitions require a root"
                )
            return self
        omitted = frozenset(self.omitted_partitions)
        if tuple(
            sorted(omitted, key=lambda item: item.value)
        ) != self.omitted_partitions or not omitted <= frozenset(
            descriptor.partition for descriptor in self.root.partitions
        ):
            raise ValueError(
                "ActorCurrentStateMaterialization.omitted_partitions: expected "
                "sorted partitions of the root; "
                f"omitted={[item.value for item in self.omitted_partitions]!r}"
            )
        if any(record.partition in omitted for record in self.records):
            raise ValueError(
                "ActorCurrentStateMaterialization.records: a record belongs to "
                "an omitted partition"
            )
        partial = {item.partition for item in self.partial_partitions}
        descriptors = tuple(
            descriptor
            for descriptor in self.root.partitions
            if descriptor.partition not in omitted
            and descriptor.partition not in partial
        )
        partition_order = tuple(
            (record.partition.value, record.ordinal) for record in self.records
        )
        if partition_order != tuple(sorted(partition_order)):
            raise ValueError(
                "ActorCurrentStateMaterialization.records: expected canonical "
                f"partition/ordinal order; actual={partition_order!r}"
            )
        ordinals: dict[ActorStatePartition, list[int]] = {
            descriptor.partition: [] for descriptor in descriptors
        }
        for record in self.records:
            held = ordinals.get(record.partition)
            if held is not None:
                held.append(record.ordinal)
        invalid_counts = tuple(
            (
                descriptor.partition.value,
                descriptor.record_count,
                len(ordinals[descriptor.partition]),
            )
            for descriptor in descriptors
            if len(ordinals[descriptor.partition]) != descriptor.record_count
        )
        if invalid_counts:
            raise ValueError(
                "ActorCurrentStateMaterialization.records: descriptor counts "
                f"do not match records; invalid={invalid_counts!r}"
            )
        invalid_ordinals = tuple(
            (descriptor.partition.value, tuple(ordinals[descriptor.partition]))
            for descriptor in descriptors
            if ordinals[descriptor.partition] != list(range(descriptor.record_count))
        )
        if invalid_ordinals:
            raise ValueError(
                "ActorCurrentStateMaterialization.records: expected one dense "
                "zero-based ordinal sequence per partition; "
                f"invalid={invalid_ordinals!r}"
            )
        extra = frozenset(record.partition for record in self.records) - frozenset(
            descriptor.partition for descriptor in self.root.partitions
        )
        if extra:
            raise ValueError(
                "ActorCurrentStateMaterialization.records: unexpected partition; "
                f"partitions={sorted(item.value for item in extra)!r}"
            )
        ahead = tuple(
            (record.partition.value, str(record.record_key))
            for record in self.records
            if record.last_changed_position > self.root.position
        )
        if ahead:
            raise ValueError(
                "ActorCurrentStateMaterialization.records: record position exceeds "
                f"root; records={ahead!r} root_position={self.root.position}"
            )
        return self


def _record_partition_name(record: ActorStateStoredRecord) -> str:
    return record.partition.value


def digest_partition_rows(
    rows: tuple[tuple[str, int, int], ...],
) -> ActorStateDigest:
    """Digest partition descriptors named by stored text rather than by enum.

    The sole authority for the root digest algorithm.
    """

    material = "\n".join(
        "\0".join(
            (
                partition,
                str(record_count),
                str(last_changed_position),
            )
        )
        for partition, record_count, last_changed_position in rows
    )
    return ActorStateDigest(sha256(material.encode("utf-8")).hexdigest())


def digest_partition_descriptors(
    descriptors: tuple[ActorStatePartitionDescriptor, ...],
) -> ActorStateDigest:
    return digest_partition_rows(
        tuple(
            (
                descriptor.partition.value,
                descriptor.record_count,
                int(descriptor.last_changed_position),
            )
            for descriptor in descriptors
        )
    )


def actor_state_record_key(*parts: str) -> ActorStateRecordKey:
    if not parts:
        raise ValueError("actor_state_record_key: expected at least one identity part")
    for index, part in enumerate(parts):
        _require_non_empty(part, location=f"actor_state_record_key.parts[{index}]")
    escaped = tuple(part.replace("\\", "\\\\").replace("\0", "\\0") for part in parts)
    return ActorStateRecordKey("\0".join(escaped))


def parse_actor_state_record_key(
    record_key: ActorStateRecordKey,
) -> tuple[str, ...]:
    raw_parts = str(record_key).split("\0")
    decoded: list[str] = []
    for raw_part in raw_parts:
        characters: list[str] = []
        index = 0
        while index < len(raw_part):
            character = raw_part[index]
            if character != "\\":
                characters.append(character)
                index += 1
                continue
            following_index = index + 1
            if following_index >= len(raw_part):
                raise ValueError(
                    "parse_actor_state_record_key: trailing escape; "
                    f"record_key={record_key!r} part_index={len(decoded)}"
                )
            following = raw_part[following_index]
            if following == "\\":
                characters.append("\\")
            elif following == "0":
                characters.append("\0")
            else:
                raise ValueError(
                    "parse_actor_state_record_key: unsupported escape; "
                    f"record_key={record_key!r} part_index={len(decoded)} "
                    f"escape={following!r}"
                )
            index += 2
        decoded.append("".join(characters))
    return tuple(decoded)


def singleton_partition_value(value: BaseModel) -> ActorStatePartitionValues:
    return ((actor_state_record_key("singleton"), value),)


def ordered_partition_values(
    values: ActorStatePartitionValues,
) -> ActorStatePartitionValues:
    ordinal_payloads_by_key(values)
    return values


def _require_non_empty(value: str, *, location: str) -> None:
    if value:
        return
    raise ValueError(f"{location}: expected non-empty UTF-8 text; value={value!r}")


def _require_digest(value: ActorStateDigest, *, location: str) -> None:
    raw = str(value)
    if _SHA256_HEX.fullmatch(raw) is not None:
        return
    raise ValueError(
        f"{location}: expected 64 lowercase hexadecimal characters; value={raw!r}"
    )


def ordinal_payloads_by_key(
    values: ActorStatePartitionValues,
) -> dict[ActorStateRecordKey, tuple[int, BaseModel]]:
    result: dict[ActorStateRecordKey, tuple[int, BaseModel]] = {}
    for ordinal, (record_key, payload) in enumerate(values):
        if record_key in result:
            raise ValueError(
                "actor_current_state.ordinal_payloads_by_key: duplicate record "
                f"key; record_key={record_key!r} ordinal={ordinal}"
            )
        result[record_key] = (ordinal, payload)
    return result


__all__ = [
    "ActorCurrentStateMaterialization",
    "ActorCurrentStateRoot",
    "ActorStateCommitPlan",
    "ActorStateDigest",
    "ActorStateInitialPlan",
    "ActorStateOwnerId",
    "ActorStatePartialPartition",
    "ActorStatePartitionDelta",
    "ActorStatePartitionDescriptor",
    "ActorStatePartitionValues",
    "ActorStatePayload",
    "ActorStateRecordKey",
    "ActorStateRecordMove",
    "ActorStateRecordValue",
    "ActorStateStoredRecord",
    "StoredPayloadDamaged",
    "actor_state_record_key",
    "digest_partition_descriptors",
    "digest_partition_rows",
    "ordered_partition_values",
    "ordinal_payloads_by_key",
    "parse_actor_state_record_key",
    "singleton_partition_value",
]
