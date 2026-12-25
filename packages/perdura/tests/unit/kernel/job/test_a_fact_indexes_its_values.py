"""A fact indexes the values it names, each with its kind."""

from perdura.abi.execution.long_text import LongTextMarker, LongTextMarkerBody
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.json import project_boundary_model
from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.context.value_commands import message_values
from perdura.kernel.context.value_index import (
    StoredValue,
    ValueIndex,
    ValueKind,
)


def test_a_fact_indexes_the_values_it_names_with_their_kind() -> None:
    text = PythonValueRef(python_value_id=PythonValueId("c" * 64), digest="d" * 64)
    value = PythonValueRef(python_value_id=PythonValueId("e" * 64), digest="f" * 64)
    recorded_before = PythonValueRef(python_value_id=PythonValueId("1" * 64))
    marker = project_boundary_model(
        LongTextMarker(
            long_text=LongTextMarkerBody(
                ref=text, total_characters=32_001, display="head"
            )
        )
    )

    found = message_values(
        {
            "stdout": marker,
            "result": value.model_dump(mode="json"),
            "old": recorded_before.model_dump(mode="json"),
        }
    )

    assert found == (
        StoredValue(
            kind=ValueKind.LONG_TEXT,
            python_value_id=text.python_value_id,
            digest=ResourceDigest("d" * 64),
        ),
        StoredValue(
            kind=ValueKind.PYTHON_VALUE,
            python_value_id=value.python_value_id,
            digest=ResourceDigest("f" * 64),
        ),
    )
    index = ValueIndex().with_entries(found)
    assert index.with_entries(found) is index
