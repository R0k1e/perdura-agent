"""Admission of a Python return contract, including parameterized annotations."""

from __future__ import annotations

import pytest
from perdura.abi.execution.python_value import (
    require_python_return_contract,
    validate_python_return,
)
from pydantic import TypeAdapter, ValidationError


@pytest.mark.parametrize(
    "annotation",
    [list[str], dict[str, int], tuple[str, ...], str | None],
)
def test_require_admits_parameterized_annotations(annotation: object) -> None:
    admitted = require_python_return_contract(annotation)

    assert isinstance(admitted, TypeAdapter)


def test_require_keeps_a_plain_type() -> None:
    assert require_python_return_contract(int) is int


def test_require_preserves_an_existing_type_adapter() -> None:
    original = TypeAdapter(list[str])

    admitted = require_python_return_contract(original)

    assert admitted is original
    assert admitted.validate_python(["a"]) == ["a"]


@pytest.mark.parametrize("value", [object(), "list[str]", ["a"]])
def test_require_refuses_a_non_annotation(value: object) -> None:
    with pytest.raises(TypeError, match="actual_type="):
        require_python_return_contract(value)


def test_validate_python_return_accepts_a_list_str_value() -> None:
    assert validate_python_return(["a", "b"], list[str]) == ["a", "b"]


def test_validate_python_return_rejects_a_list_str_mismatch() -> None:
    with pytest.raises(ValidationError):
        validate_python_return([1, 2], list[str])
