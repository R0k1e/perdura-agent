"""COMMIT-COST-002: the incremental commit plan is the full diff.

The planner reads only the members inside the span where two states stop
holding the same objects. This states, over generated chains of edits, that
the delta it plans for every partition equals the one `plan_partition_delta`
computes by diffing the two whole partitions, and that the two refuse exactly
the same states. A chain rather than one pair is generated because each plan
reads the key index the previous plan left with its state.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.messaging.actor_current_state import (
    ActorStatePartitionDelta,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    contextual_partition_contract,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import (
    ActorStatePartitionProjection,
    plan_partition_delta,
    plan_projected_partition_deltas,
)
from perdura.primitive.identity_span import CROSS_CHECK_INCREMENTAL_STATE_ENV
from pydantic import BaseModel, ConfigDict


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: str
    value: int


class _Group(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    records: tuple[_Record, ...]


class _Summary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    records: tuple[_Record, ...]
    groups: tuple[_Group, ...]


# Partition identities label these generic test projections; no retained store is decoded.
_KEYED = keyed_partition_contract(
    ActorStatePartition.CONTEXT_OPERATION,
    _Record,
    lambda record: actor_state_record_key(record.identity),
)
_CONTEXTUAL = contextual_partition_contract(
    ActorStatePartition.CONTEXT_CHANNEL,
    _Record,
    lambda record: (record.identity,),
)
_SINGLETON = singleton_partition_contract(
    ActorStatePartition.CONTEXT_METADATA, _Summary
)

_PROJECTIONS: tuple[ActorStatePartitionProjection[_State], ...] = (
    ActorStatePartitionProjection(
        partition=ActorStatePartition.CONTEXT_OPERATION,
        read_segments=lambda state: (_KEYED.segment(state.records),),
    ),
    ActorStatePartitionProjection(
        partition=ActorStatePartition.CONTEXT_CHANNEL,
        read_segments=lambda state: tuple(
            _CONTEXTUAL.contextual_segment((group.name,), group.records)
            for group in state.groups
        ),
    ),
    ActorStatePartitionProjection(
        partition=ActorStatePartition.CONTEXT_METADATA,
        read_segments=lambda state: (
            _SINGLETON.singleton_segment(
                state.records,
                lambda records: _Summary(count=len(records)),
            ),
        ),
    ),
)

_IDENTITIES = st.sampled_from(["a", "b", "c", "d", "e", "f", "g", "h"])
_GROUP_NAMES = st.sampled_from(["left", "right", "third"])

# One edit to a tuple of records. Every edit keeps each member it does not
# touch as the same object, exactly as a reducer's `(*records, new)` or
# in-place replacement does.
_EDITS = st.one_of(
    st.tuples(st.just("append"), _IDENTITIES, st.integers(0, 3)),
    st.tuples(st.just("revalue"), st.integers(0, 20), st.integers(0, 3)),
    st.tuples(st.just("copy_equal"), st.integers(0, 20), st.just(0)),
    st.tuples(st.just("delete"), st.integers(0, 20), st.just(0)),
    st.tuples(st.just("insert"), _IDENTITIES, st.integers(0, 20)),
    st.tuples(st.just("move"), st.integers(0, 20), st.integers(0, 20)),
)


def _edited(
    records: tuple[_Record, ...],
    edit: tuple[str, object, object],
) -> tuple[_Record, ...]:
    kind, first, second = edit
    if kind == "append" and isinstance(first, str) and isinstance(second, int):
        return (*records, _Record(identity=first, value=second))
    if not records:
        return records
    if kind == "insert" and isinstance(first, str) and isinstance(second, int):
        position = second % (len(records) + 1)
        return (
            *records[:position],
            _Record(identity=first, value=0),
            *records[position:],
        )
    if not isinstance(first, int) or not isinstance(second, int):
        raise AssertionError(f"unexpected edit {edit!r}")
    index = first % len(records)
    if kind == "revalue":
        replacement = records[index].model_copy(update={"value": second})
        return (*records[:index], replacement, *records[index + 1 :])
    if kind == "copy_equal":
        replacement = records[index].model_copy()
        return (*records[:index], replacement, *records[index + 1 :])
    if kind == "delete":
        return (*records[:index], *records[index + 1 :])
    remaining = (*records[:index], *records[index + 1 :])
    target = second % (len(remaining) + 1)
    return (*remaining[:target], records[index], *remaining[target:])


_STEPS = st.lists(
    st.one_of(
        st.tuples(st.just("records"), _EDITS),
        st.tuples(st.just("group"), st.tuples(st.integers(0, 5), _EDITS)),
        st.tuples(st.just("add_group"), _GROUP_NAMES),
        st.tuples(st.just("drop_group"), st.integers(0, 5)),
        st.tuples(st.just("rename_group"), st.tuples(st.integers(0, 5), _GROUP_NAMES)),
        st.tuples(st.just("rebuild_state"), st.just(None)),
    ),
    min_size=1,
    max_size=12,
)


def _stepped(state: _State, step: tuple[str, object]) -> _State:
    kind, argument = step
    if kind == "records" and isinstance(argument, tuple):
        return state.model_copy(update={"records": _edited(state.records, argument)})
    if kind == "add_group" and isinstance(argument, str):
        group = _Group(name=argument, records=(_Record(identity="a", value=0),))
        return state.model_copy(update={"groups": (*state.groups, group)})
    if kind == "rebuild_state":
        return state.model_copy()
    if not state.groups:
        return state
    if kind == "drop_group" and isinstance(argument, int):
        index = argument % len(state.groups)
        return state.model_copy(
            update={"groups": (*state.groups[:index], *state.groups[index + 1 :])}
        )
    if not isinstance(argument, tuple):
        raise AssertionError(f"unexpected step {step!r}")
    position, change = argument
    if not isinstance(position, int):
        raise AssertionError(f"unexpected step {step!r}")
    index = position % len(state.groups)
    group = state.groups[index]
    if kind == "group" and isinstance(change, tuple):
        replaced = group.model_copy(update={"records": _edited(group.records, change)})
    elif kind == "rename_group" and isinstance(change, str):
        replaced = group.model_copy(update={"name": change})
    else:
        raise AssertionError(f"unexpected step {step!r}")
    groups = (*state.groups[:index], replaced, *state.groups[index + 1 :])
    return state.model_copy(update={"groups": groups})


def _full_plan(
    previous: _State, resulting: _State
) -> tuple[ActorStatePartitionDelta, ...] | str:
    try:
        planned = tuple(
            plan_partition_delta(
                partition=projection.partition,
                previous=projection.read_values(previous),
                resulting=projection.read_values(resulting),
                force=False,
            )
            for projection in _PROJECTIONS
        )
    except ValueError:
        return "refused"
    return tuple(delta for delta in planned if delta is not None)


def _incremental_plan(
    previous: _State, resulting: _State
) -> tuple[ActorStatePartitionDelta, ...] | str:
    try:
        return plan_projected_partition_deltas(
            _PROJECTIONS,
            previous=previous,
            resulting=resulting,
        )
    except ValueError:
        return "refused"


_INITIAL = _State(
    records=tuple(_Record(identity=identity, value=0) for identity in "abc"),
    groups=(
        _Group(name="left", records=(_Record(identity="a", value=0),)),
        _Group(name="right", records=()),
    ),
)


@given(steps=_STEPS)
def test_every_incremental_plan_equals_the_full_diff(
    steps: list[tuple[str, object]],
) -> None:
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.delenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, raising=False)
        installed = _INITIAL
        for step in steps:
            resulting = _stepped(installed, step)
            incremental = _incremental_plan(installed, resulting)
            assert incremental == _full_plan(installed, resulting)
            if incremental != "refused":
                installed = resulting


pytestmark = pytest.mark.contract_family("runtime.execution")


def test_an_unchanged_record_that_only_shifts_is_moved_not_written() -> None:
    first = _Record(identity="a", value=1)
    second = _Record(identity="b", value=2)
    previous = _State(records=(second,), groups=())
    resulting = _State(records=(first, second), groups=())

    for planned in (
        _full_plan(previous, resulting),
        _incremental_plan(previous, resulting),
    ):
        assert planned != "refused"
        (records, summary) = planned
        assert records.partition is ActorStatePartition.CONTEXT_OPERATION
        assert summary.partition is ActorStatePartition.CONTEXT_METADATA
        assert [str(record.record_key) for record in records.upserts] == ["a"]
        assert [(str(move.record_key), move.ordinal) for move in records.moves] == [
            ("b", 1)
        ]
