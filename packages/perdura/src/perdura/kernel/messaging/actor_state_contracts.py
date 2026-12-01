"""The sole authority for one Actor current-state partition."""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum, unique
from typing import Protocol, Self

from perdura.abi.json import JsonValue
from perdura.abi.notice.message import INTERNAL_REVALIDATION_CONTEXT
from pydantic import BaseModel, ConfigDict, TypeAdapter, model_validator

from .actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateRecordKey,
    ActorStateStoredRecord,
    actor_state_record_key,
    parse_actor_state_record_key,
)
from .actor_state_partitions import ActorStatePartition
from .actor_state_planning import PartitionSegment
from .json_codec import parse_json_value
from .payload_digest import structure_digest

SINGLETON_RECORD_KEY = actor_state_record_key("singleton")


@unique
class ActorStatePartitionCardinality(StrEnum):
    SINGLETON = "singleton"
    KEYED = "keyed"


class ActorStateUpgradeFailed(RuntimeError):
    """One stored record is not valid under the current state contract."""


class ActorStatePartitionDeclaration(Protocol):
    """The payload-agnostic view of one partition contract.

    A registry holds contracts for many payload types, and the contract is
    invariant in that type because it projects record keys from it.
    """

    @property
    def partition(self) -> ActorStatePartition: ...

    @property
    def payload_annotation(self) -> object: ...

    def current_structure_digest(self) -> str: ...

    def decode_record(
        self,
        record: ActorStateStoredRecord,
    ) -> BaseModel: ...


class DecodedPartitionRecords[PayloadT: BaseModel](BaseModel):
    """Every payload of one partition."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    payloads: tuple[PayloadT, ...]


class ActorStatePartitionContract[PayloadT: BaseModel](BaseModel):
    """The complete durable contract for one partition's records."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    partition: ActorStatePartition
    payload_annotation: object
    payload_adapter: TypeAdapter[PayloadT]
    key_projector: Callable[[PayloadT], ActorStateRecordKey] | None = None
    key_tail_projector: Callable[[PayloadT], tuple[str, ...]] | None = None
    cardinality: ActorStatePartitionCardinality

    @model_validator(mode="after")
    def _require_exactly_one_key_projection(self) -> Self:
        projections = (self.key_projector, self.key_tail_projector)
        if sum(projection is not None for projection in projections) == 1:
            return self
        raise ValueError(
            "ActorStatePartitionContract: a partition derives its record key "
            "either wholly from its payload or from a context prefix plus a "
            f"payload tail, never both or neither; partition={self.partition.value!r}"
        )

    def current_structure_digest(self) -> str:
        """Return the digest of this partition's current persisted shape."""

        return structure_digest(self.payload_annotation)

    def records(
        self,
        materialization: ActorCurrentStateMaterialization,
    ) -> tuple[ActorStateStoredRecord, ...]:
        return tuple(
            record
            for record in materialization.records
            if record.partition is self.partition
        )

    def decode(
        self,
        materialization: ActorCurrentStateMaterialization,
    ) -> DecodedPartitionRecords[PayloadT]:
        """Decode and identity-check every record of this partition."""

        payloads: list[PayloadT] = []
        for record in self.records(materialization):
            payloads.append(self.decode_record(record))
        return DecodedPartitionRecords(payloads=tuple(payloads))

    def payloads(
        self,
        materialization: ActorCurrentStateMaterialization,
    ) -> tuple[PayloadT, ...]:
        """Return every payload of this partition, discarding upgrade notices."""

        return self.decode(materialization).payloads

    def singleton(
        self,
        materialization: ActorCurrentStateMaterialization,
    ) -> PayloadT:
        """Return the sole payload of a singleton partition."""

        if self.cardinality is not ActorStatePartitionCardinality.SINGLETON:
            raise ValueError(
                "ActorStatePartitionContract.singleton: partition is keyed; "
                f"partition={self.partition.value!r}"
            )
        payloads = self.payloads(materialization)
        if len(payloads) != 1:
            raise ValueError(
                "ActorStatePartitionContract.singleton: expected exactly one "
                f"record; partition={self.partition.value!r} count={len(payloads)}"
            )
        return payloads[0]

    def segment(self, payloads: tuple[PayloadT, ...]) -> PartitionSegment:
        """Project payloads that carry their whole record key."""

        key_projector = self._require_key_projector()

        return PartitionSegment(
            context=(),
            members=payloads,
            key_at=lambda index: key_projector(payloads[index]),
            payload_at=lambda index: payloads[index],
        )

    def derived_segment[SourceT](
        self,
        context: tuple[str, ...],
        sources: tuple[SourceT, ...],
        payload_of: Callable[[SourceT], PayloadT],
        *,
        key_of: Callable[[SourceT], ActorStateRecordKey],
    ) -> PartitionSegment:
        """Project state objects whose payload is built from each one.

        `context` names every input `payload_of` reads besides the source
        object itself, so two segments that agree on it and hold the same
        source object build the same record.
        """

        return PartitionSegment(
            context=context,
            members=sources,
            key_at=lambda index: key_of(sources[index]),
            payload_at=lambda index: payload_of(sources[index]),
        )

    def contextual_segment(
        self,
        prefix: tuple[str, ...],
        payloads: tuple[PayloadT, ...],
    ) -> PartitionSegment:
        """Project payloads whose record key needs a caller-supplied prefix."""

        return PartitionSegment(
            context=prefix,
            members=payloads,
            key_at=lambda index: actor_state_record_key(
                *prefix, *self._require_key_tail(payloads[index])
            ),
            payload_at=lambda index: payloads[index],
        )

    def singleton_segment[SourceT](
        self,
        source: SourceT,
        payload_of: Callable[[SourceT], PayloadT],
    ) -> PartitionSegment:
        """Project the one state object a singleton partition is built from."""

        if self.cardinality is not ActorStatePartitionCardinality.SINGLETON:
            raise ValueError(
                "ActorStatePartitionContract.singleton_segment: partition is keyed; "
                f"partition={self.partition.value!r}"
            )

        return PartitionSegment(
            context=(),
            members=(source,),
            key_at=lambda _index: SINGLETON_RECORD_KEY,
            payload_at=lambda _index: payload_of(source),
        )

    def _require_key_projector(self) -> Callable[[PayloadT], ActorStateRecordKey]:
        key_projector = self.key_projector
        if key_projector is None:
            raise ValueError(
                "ActorStatePartitionContract: this partition's record key "
                "carries context the payload does not hold; use "
                "contextual_segment; "
                f"partition={self.partition.value!r}"
            )
        return key_projector

    def key_prefix(
        self, record: ActorStateStoredRecord, payload: PayloadT
    ) -> tuple[
        str,
        ...,
    ]:
        """Return the context part of one contextual record key."""

        tail = self._require_key_tail(payload)
        parts = parse_actor_state_record_key(record.record_key)
        if len(parts) <= len(tail) or tuple(parts[len(parts) - len(tail) :]) != tail:
            raise ActorStateUpgradeFailed(
                "ActorStatePartitionContract: payload identity does not match the "
                f"tail of its record key; partition={self.partition.value!r} "
                f"record_key={record.record_key!r} expected_tail={tail!r}"
            )
        return tuple(parts[: len(parts) - len(tail)])

    def _require_matching_record_key(
        self,
        record: ActorStateStoredRecord,
        payload: PayloadT,
    ) -> None:
        key_projector = self.key_projector
        if key_projector is None:
            self.key_prefix(record, payload)
            return
        expected_key = key_projector(payload)
        if record.record_key == expected_key:
            return
        raise ActorStateUpgradeFailed(
            "ActorStatePartitionContract: payload identity does not match its "
            f"record key; partition={self.partition.value!r} "
            f"actual_key={record.record_key!r} expected_key={expected_key!r}"
        )

    def _require_key_tail(self, payload: PayloadT) -> tuple[str, ...]:
        key_tail_projector = self.key_tail_projector
        if key_tail_projector is None:
            raise ValueError(
                "ActorStatePartitionContract: this partition derives its whole "
                f"record key from its payload; partition={self.partition.value!r}"
            )
        return key_tail_projector(payload)

    def decode_record(
        self,
        record: ActorStateStoredRecord,
    ) -> PayloadT:
        stored_value = parse_json_value(record.payload_json)
        return self._validated_payload(record, stored_value)

    def _validated_payload(
        self,
        record: ActorStateStoredRecord,
        value: JsonValue,
    ) -> PayloadT:
        try:
            payload = self.payload_adapter.validate_python(
                value,
                context=INTERNAL_REVALIDATION_CONTEXT,
            )
        except ValueError as error:
            raise ActorStateUpgradeFailed(
                "ActorStatePartitionContract: upgraded record does not satisfy its "
                f"payload model; partition={self.partition.value!r} "
                f"record_key={record.record_key!r} "
                f"reason={type(error).__name__}: {error}"
            ) from error
        self._require_matching_record_key(record, payload)
        return payload


def keyed_partition_contract[ModelT: BaseModel](
    partition: ActorStatePartition,
    payload_model: type[ModelT],
    key_projector: Callable[[ModelT], ActorStateRecordKey],
) -> ActorStatePartitionContract[ModelT]:
    """Declare one keyed partition whose records decode to one model."""

    return ActorStatePartitionContract(
        partition=partition,
        payload_annotation=payload_model,
        payload_adapter=TypeAdapter(payload_model),
        key_projector=key_projector,
        cardinality=ActorStatePartitionCardinality.KEYED,
    )


def adapted_partition_contract[PayloadT: BaseModel](
    partition: ActorStatePartition,
    payload_annotation: object,
    payload_adapter: TypeAdapter[PayloadT],
    key_projector: Callable[[PayloadT], ActorStateRecordKey],
) -> ActorStatePartitionContract[PayloadT]:
    """Declare one keyed partition whose records decode to a discriminated union.

    The annotation is passed beside its adapter because a discriminated union is
    not a class: the adapter decodes, and the annotation is what the structural
    digest walks so a changed discriminator is caught like a changed field.
    """

    return ActorStatePartitionContract(
        partition=partition,
        payload_annotation=payload_annotation,
        payload_adapter=payload_adapter,
        key_projector=key_projector,
        cardinality=ActorStatePartitionCardinality.KEYED,
    )


def contextual_partition_contract[ModelT: BaseModel](
    partition: ActorStatePartition,
    payload_model: type[ModelT],
    key_tail_projector: Callable[[ModelT], tuple[str, ...]],
) -> ActorStatePartitionContract[ModelT]:
    """Declare one partition whose record key is a context prefix plus a payload tail.

    Such a key holds an identity the payload itself does not carry, so the
    contract can verify only the payload-derived tail; the writer supplies the
    prefix and the reader recovers it from the stored key.
    """

    return ActorStatePartitionContract(
        partition=partition,
        payload_annotation=payload_model,
        payload_adapter=TypeAdapter(payload_model),
        key_tail_projector=key_tail_projector,
        cardinality=ActorStatePartitionCardinality.KEYED,
    )


def singleton_partition_contract[ModelT: BaseModel](
    partition: ActorStatePartition,
    payload_model: type[ModelT],
) -> ActorStatePartitionContract[ModelT]:
    """Declare one singleton partition and its complete durable contract."""

    return ActorStatePartitionContract(
        partition=partition,
        payload_annotation=payload_model,
        payload_adapter=TypeAdapter(payload_model),
        key_projector=lambda _: SINGLETON_RECORD_KEY,
        cardinality=ActorStatePartitionCardinality.SINGLETON,
    )


__all__ = [
    "SINGLETON_RECORD_KEY",
    "ActorStatePartitionCardinality",
    "ActorStatePartitionContract",
    "ActorStatePartitionDeclaration",
    "ActorStateUpgradeFailed",
    "DecodedPartitionRecords",
    "adapted_partition_contract",
    "contextual_partition_contract",
    "keyed_partition_contract",
    "singleton_partition_contract",
]
