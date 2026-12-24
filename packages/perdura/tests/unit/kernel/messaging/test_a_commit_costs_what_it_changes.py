"""COMMIT-COST-001: planning and validating a commit costs what it changed.

Each case drives the public planner or the public replaced-node validator
with a projection or a model whose own functions count their calls, and
compares one append to a state of a few members with the same append to a
state of thousands. The count is the work; nothing here times anything.

The cross-check the test suite enables everywhere else computes the full
answer beside the incremental one on purpose, so these cases switch it off.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Self

import pytest
from perdura.abi.notice.message import (
    admit_unique_members,
    revalidate_replaced_nodes,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    actor_state_record_key,
    forgetting_partition_kinds,
)
from perdura.kernel.messaging.actor_state_contracts import (
    KindedPartitionDeclaration,
    keyed_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.actor_state_planning import (
    ActorStatePartitionProjection,
    plan_projected_partition_deltas,
)
from perdura.primitive.identity_span import (
    CROSS_CHECK_INCREMENTAL_STATE_ENV,
    IdentitySpan,
    IncrementalStateDiverged,
)
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

_SMALL = 8
_LARGE = 4_000

_WORK: list[str] = []


class _Entry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: str
    value: int = 0

    @model_validator(mode="after")
    def _counted(self) -> Self:
        _WORK.append("entry")
        return self


class _Ledger(BaseModel):
    """A container that declares no validator of its own."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[_Entry, ...] = ()


class _UniqueLedger(BaseModel):
    """A container whose invariant it can decide from one change."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[_Entry, ...] = ()

    @field_validator("entries")
    @classmethod
    def _unique(cls, value: tuple[_Entry, ...]) -> tuple[_Entry, ...]:
        _WORK.append("container")
        identities = [entry.identity for entry in value]
        if len(identities) != len(set(identities)):
            raise ValueError("_UniqueLedger requires unique identities")
        return value

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> _UniqueLedger | None:
        del candidate
        return admit_unique_members(
            cls,
            previous=previous,
            fields=fields,
            spans=spans,
            field="entries",
            members=lambda ledger: ledger.entries,
            key=_counted_identity,
            refusal="_UniqueLedger requires unique identities",
        )


def _counted_identity(entry: _Entry) -> str:
    _WORK.append("identity")
    return entry.identity


class _Untouched(BaseModel):
    """A sibling container no commit below changes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[_Entry, ...] = ()

    @model_validator(mode="after")
    def _counted(self) -> Self:
        _WORK.append("untouched")
        return self


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    position: int = 0
    ledger: _Ledger = _Ledger()
    unique: _UniqueLedger = _UniqueLedger()
    untouched: _Untouched = _Untouched()


def _entries(count: int) -> tuple[_Entry, ...]:
    return tuple(_Entry(identity=f"entry-{index}") for index in range(count))


def _counted_key(entry: _Entry) -> ActorStateRecordKey:
    _WORK.append("key")
    return actor_state_record_key(entry.identity)


_CONTRACT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_OPERATION,
    _Entry,
    _counted_key,
)
_PROJECTIONS = (
    ActorStatePartitionProjection[_State](
        partition=ActorStatePartition.CONTEXT_OPERATION,
        read_segments=lambda state: (_CONTRACT.segment(state.ledger.entries),),
    ),
)


@pytest.fixture(autouse=True)
def _without_cross_check(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, raising=False)
    _WORK.clear()
    yield
    _WORK.clear()


def _appended(state: _State, identity: str) -> _State:
    ledger = state.ledger
    return state.model_copy(
        update={
            "ledger": ledger.model_copy(
                update={"entries": (*ledger.entries, _Entry(identity=identity))}
            )
        }
    )


def _replaced_last(state: _State) -> _State:
    entries = state.ledger.entries
    replacement = entries[-1].model_copy(update={"value": 1})
    return state.model_copy(
        update={
            "ledger": state.ledger.model_copy(
                update={"entries": (*entries[:-1], replacement)}
            )
        }
    )


def _planning_work(size: int) -> list[str]:
    """The key computations of an append and a replacement after a warm-up."""

    installed = _State(ledger=_Ledger(entries=_entries(size)))
    warmed = _appended(installed, "warm-up")
    plan_projected_partition_deltas(_PROJECTIONS, previous=installed, resulting=warmed)
    appended = _appended(warmed, "appended")
    replaced = _replaced_last(appended)
    _WORK.clear()
    plan_projected_partition_deltas(_PROJECTIONS, previous=warmed, resulting=appended)
    plan_projected_partition_deltas(_PROJECTIONS, previous=appended, resulting=replaced)
    return list(_WORK)


def test_planning_an_append_and_a_replacement_does_not_read_the_history() -> None:
    small = _planning_work(_SMALL)
    large = _planning_work(_LARGE)

    assert small == large
    assert large == ["key", "key", "key"]


def _with_entry(state: _State, field: str, identity: str) -> _State:
    """One commit: an entry appended to one container, and the next position."""

    container = getattr(state, field)
    return state.model_copy(
        update={
            "position": state.position + 1,
            field: container.model_copy(
                update={"entries": (*container.entries, _Entry(identity=identity))}
            ),
        }
    )


def _validation_work(size: int, field: str) -> list[str]:
    """The validator and key runs of installing one appended entry.

    One append is installed first, so the measured one reads what a Context's
    steady state reads rather than the one-time index an Actor builds after
    it loads.
    """

    installed = revalidate_replaced_nodes(
        _State(
            ledger=_Ledger(entries=_entries(size)),
            unique=_UniqueLedger(entries=_entries(size)),
            untouched=_Untouched(entries=_entries(size)),
        ),
        previous=None,
        model_type=_State,
        location="test.installed",
    )
    warmed = revalidate_replaced_nodes(
        _with_entry(installed, field, "warm-up"),
        previous=installed,
        model_type=_State,
        location="test.warm-up",
    )
    candidate = _with_entry(warmed, field, "appended")
    _WORK.clear()
    revalidate_replaced_nodes(
        candidate,
        previous=warmed,
        model_type=_State,
        location="test.appended",
    )
    return list(_WORK)


@pytest.mark.parametrize(
    ("field", "work"),
    [("ledger", ["entry"]), ("unique", ["entry", "identity"])],
)
def test_validating_an_append_does_not_revalidate_the_history(
    field: str, work: list[str]
) -> None:
    small = _validation_work(_SMALL, field)
    large = _validation_work(_LARGE, field)

    assert small == large
    assert large == work


def test_a_container_that_decides_one_change_still_refuses_a_duplicate() -> None:
    installed = _State(unique=_UniqueLedger(entries=_entries(_SMALL)))
    candidate = installed.model_copy(
        update={
            "unique": installed.unique.model_copy(
                update={
                    "entries": (*installed.unique.entries, _Entry(identity="entry-0"))
                }
            )
        }
    )

    with pytest.raises(ValueError, match="unique identities"):
        revalidate_replaced_nodes(
            candidate,
            previous=installed,
            model_type=_State,
            location="test.duplicate",
        )


class _Lenient(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[_Entry, ...] = ()

    @field_validator("entries")
    @classmethod
    def _unique(cls, value: tuple[_Entry, ...]) -> tuple[_Entry, ...]:
        if len({entry.identity for entry in value}) != len(value):
            raise ValueError("_Lenient requires unique identities")
        return value

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> _Lenient | None:
        del previous, candidate, spans
        return cls.model_construct(entries=fields["entries"])


class _LenientState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    lenient: _Lenient = _Lenient()


def test_the_cross_check_refuses_an_admission_the_validators_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, "1")
    installed = _LenientState(lenient=_Lenient(entries=_entries(_SMALL)))
    candidate = installed.model_copy(
        update={
            "lenient": installed.lenient.model_copy(
                update={
                    "entries": (*installed.lenient.entries, _Entry(identity="entry-0"))
                }
            )
        }
    )

    with pytest.raises(IncrementalStateDiverged):
        revalidate_replaced_nodes(
            candidate,
            previous=installed,
            model_type=_LenientState,
            location="test.lenient",
        )


class _MarkedState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[_Entry, ...]
    marker: int


def test_the_cross_check_refuses_a_projection_that_hides_a_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record that reads state its segment does not name is caught.

    The projection builds each payload from `marker` but leaves it out of the
    segment's context, so a commit that changes only `marker` looks, member by
    member, like no change at all.
    """

    monkeypatch.setenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, "1")
    hidden = ActorStatePartitionProjection[_MarkedState](
        partition=ActorStatePartition.CONTEXT_OPERATION,
        read_segments=lambda state: (
            _CONTRACT.derived_segment(
                (),
                state.entries,
                lambda entry, marker=state.marker: entry.model_copy(
                    update={"value": marker}
                ),
                key_of=_counted_key,
            ),
        ),
    )
    installed = _MarkedState(entries=_entries(_SMALL), marker=0)
    resulting = installed.model_copy(update={"marker": 1})

    with pytest.raises(IncrementalStateDiverged):
        plan_projected_partition_deltas(
            (hidden,), previous=installed, resulting=resulting
        )


class _TwoKinds(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    first: tuple[_Entry, ...]
    second: tuple[_Entry, ...]


@pytest.fixture
def _own_kinds() -> Iterator[None]:
    with forgetting_partition_kinds():
        yield


def _kinded_projection() -> ActorStatePartitionProjection[_TwoKinds]:
    """A partition of two kinds, declared only for this test."""

    partition = ActorStatePartition.CONTEXT_OPERATION
    first = keyed_partition_contract(partition, _Entry, _counted_key, kind="first")
    second = keyed_partition_contract(partition, _Entry, _counted_key, kind="second")
    KindedPartitionDeclaration(partition, (first, second))
    return ActorStatePartitionProjection[_TwoKinds](
        partition=partition,
        read_segments=lambda state: (
            first.segment(state.first),
            second.segment(state.second),
        ),
    )


@pytest.mark.parametrize("cross_check", [False, True])
@pytest.mark.usefixtures("_own_kinds")
def test_a_kind_that_grows_writes_one_record_whatever_the_kinds_after_it_hold(
    monkeypatch: pytest.MonkeyPatch, cross_check: bool
) -> None:
    if cross_check:
        monkeypatch.setenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, "1")
    projection = _kinded_projection()

    def planned(size: int) -> tuple[int, int, int]:
        installed = _TwoKinds(first=_entries(_SMALL), second=_entries(size))
        grown = installed.model_copy(
            update={"first": (*installed.first, _Entry(identity="grown"))}
        )
        (delta,) = plan_projected_partition_deltas(
            (projection,), previous=installed, resulting=grown
        )
        return len(delta.upserts), len(delta.moves), len(delta.deletes)

    assert planned(_SMALL) == planned(_LARGE) == (1, 0, 0)


@pytest.mark.usefixtures("_own_kinds")
def test_records_of_two_kinds_keep_their_order_in_sparse_ordinals() -> None:
    projection = _kinded_projection()
    state = _TwoKinds(first=_entries(3), second=_entries(2))
    (delta,) = plan_projected_partition_deltas(
        (projection,),
        previous=_TwoKinds(first=(), second=()),
        resulting=state,
    )
    ordered = [
        str(record.record_key).split("\0")[0]
        for record in sorted(delta.upserts, key=lambda record: record.ordinal)
    ]

    assert ordered == ["first"] * 3 + ["second"] * 2
    assert len({record.ordinal for record in delta.upserts}) == 5


pytestmark = pytest.mark.contract_family("runtime.execution")
