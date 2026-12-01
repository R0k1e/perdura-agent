"""The return contract text an Agent reads is a readable type expression."""

from __future__ import annotations

import ast

import pytest
from perdura.abi.execution.python_value import require_python_return_contract
from perdura.abi.execution.return_contract_excerpt import return_contract_excerpt
from perdura.abi.json import JsonValue
from pydantic import BaseModel, TypeAdapter


class _Report(BaseModel):
    title: str
    tags: list[str] = []


def _names(excerpt: str) -> set[str]:
    tree = ast.parse(excerpt, mode="eval")
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}


def test_a_json_value_contract_names_only_the_json_types() -> None:
    contract = TypeAdapter(
        bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
    )

    assert _names(return_contract_excerpt(contract)) == {
        "bool",
        "int",
        "float",
        "str",
        "list",
        "dict",
    }


@pytest.mark.parametrize(
    ("annotation", "names"),
    [
        (list[str], {"list", "str"}),
        (dict[str, int] | None, {"dict", "str", "int"}),
        (tuple[int, ...], {"tuple", "int"}),
    ],
)
def test_an_annotation_contract_reads_as_its_annotation(
    annotation: object, names: set[str]
) -> None:
    excerpt = return_contract_excerpt(require_python_return_contract(annotation))

    assert _names(excerpt) == names
    assert ast.parse(excerpt, mode="eval")


def test_a_model_contract_reads_as_its_fields_with_optional_ones_marked() -> None:
    excerpt = return_contract_excerpt(require_python_return_contract(_Report))

    # A model is read by key; an optional field carries `?` after its key.
    assert '"title": str' in excerpt
    assert '"tags"?: list[str]' in excerpt
    assert "_Report" not in excerpt
