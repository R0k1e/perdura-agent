"""Planning the records one commit writes, from the state it is installing.

A partition is read out of the Actor state as ordered segments of the state's
own objects. A commit derives its resulting state from the installed one, so
every member it did not create or replace is the same object in both, at the
same position. The planner therefore finds the one span where the two
partitions stop holding the same objects (`identity_span`), and builds a record
key and payload only for the members inside it. The keys of the members
outside it are carried in a key index that belongs to the state it describes,
so a new key is checked against the whole partition without being rebuilt.

`plan_partition_delta` diffs two whole partitions. It plans an initial state,
and it is the oracle the incremental plan is compared with when
`cross_check_incremental_state()` is set.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial

from perdura.primitive.identity_span import (
    IdentitySpan,
    IncrementalStateDiverged,
    carried_positions,
    cross_check_incremental_state,
    identical_prefix_length,
    identical_suffix_length,
)
from pydantic import BaseModel, ConfigDict, model_serializer

from .actor_current_state import (
    ActorStatePartitionDelta,
    ActorStatePartitionValues,
    ActorStateRecordKey,
    ActorStateRecordMove,
    ActorStateRecordValue,
    ordered_partition_values,
    ordinal_payloads_by_key,
)
from .actor_state_partitions import ActorStatePartition


class KeptRecord(BaseModel):
    """A stored record the state names without having read it.

    It stays as it is: it equals itself at its ordinal, and writing it refuses.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    record_key: ActorStateRecordKey

    @model_serializer
    def _refuse_serialization(self) -> dict[str, object]:
        raise ValueError(f"A kept record cannot be rewritten: {self.record_key!r}")


type PartitionRecord = tuple[ActorStateRecordKey, BaseModel]
type PartitionKeyIndex = Mapping[ActorStateRecordKey, int]


@dataclass(frozen=True, slots=True)
class PartitionSegment:
    """One ordered run of a partition's source objects.

    `record_at(index)` builds the record of `members[index]`. It must depend
    on nothing but that member and `context`: two segments with equal context
    and the same member object at the same position yield the same record,
    which is what lets the planner skip every such member unread.
    """

    context: tuple[str, ...]
    members: tuple[object, ...]
    key_at: Callable[[int], ActorStateRecordKey]
    payload_at: Callable[[int], BaseModel]

    def record_at(self, index: int) -> PartitionRecord:
        return self.key_at(index), self.payload_at(index)


class ActorStatePartitionProjection[StateT: BaseModel](BaseModel):
    """How one partition is read out of the Actor state it is planned from.

    `plan_delta`, when set, plans a commit's delta of an append-only partition
    directly from the two states, so a state that holds only some of its
    records plans without reading the others; `read_segments` then serves
    only whole reads, such as an initial plan.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    partition: ActorStatePartition
    read_segments: Callable[[StateT], tuple[PartitionSegment, ...]]
    plan_delta: Callable[[StateT, StateT], ActorStatePartitionDelta | None] | None = (
        None
    )

    def read_values(self, state: StateT) -> ActorStatePartitionValues:
        """Every record of this partition, in ordinal order."""

        return ordered_partition_values(
            tuple(
                segment.record_at(index)
                for segment in self.read_segments(state)
                for index in range(len(segment.members))
            )
        )


# One key index per partition of each live Actor state, held beside the state
# rather than inside it: it is derived from the state alone, so it is not part
# of what a state is worth comparing, dumping or persisting. The entry dies
# with the state it describes.
_KEY_INDEXES: dict[
    int,
    tuple[weakref.ref[BaseModel], dict[ActorStatePartition, PartitionKeyIndex]],
] = {}


def _key_indexes_of(state: BaseModel) -> dict[ActorStatePartition, PartitionKeyIndex]:
    entry = _KEY_INDEXES.get(id(state))
    if entry is not None and entry[0]() is state:
        return entry[1]
    return {}


def _remember_key_indexes(
    state: BaseModel,
    indexes: dict[ActorStatePartition, PartitionKeyIndex],
) -> None:
    key = id(state)

    def _forget(_reference: weakref.ref[BaseModel]) -> None:
        _KEY_INDEXES.pop(key, None)

    _KEY_INDEXES[key] = (weakref.ref(state, _forget), indexes)


def prepare_projected_partition_keys[StateT: BaseModel](
    projections: tuple[ActorStatePartitionProjection[StateT], ...],
    state: StateT,
) -> None:
    """Index the validated current-state keys before the writer accepts Commands."""
    _remember_key_indexes(
        state,
        {
            projection.partition: _full_key_index(projection, state)
            for projection in projections
            if projection.plan_delta is None
        },
    )


def carry_projected_partition_keys(previous: BaseModel, resulting: BaseModel) -> None:
    """Give `resulting` the key indexes of `previous`.

    Only for a state that differs from `previous` in no partition planned by
    keys: one that holds another Message of an append-only partition planned
    directly.
    """
    indexes = _key_indexes_of(previous)
    if indexes and resulting is not previous:
        _remember_key_indexes(resulting, indexes)


def plan_projected_partition_deltas[StateT: BaseModel](
    projections: tuple[ActorStatePartitionProjection[StateT], ...],
    *,
    previous: StateT,
    resulting: StateT,
) -> tuple[ActorStatePartitionDelta, ...]:
    """Plan the deltas of exactly the partitions whose source objects changed."""

    cross_check = cross_check_incremental_state()
    previous_indexes = _key_indexes_of(previous)
    resulting_indexes: dict[ActorStatePartition, PartitionKeyIndex] = {}
    deltas: list[ActorStatePartitionDelta] = []
    for projection in projections:
        partition = projection.partition
        if projection.plan_delta is not None:
            direct = projection.plan_delta(previous, resulting)
            if cross_check:
                _cross_check_direct_plan(projection, previous, resulting, direct)
            if direct is not None:
                deltas.append(direct)
            continue
        plan = partial(
            _plan_projection,
            projection,
            previous=previous,
            resulting=resulting,
            previous_index=previous_indexes.get(partition),
        )
        planned = (
            _cross_checked_plan(projection, previous, resulting, plan)
            if cross_check
            else plan()
        )
        if planned.resulting_index is not None:
            resulting_indexes[partition] = planned.resulting_index
        if planned.delta is not None:
            deltas.append(planned.delta)
    _remember_key_indexes(resulting, resulting_indexes)
    return tuple(deltas)


@dataclass(frozen=True, slots=True)
class _PlannedPartition:
    delta: ActorStatePartitionDelta | None
    resulting_index: PartitionKeyIndex | None


def _plan_projection[StateT: BaseModel](
    projection: ActorStatePartitionProjection[StateT],
    *,
    previous: StateT,
    resulting: StateT,
    previous_index: PartitionKeyIndex | None,
) -> _PlannedPartition:
    previous_segments = projection.read_segments(previous)
    resulting_segments = projection.read_segments(resulting)
    spans = _segments_spans(previous_segments, resulting_segments)
    if not spans:
        return _PlannedPartition(delta=None, resulting_index=previous_index)
    partition = projection.partition
    leaving: dict[ActorStateRecordKey, tuple[int, BaseModel]] = {}
    for span in spans:
        for ordinal, record_key, payload in _records(
            previous_segments, span.start, span.previous_stop
        ):
            leaving[record_key] = (ordinal, payload)
    arriving: dict[ActorStateRecordKey, int] = {}
    upserts: list[ActorStateRecordValue] = []
    moves: list[ActorStateRecordMove] = []
    index = previous_index
    for ordinal, record_key, payload in (
        record
        for span in spans
        for record in _records(resulting_segments, span.start, span.resulting_stop)
    ):
        if record_key in arriving:
            _refuse_duplicate_key(record_key, ordinal)
        arriving[record_key] = ordinal
        stored = leaving.get(record_key)
        if stored is None:
            if index is None:
                index = _full_key_index(projection, previous)
            if record_key in index:
                _refuse_duplicate_key(record_key, ordinal)
        elif _retains_record(stored, ordinal, payload):
            continue
        elif _only_moved(partition, stored, payload):
            # Only its place changed: a kept record is never read to rewrite,
            # and an unchanged one is not written again.
            moves.append(ActorStateRecordMove(record_key=record_key, ordinal=ordinal))
            continue
        upserts.append(
            ActorStateRecordValue.capture(
                partition=partition,
                record_key=record_key,
                ordinal=ordinal,
                payload=payload,
            )
        )
    deletes = tuple(sorted(frozenset(leaving) - frozenset(arriving), key=str))
    resulting_index = _resulting_key_index(index, leaving, arriving)
    if not upserts and not deletes and not moves:
        return _PlannedPartition(delta=None, resulting_index=resulting_index)
    return _PlannedPartition(
        delta=ActorStatePartitionDelta(
            partition=partition,
            record_count=sum(len(segment.members) for segment in resulting_segments),
            upserts=tuple(upserts),
            deletes=deletes,
            moves=tuple(moves),
        ),
        resulting_index=resulting_index,
    )


def _segments_spans(
    previous: tuple[PartitionSegment, ...],
    resulting: tuple[PartitionSegment, ...],
) -> tuple[IdentitySpan, ...]:
    """The spans of flattened ordinals where the two partitions differ.

    Segments that keep their place are compared one pair at a time, so a
    changed singleton before a grown tail costs the two changes, not every
    member between them. From the first segment whose place moved, or when
    the segments themselves differ, the rest is one span.
    """

    if len(previous) != len(resulting) or any(
        left.context != right.context
        for left, right in zip(previous, resulting, strict=True)
    ):
        span = _segments_span(previous, resulting)
        return () if span is None else (span,)
    spans: list[IdentitySpan] = []
    offset = 0
    for position, (left, right) in enumerate(zip(previous, resulting, strict=True)):
        if left.members is not right.members:
            if len(left.members) != len(right.members) and position + 1 < len(previous):
                rest = _segments_span(previous[position:], resulting[position:])
                if rest is not None:
                    spans.append(
                        IdentitySpan(
                            start=offset + rest.start,
                            previous_stop=offset + rest.previous_stop,
                            resulting_stop=offset + rest.resulting_stop,
                        )
                    )
                return tuple(spans)
            span = _segments_span((left,), (right,))
            if span is not None:
                spans.append(
                    IdentitySpan(
                        start=offset + span.start,
                        previous_stop=offset + span.previous_stop,
                        resulting_stop=offset + span.resulting_stop,
                    )
                )
        offset += len(left.members)
    return tuple(spans)


def _segments_span(
    previous: tuple[PartitionSegment, ...],
    resulting: tuple[PartitionSegment, ...],
) -> IdentitySpan | None:
    """The one span of flattened ordinals where the two partitions differ."""

    previous_length = sum(len(segment.members) for segment in previous)
    resulting_length = sum(len(segment.members) for segment in resulting)
    start = _identical_members(previous, resulting, leading=True)
    if start == previous_length == resulting_length:
        return None
    suffix = 0
    if previous_length == resulting_length:
        suffix = min(
            _identical_members(previous, resulting, leading=False),
            previous_length - start,
        )
    return IdentitySpan(
        start=start,
        previous_stop=previous_length - suffix,
        resulting_stop=resulting_length - suffix,
    )


def _identical_members(
    previous: tuple[PartitionSegment, ...],
    resulting: tuple[PartitionSegment, ...],
    *,
    leading: bool,
) -> int:
    """How many leading, or trailing, members both partitions share.

    Whole segments with equal context and the same member tuple are counted
    without looking inside them; the first segment pair that differs is
    scanned by identity and ends the run.
    """

    pairs = (
        zip(previous, resulting, strict=False)
        if leading
        else zip(reversed(previous), reversed(resulting), strict=False)
    )
    identical_run = identical_prefix_length if leading else identical_suffix_length
    count = 0
    for previous_segment, resulting_segment in pairs:
        if previous_segment.context != resulting_segment.context:
            return count
        previous_members = previous_segment.members
        resulting_members = resulting_segment.members
        if previous_members is resulting_members:
            count += len(previous_members)
            continue
        identical = identical_run(previous_members, resulting_members)
        count += identical
        if not identical == len(previous_members) == len(resulting_members):
            return count
    return count


def _records(
    segments: tuple[PartitionSegment, ...],
    start: int,
    stop: int,
) -> Iterator[tuple[int, ActorStateRecordKey, BaseModel]]:
    offset = 0
    for segment in segments:
        length = len(segment.members)
        first = max(start - offset, 0)
        last = min(stop - offset, length)
        for index in range(first, last):
            record_key, payload = segment.record_at(index)
            yield offset + index, record_key, payload
        offset += length
        if offset >= stop:
            return


def _full_key_index[StateT: BaseModel](
    projection: ActorStatePartitionProjection[StateT],
    state: StateT,
) -> PartitionKeyIndex:
    index: dict[ActorStateRecordKey, int] = {}
    for segment in projection.read_segments(state):
        for position in range(len(segment.members)):
            key = segment.key_at(position)
            ordinal = len(index)
            if key in index:
                _refuse_duplicate_key(key, ordinal)
            index[key] = ordinal
    return index


def _resulting_key_index(
    previous_index: PartitionKeyIndex | None,
    leaving: Mapping[ActorStateRecordKey, tuple[int, BaseModel]],
    arriving: Mapping[ActorStateRecordKey, int],
) -> PartitionKeyIndex | None:
    if previous_index is None:
        return None
    return carried_positions(
        previous_index,
        {record_key: ordinal for record_key, (ordinal, _payload) in leaving.items()},
        arriving,
    )


def _refuse_duplicate_key(record_key: ActorStateRecordKey, ordinal: int) -> None:
    raise ValueError(
        "actor_current_state.ordinal_payloads_by_key: duplicate record "
        f"key; record_key={record_key!r} ordinal={ordinal}"
    )


def _cross_checked_plan[StateT: BaseModel](
    projection: ActorStatePartitionProjection[StateT],
    previous: StateT,
    resulting: StateT,
    plan: Callable[[], _PlannedPartition],
) -> _PlannedPartition:
    """Plan incrementally, and refuse unless the full diff agrees."""

    def full_plan() -> tuple[
        ActorStatePartitionDelta | None, ActorStatePartitionValues
    ]:
        values = projection.read_values(resulting)
        return (
            plan_partition_delta(
                partition=projection.partition,
                previous=projection.read_values(previous),
                resulting=values,
                force=False,
            ),
            values,
        )

    try:
        planned = plan()
    except ValueError as refusal:
        try:
            full_plan()
        except ValueError:
            raise refusal from None
        raise IncrementalStateDiverged(
            "actor_state_planning: the incremental plan refused a partition the "
            f"full diff accepts; partition={projection.partition.value!r} "
            f"reason={refusal}"
        ) from refusal
    try:
        full, resulting_values = full_plan()
    except ValueError as error:
        raise IncrementalStateDiverged(
            "actor_state_planning: the incremental plan accepted a partition the "
            f"full diff refuses; partition={projection.partition.value!r} "
            f"reason={error}"
        ) from error
    if full != planned.delta:
        raise IncrementalStateDiverged(
            "actor_state_planning: the incremental partition delta differs from "
            f"the full diff; partition={projection.partition.value!r} "
            f"incremental={planned.delta!r} full={full!r}"
        )
    index = planned.resulting_index
    if index is not None and dict(index) != {
        record_key: ordinal
        for ordinal, (record_key, _payload) in enumerate(resulting_values)
    }:
        raise IncrementalStateDiverged(
            "actor_state_planning: the carried key index differs from the "
            f"resulting partition; partition={projection.partition.value!r}"
        )
    return planned


def _cross_check_direct_plan[StateT: BaseModel](
    projection: ActorStatePartitionProjection[StateT],
    previous: StateT,
    resulting: StateT,
    direct: ActorStatePartitionDelta | None,
) -> None:
    """Refuse a direct plan the full diff disagrees with, where both are whole.

    A state that holds only some records refuses the whole read with a
    `LookupError`; such a plan has no full diff to compare with.
    """

    try:
        previous_values = projection.read_values(previous)
        resulting_values = projection.read_values(resulting)
    except LookupError:
        return
    full = plan_partition_delta(
        partition=projection.partition,
        previous=previous_values,
        resulting=resulting_values,
        force=False,
    )
    if full != direct:
        raise IncrementalStateDiverged(
            "actor_state_planning: the direct partition delta differs from the "
            f"full diff; partition={projection.partition.value!r} "
            f"direct={direct!r} full={full!r}"
        )


def plan_partition_delta(
    *,
    partition: ActorStatePartition,
    previous: ActorStatePartitionValues,
    resulting: ActorStatePartitionValues,
    force: bool,
) -> ActorStatePartitionDelta | None:
    """Capture only the records that are new, moved, or unequal.

    Identity decides first and equality decides second: a payload that is the
    same object as the record already stored at that ordinal cannot differ from
    it, and one that merely lost identity costs a single comparison and is
    still recognised as unchanged. Equality is the authority, so the shortcut
    can make the planner cheaper and never make it wrong.
    """

    previous_by_key = ordinal_payloads_by_key(previous)
    resulting_by_key = ordinal_payloads_by_key(resulting)
    changed = tuple(
        (ordinal, record_key, payload)
        for ordinal, (record_key, payload) in enumerate(resulting)
        if force
        or not _retains_record(previous_by_key.get(record_key), ordinal, payload)
    )

    def moved(record_key: ActorStateRecordKey, payload: BaseModel) -> bool:
        stored = previous_by_key.get(record_key)
        if force:
            return stored is not None and isinstance(payload, KeptRecord)
        return _only_moved(partition, stored, payload)

    moves = tuple(
        ActorStateRecordMove(record_key=record_key, ordinal=ordinal)
        for ordinal, record_key, payload in changed
        if moved(record_key, payload)
    )
    upserts = tuple(
        ActorStateRecordValue.capture(
            partition=partition,
            record_key=record_key,
            ordinal=ordinal,
            payload=payload,
        )
        for ordinal, record_key, payload in changed
        if not moved(record_key, payload)
    )
    deletes = tuple(
        sorted(
            frozenset(previous_by_key) - frozenset(resulting_by_key),
            key=str,
        )
    )
    if not force and not upserts and not deletes and not moves:
        return None
    return ActorStatePartitionDelta(
        partition=partition,
        record_count=len(resulting),
        upserts=upserts,
        deletes=deletes,
        moves=moves,
    )


def _only_moved(
    partition: ActorStatePartition,
    stored: tuple[int, BaseModel] | None,
    payload: BaseModel,
) -> bool:
    """A record that keeps its content and changes only its ordinal.

    Kinds of one partition share its ordinals, so a kind that grows moves
    every record of the kinds after it. A Message's index row follows its
    ordinal, so a Message that moves is written again.
    """

    if stored is None or partition is ActorStatePartition.CONTEXT_MESSAGE:
        return False
    if isinstance(payload, KeptRecord):
        return True
    stored_payload = stored[1]
    return stored_payload is payload or stored_payload == payload


def _retains_record(
    stored: tuple[int, BaseModel] | None,
    ordinal: int,
    payload: BaseModel,
) -> bool:
    if stored is None:
        return False
    stored_ordinal, stored_payload = stored
    if stored_ordinal != ordinal:
        return False
    return stored_payload is payload or stored_payload == payload


def initial_partition_delta(
    *,
    partition: ActorStatePartition,
    values: ActorStatePartitionValues,
) -> ActorStatePartitionDelta:
    delta = plan_partition_delta(
        partition=partition,
        previous=(),
        resulting=values,
        force=True,
    )
    if delta is None:
        raise RuntimeError(
            "initial_partition_delta: forced initial planning returned no delta; "
            f"partition={partition.value!r}"
        )
    return delta


__all__ = [
    "ActorStatePartitionProjection",
    "KeptRecord",
    "PartitionRecord",
    "PartitionSegment",
    "carry_projected_partition_keys",
    "initial_partition_delta",
    "plan_partition_delta",
    "plan_projected_partition_deltas",
    "prepare_projected_partition_keys",
]
