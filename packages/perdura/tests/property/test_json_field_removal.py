"""Shared JSON field-path removal preserves unrelated values and is idempotent."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.json_migration import SequenceWalk, without_field_paths
from perdura.primitive.json import JsonObject, JsonValue

_RETIRED = "removed"
_TERMINAL_PATHS = frozenset({("result", _RETIRED), ("error", _RETIRED)})
_ENTRY_PATH = frozenset({("entries", SequenceWalk.EACH_ELEMENT, _RETIRED)})
_LOCATION = "property test: retired key stripping"

_SCALARS: st.SearchStrategy[JsonValue] = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-1000, max_value=1000),
    st.text(max_size=8),
)
# A generated key that collides with a terminal carrier is not retained at all:
# `_payload` writes the carrier over it, so every assertion comparing the result
# against `outer` is stating an expectation the payload never held. Drawing
# "result" or "error" from a six-letter alphabet is rare and not impossible,
# which is why this read as an intermittent failure rather than as a fixture
# that never described what it built.
_RESERVED_KEYS = frozenset({"result", "error", "entries", _RETIRED})
_RETAINED_KEYS = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz_",  # pragma: allowlist secret
    min_size=1,
    max_size=6,
).filter(lambda key: key not in _RESERVED_KEYS)
_RETAINED = st.dictionaries(_RETAINED_KEYS, _SCALARS, max_size=4)
_RETIRED_VALUES = st.lists(st.text(max_size=6), max_size=3)


def _payload(
    carrier: str | None,
    inner: JsonObject,
    outer: JsonObject,
) -> JsonObject:
    if carrier is None:
        return dict(outer)
    return {**outer, carrier: dict(inner)}


@given(
    carrier=st.sampled_from(("result", "error")),
    inner=_RETAINED,
    outer=_RETAINED,
    retired=_RETIRED_VALUES,
)
def test_one_call_strips_the_terminal_the_payload_actually_carries(
    carrier: str,
    inner: JsonObject,
    outer: JsonObject,
    retired: list[str],
) -> None:
    """Both terminals are named; the absent one contributes nothing."""

    payload = _payload(carrier, {**inner, _RETIRED: retired}, outer)

    stripped = without_field_paths(payload, _TERMINAL_PATHS, location=_LOCATION)

    carried = stripped[carrier]
    assert isinstance(carried, dict)
    assert carried == inner
    assert {key: value for key, value in stripped.items() if key != carrier} == outer


@given(
    carrier=st.sampled_from(("result", "error")),
    inner=_RETAINED,
    outer=_RETAINED,
)
def test_a_payload_without_the_field_is_returned_unchanged(
    carrier: str,
    inner: JsonObject,
    outer: JsonObject,
) -> None:
    """A store some earlier build already wrote without the field is not rewritten."""

    payload = _payload(carrier, inner, outer)

    assert without_field_paths(payload, _TERMINAL_PATHS, location=_LOCATION) == payload


@given(outer=_RETAINED)
def test_a_payload_with_neither_terminal_strips_nothing(outer: JsonObject) -> None:
    """A row written after the narrowing carries neither carrier at all."""

    payload = dict(outer)

    assert without_field_paths(payload, _TERMINAL_PATHS, location=_LOCATION) == payload


@given(
    carrier=st.sampled_from(("result", "error")),
    inner=_RETAINED,
    outer=_RETAINED,
    retired=_RETIRED_VALUES,
)
def test_stripping_twice_is_stripping_once(
    carrier: str,
    inner: JsonObject,
    outer: JsonObject,
    retired: list[str],
) -> None:
    """A step may meet a store some earlier run already rewrote."""

    payload = _payload(carrier, {**inner, _RETIRED: retired}, outer)

    once = without_field_paths(payload, _TERMINAL_PATHS, location=_LOCATION)
    twice = without_field_paths(once, _TERMINAL_PATHS, location=_LOCATION)

    assert twice == once


@given(
    entries=st.lists(_RETAINED, max_size=4),
    outer=_RETAINED,
    retired=_RETIRED_VALUES,
)
def test_a_sequence_path_strips_every_element(
    entries: list[JsonObject],
    outer: JsonObject,
    retired: list[str],
) -> None:
    """One path names the field of every element, however many there are."""

    payload = {
        **outer,
        "entries": [{**entry, _RETIRED: retired} for entry in entries],
    }

    stripped = without_field_paths(payload, _ENTRY_PATH, location=_LOCATION)

    assert stripped["entries"] == list(entries)
    assert {key: value for key, value in stripped.items() if key != "entries"} == outer
