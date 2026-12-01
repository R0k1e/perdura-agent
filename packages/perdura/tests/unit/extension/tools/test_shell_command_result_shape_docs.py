"""The shell result field docs and the shell result contract name one shape.

``ShellCommandResult`` is the only authority for what ``shell_invocation.get()``
returns, and the shell module's field docs are the only place an Agent reads
that shape. This file pins them to each other field by field, so a field added,
renamed, retyped or made optional on one side and not the other fails here
instead of reaching an Agent as a promise the result never keeps.
"""

from __future__ import annotations

from typing import get_type_hints

from perdura.abi.tool.results import ShellCommandResult
from perdura.abi.tool.shape_documentation import (
    ShapeFieldDoc,
    shape_definition_lines,
)
from perdura.plugins.builtin.shell.docs import get_module_shape_docs
from pydantic import TypeAdapter

_SHAPE_NAME = "ShellCommandResultDict"


def _documented_fields() -> tuple[ShapeFieldDoc, ...]:
    shapes = [shape for shape in get_module_shape_docs() if shape.name == _SHAPE_NAME]
    if len(shapes) != 1:
        raise AssertionError(
            "shell module shape docs must document ShellCommandResultDict exactly once; "
            f"matches={len(shapes)} "
            f"documented={[shape.name for shape in get_module_shape_docs()]!r}"
        )
    return shapes[0].fields


def _type_text(annotation: object) -> str:
    """Render one annotation the way an agent-facing signature spells it."""
    if isinstance(annotation, type):
        return annotation.__name__
    return str(annotation)


def _required_field_names() -> frozenset[str]:
    """Read requiredness from the validator that actually shapes the result."""
    schema = TypeAdapter(ShellCommandResult).json_schema()
    required = schema.get("required", [])
    if not isinstance(required, list):
        raise AssertionError(
            "ShellCommandResult json schema must carry a required list; "
            f"required={required!r}"
        )
    return frozenset(str(name) for name in required)


def test_documented_fields_are_exactly_the_declared_fields() -> None:
    documented = tuple(field.name for field in _documented_fields())
    declared = tuple(get_type_hints(ShellCommandResult))

    assert documented == declared


def test_documented_types_match_the_declared_annotations() -> None:
    declared = get_type_hints(ShellCommandResult)

    documented_types = {field.name: field.type_text for field in _documented_fields()}
    declared_types = {name: _type_text(hint) for name, hint in declared.items()}

    assert documented_types == declared_types


def test_documented_requiredness_matches_the_validated_shape() -> None:
    required_names = _required_field_names()

    documented_required = {field.name: field.required for field in _documented_fields()}
    declared_required = {
        field.name: field.name in required_names for field in _documented_fields()
    }

    assert documented_required == declared_required


def test_every_documented_field_carries_a_description() -> None:
    undocumented = [
        field.name for field in _documented_fields() if not field.description.strip()
    ]

    assert undocumented == []


def test_shape_summary_teaches_mapping_access_at_the_first_hop() -> None:
    """The summary shows the key idiom; the plain-dict sentence is generated."""

    shape = next(
        shape for shape in get_module_shape_docs() if shape.name == _SHAPE_NAME
    )

    assert shape_definition_lines(shape)[1].startswith("Plain dict, read by key")
    assert 'result["exit_code"]' in shape.summary
