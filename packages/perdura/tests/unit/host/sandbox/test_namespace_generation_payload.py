"""Behavior tests for sandbox namespace generation payload transport."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Protocol, TypeGuard

import pytest
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationPayload,
    NamespaceHandleBinding,
    dump_namespace,
    load_namespace,
)
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_generation,
)
from pydantic import TypeAdapter


class _IntTransform(Protocol):
    def __call__(self, value: int) -> int: ...


def _is_int_transform(value: object) -> TypeGuard[_IntTransform]:
    return callable(value)


def test_namespace_generation_payload_round_trips_runtime_values() -> None:
    namespace = {
        "counter": 3,
        "labels": ["ready", "done"],
        "transform": lambda value: value + 1,
    }

    encoded = dump_namespace(namespace)
    restored = load_namespace(encoded)
    restored_namespace = TypeAdapter(dict[str, object]).validate_python(restored)
    transform = restored_namespace["transform"]

    assert isinstance(encoded, bytes)
    assert restored_namespace["counter"] == 3
    assert restored_namespace["labels"] == ["ready", "done"]
    assert _is_int_transform(transform)
    assert transform(4) == 5


@pytest.mark.parametrize("number", [math.inf, -math.inf, math.nan])
def test_generation_metadata_preserves_nonfinite_handle_identities(
    number: float,
) -> None:
    binding = NamespaceHandleBinding(
        public_path="handle",
        handle_type="test",
        identity=(
            ("number", number),
            ("nested", {"values": [number, None, "NaN", "Infinity"]}),
        ),
    )
    generation = NamespaceGenerationPayload(
        availability="available",
        value_graph=b"opaque graph",
        handle_bindings=(binding,),
        observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
    )

    restored = decode_generation(encode_generation(generation))

    assert restored.value_graph == generation.value_graph
    assert len(restored.handle_bindings) == 1
    restored_binding = restored.handle_bindings[0]
    assert restored_binding.public_path == binding.public_path
    assert restored_binding.path == binding.path
    assert restored_binding.handle_type == binding.handle_type
    identity = dict(restored_binding.identity)
    restored_number = identity["number"]
    assert isinstance(restored_number, float)
    if math.isnan(number):
        assert math.isnan(restored_number)
    else:
        assert restored_number == number
    nested = identity["nested"]
    assert isinstance(nested, dict)
    values = nested["values"]
    assert isinstance(values, list)
    assert len(values) == 4
    nested_number = values[0]
    assert isinstance(nested_number, float)
    if math.isnan(number):
        assert math.isnan(nested_number)
    else:
        assert nested_number == number
    assert values[1:] == [None, "NaN", "Infinity"]


def test_generation_metadata_leaves_reconstruction_bytes_opaque(tmp_path: Path) -> None:
    marker = tmp_path / "executed"

    class Reduction:
        def __reduce__(self):
            return (eval, (f"open({str(marker)!r}, 'w').write('executed')",))

    graph = dump_namespace({"value": Reduction()})
    generation = NamespaceGenerationPayload(
        availability="available",
        value_graph=graph,
        value_graph_buffers=(b"buffer",),
        observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
    )
    encoded = encode_generation(generation)
    restored = decode_generation(encoded)
    assert restored == generation
    assert marker.exists() is False
    with pytest.raises(ValueError, match="checksum"):
        decode_generation(encoded[:-1] + b"x")
    with pytest.raises(ValueError, match="undeclared"):
        decode_generation(encoded + b"undeclared")
    with pytest.raises(ValueError, match="metadata frame"):
        decode_generation(graph)
