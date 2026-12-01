from __future__ import annotations

from collections import UserDict

from hypothesis import given
from hypothesis import strategies as st
from perdura.primitive.json import is_string_object_dict, is_string_object_mapping


@given(
    st.dictionaries(
        keys=st.one_of(st.text(), st.integers()),
        values=st.one_of(st.none(), st.booleans(), st.integers(), st.text()),
    )
)
def test_string_object_dict_accepts_exactly_string_keyed_dicts(
    value: dict[object, object],
) -> None:
    assert is_string_object_dict(value) is all(isinstance(key, str) for key in value)


def test_string_object_mapping_accepts_non_dict_mapping() -> None:
    assert is_string_object_mapping(UserDict({"field": 1}))
    assert not is_string_object_dict(UserDict({"field": 1}))


def test_mapping_guards_reject_non_string_keys_without_coercion() -> None:
    value: dict[object, object] = {1: "value"}

    assert not is_string_object_mapping(value)
    assert not is_string_object_dict(value)
