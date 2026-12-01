"""Reconstruct opaque Python inputs only in the receiving execution process."""

from __future__ import annotations

from perdura.abi.execution.python_value import (
    PythonReturnContract,
    require_python_return_contract,
)
from perdura.kernel.execution.namespace_generation import load_namespace
from perdura.kernel.execution.python_value import EventActionArguments, PythonValueGraph


def materialize_python_value(graph: PythonValueGraph) -> object:
    value = load_namespace(graph.payload)
    if isinstance(value, EventActionArguments):
        return {
            "input": materialize_python_arguments(value.static_arguments),
            "event": value.event,
        }
    return value


def materialize_python_arguments(graph: PythonValueGraph | None) -> dict[str, object]:
    value = {} if graph is None else materialize_python_value(graph)
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("Run arguments must materialize a string-keyed dict")
    return {str(key): item for key, item in value.items()}


def materialize_return_contract(
    graph: PythonValueGraph | None,
) -> PythonReturnContract | None:
    return (
        None
        if graph is None
        else require_python_return_contract(materialize_python_value(graph))
    )
