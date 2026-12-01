"""Whole value text shared by observations and return refusals."""

from __future__ import annotations

import pytest
from perdura.abi.execution.value_preview import python_value_text


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ({"flight": "AA1"}, '{"flight": "AA1"}'),
        ("plain text", "plain text"),
        ("", '""'),
        (None, "null"),
        ([1, "b"], '[1, "b"]'),
        ("é", "é"),
    ],
)
def test_a_value_has_one_text_form(value: object, text: str) -> None:
    assert python_value_text(value) == text


def test_a_value_json_cannot_encode_falls_back_to_its_repr() -> None:
    value = {("a", "b"): 1}

    assert python_value_text(value) == repr(value)
