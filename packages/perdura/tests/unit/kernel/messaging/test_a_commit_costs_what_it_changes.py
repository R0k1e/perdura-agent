"""COMMIT-COST-001: planning and validating a commit costs what it changed.

Each case drives the public replaced-node validator
with a model whose own functions count their calls, and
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
    revalidate_closed_frozen_model,
    revalidate_replaced_nodes,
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
        span = spans["entries"]
        assert isinstance(previous, cls)
        entries = fields["entries"]
        held = {entry.identity for entry in previous.entries}
        if any(
            _counted_identity(entry) in held
            for entry in entries[span.start : span.resulting_stop]
        ):
            raise ValueError("_UniqueLedger requires unique identities")
        return cls.model_construct(entries=entries)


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


@pytest.fixture(autouse=True)
def _without_cross_check(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, raising=False)
    _WORK.clear()
    yield
    _WORK.clear()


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


def _full_refusal(candidate: _State) -> str:
    with pytest.raises(ValueError) as refused:
        revalidate_closed_frozen_model(
            candidate, model_type=_State, location="test.oracle"
        )
    return str(refused.value)


def _incremental_refusal(previous: _State, candidate: _State) -> str:
    with pytest.raises(ValueError) as refused:
        revalidate_replaced_nodes(
            candidate, previous=previous, model_type=_State, location="test.delta"
        )
    return str(refused.value)


@pytest.mark.parametrize(
    "appended",
    [False, True],
    ids=["replaced-node-built-by-model-copy", "new-element-built-by-model-construct"],
)
def test_an_invalid_node_is_refused_as_full_validation_refuses_it(
    appended: bool,
) -> None:
    previous = _State(ledger=_Ledger(entries=_entries(_SMALL)))
    entries = previous.ledger.entries
    changed = (
        (*entries, _Entry.model_construct(identity="new", value="not-a-number"))
        if appended
        else (*entries[:-1], entries[-1].model_copy(update={"value": "not-a-number"}))
    )
    candidate = previous.model_copy(
        update={"ledger": previous.ledger.model_copy(update={"entries": changed})}
    )

    assert "value" in _incremental_refusal(previous, candidate)
    assert "value" in _full_refusal(candidate)


def test_a_valid_replacement_is_accepted_and_keeps_every_untouched_node() -> None:
    previous = _State(
        ledger=_Ledger(entries=_entries(_SMALL)),
        untouched=_Untouched(entries=_entries(_SMALL)),
    )
    appended = _Entry(identity="appended")
    candidate = _with_entry(previous, "ledger", "appended")

    installed = revalidate_replaced_nodes(
        candidate, previous=previous, model_type=_State, location="test.delta"
    )

    assert installed.untouched is previous.untouched
    assert all(
        kept is original
        for kept, original in zip(
            installed.ledger.entries[:-1], previous.ledger.entries, strict=True
        )
    )
    assert installed.ledger.entries[-1] == appended


pytestmark = pytest.mark.contract_family("runtime.execution")
