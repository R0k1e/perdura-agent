"""Stable bytes for the project's compact sorted JSON contract."""

import math

import pytest
from perdura.primitive.json import canonical_json, dump_json


def test_compact_json_keeps_unicode_numbers_and_codepoint_key_order() -> None:
    value = {"\U0001f600": 1.0, "\ue000": 2**60, "a": ["中文", True, None]}

    assert canonical_json(value) == (
        '{"a":["中文",true,null],"\ue000":1152921504606846976,"\U0001f600":1.0}'
    )
    assert dump_json({"b": 1, "a": "中文"}) == '{"b": 1, "a": "中文"}'


@pytest.mark.parametrize(
    ("number", "token"),
    [(math.nan, "NaN"), (math.inf, "Infinity"), (-math.inf, "-Infinity")],
)
def test_compact_json_rejects_nonfinite_numbers_unless_owner_admits_them(
    number: float,
    token: str,
) -> None:
    with pytest.raises(ValueError):
        canonical_json({"number": number})

    encoded = canonical_json({"number": number}, allow_nan=True)
    assert encoded == '{"number":' + token + "}"


def test_compact_json_refuses_values_outside_json() -> None:
    with pytest.raises(TypeError):
        canonical_json({"value": object()})
