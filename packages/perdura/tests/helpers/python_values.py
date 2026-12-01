from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256

from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueProducer,
    PythonValueSlot,
)
from perdura.primitive.identities import OccurredAt


@dataclass
class InMemoryPythonValueRepository:
    values: dict[PythonValueId, object] = field(default_factory=dict)

    def write(
        self,
        value: object,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        del created_at
        reference = python_value_ref(str(producer.producer_id), slot.value)
        self.values[reference.python_value_id] = encoded_python_value(value)
        return reference

    def write_text(
        self,
        text: str,
        *,
        producer: PythonValueProducer,
        slot: PythonValueSlot,
        created_at: OccurredAt,
    ) -> PythonValueRef:
        del created_at
        reference = python_value_ref(str(producer.producer_id), slot.value)
        self.values[reference.python_value_id] = text
        return reference

    def read(self, reference: PythonValueRef) -> PythonValueGraph:
        value = self.values[reference.python_value_id]
        if not isinstance(value, PythonValueGraph):
            raise TypeError("Expected a value graph")
        return value

    def read_text(self, reference: PythonValueRef) -> str:
        value = self.values[reference.python_value_id]
        if not isinstance(value, str):
            raise TypeError(
                "InMemoryPythonValueRepository.read_text: referenced object is "
                f"not a text body; python_value_id={reference.python_value_id!r}"
            )
        return value

    def prune(
        self,
        retained: frozenset[PythonValueRef],
    ) -> tuple[PythonValueId, ...]:
        retained_ids = {reference.python_value_id for reference in retained}
        removed = tuple(
            python_value_id
            for python_value_id in self.values
            if python_value_id not in retained_ids
        )
        for python_value_id in removed:
            del self.values[python_value_id]
        return removed


def python_value_ref(owner: str, slot: str = "arguments") -> PythonValueRef:
    material = bytes(f"test-python-value\0{owner}\0{slot}", encoding="utf-8")
    return PythonValueRef(
        python_value_id=PythonValueId(sha256(material).hexdigest()),
    )


def encoded_python_value(value: object) -> PythonValueGraph:
    return (
        value
        if isinstance(value, PythonValueGraph)
        else PythonValueGraph(payload=dump_namespace(value))
    )


__all__ = ["InMemoryPythonValueRepository", "python_value_ref"]
