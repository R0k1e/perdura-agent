"""Direct unit coverage for the sandbox syscall boundary's model-projection rule.

`perdura.abi.json.project_boundary_model` is the single rule for turning a Pydantic
model into JSON at the sandbox syscall boundary, used by both directions: host to
sandbox (`validate_json_value`, via `project_boundary_models`) and sandbox to host
(`project_runtime_leaf`, via `syscall_bus._json_default`).

`test_both_boundary_directions_project_the_same_model_identically` is the anti-drift
pin: the two directions are implemented in different packages with different callers,
so nothing else forces them to agree. That test exists to fail the moment either side
starts applying its own dump mode, exclusion, or extra field — a divergence that would
otherwise be silent, because each direction's own tests would keep passing on their own.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest
from perdura.abi.json import (
    validate_json_object_projection,
    validate_json_value,
)
from perdura.abi.plugin.security import OpaqueSecretRef, secret_placeholder
from perdura.kernel.execution.public_value_projection import (
    project_agent_json,
    project_runtime_leaf,
)
from pydantic import BaseModel, ConfigDict


class _BoundaryRecord(BaseModel):
    """A minimal frozen model standing in for any real syscall-boundary payload."""

    model_config = ConfigDict(frozen=True)

    record_id: str
    count: int
    tags: tuple[str, ...]


class _Unrepresentable:
    """A plain object with no model, mapping, sequence, or JSON scalar shape."""


def test_both_boundary_directions_project_the_same_model_identically() -> None:
    """Host->sandbox and sandbox->host must project one model to the same JSON.

    If `validate_json_value` (host -> sandbox) or `project_runtime_leaf`
    (sandbox -> host) stops delegating to the shared `project_boundary_model`
    rule, the two directions disagree and this assertion catches it even though
    each direction's own tests still pass independently.
    """

    model = _BoundaryRecord(record_id="rec-1", count=3, tags=("a", "b"))

    host_to_sandbox = validate_json_value(model, location="anti_drift_test")
    sandbox_to_host = project_runtime_leaf(model)

    assert host_to_sandbox == sandbox_to_host
    assert host_to_sandbox == {"record_id": "rec-1", "count": 3, "tags": ["a", "b"]}


def test_project_runtime_leaf_names_a_bare_class() -> None:
    """The type -> __name__ branch is a sandbox-display concern, not the shared rule."""

    assert project_runtime_leaf(_BoundaryRecord) == "_BoundaryRecord"


def test_project_runtime_leaf_falls_back_to_repr_for_an_unrepresentable_value() -> None:
    """Convergence must not widen the sandbox->host contract: a value with no
    model, mapping, sequence, or scalar shape is still display-only text."""

    value = _Unrepresentable()

    assert project_runtime_leaf(value) == repr(value)


def test_validate_json_value_still_refuses_an_unrepresentable_value() -> None:
    """Convergence must not widen the host->sandbox contract: an unrepresentable
    value is still refused loudly rather than silently accepted."""

    with pytest.raises(ValueError, match="exact JSON value"):
        validate_json_value(_Unrepresentable(), location="anti_drift_test")


def test_project_agent_json_recurses_into_a_nested_model_via_the_shared_rule() -> None:
    """`project_agent_json`'s own leaf policy still delegates to the shared rule."""

    model = _BoundaryRecord(record_id="rec-2", count=9, tags=())

    assert project_agent_json({"nested": model}) == {
        "nested": {"record_id": "rec-2", "count": 9, "tags": []}
    }


def test_a_path_object_crosses_in_both_directions_as_its_path_text() -> None:
    path = Path("/srv/task/notes.md")

    assert project_runtime_leaf(path) == "/srv/task/notes.md"
    assert validate_json_value(path, location="path_test") == "/srv/task/notes.md"
    assert project_runtime_leaf(PurePosixPath("relative/a.txt")) == "relative/a.txt"


def test_a_path_inside_a_tool_outcome_is_its_path_text() -> None:
    assert project_agent_json({"files": [Path("/srv/task/a.txt")]}) == {
        "files": ["/srv/task/a.txt"]
    }


def test_an_object_payload_keeps_each_model_and_path_it_holds() -> None:
    """A Handle method's payload is validated as one JSON object: a model in
    it stays the model's own JSON rather than a list of its field pairs."""

    model = _BoundaryRecord(record_id="rec-1", count=3, tags=("a",))

    payload = validate_json_object_projection(
        {"env": {"RECORD": model}, "input": model, "cwd": Path("/srv/task")},
        location="object_payload_test",
    )

    projected = project_runtime_leaf(model)
    assert payload == {
        "env": {"RECORD": projected},
        "input": projected,
        "cwd": "/srv/task",
    }


def test_an_object_payload_still_refuses_an_unrepresentable_value() -> None:
    with pytest.raises(ValueError):
        validate_json_object_projection(
            {"value": _Unrepresentable()}, location="object_payload_test"
        )


def test_project_agent_json_renders_an_opaque_secret_ref_as_its_placeholder() -> None:
    """The Agent JSON path is the placeholder; the syscall dump stays kind+name."""

    ref = OpaqueSecretRef(name="svc")
    placeholder = secret_placeholder("svc")

    assert project_agent_json(ref) == placeholder
    assert project_agent_json({"k": ref, "rows": [ref]}) == {
        "k": placeholder,
        "rows": [placeholder],
    }
    dumped = project_runtime_leaf(ref)
    assert dumped == {"kind": "opaque_secret_ref", "name": "svc"}
    assert OpaqueSecretRef.model_validate(dumped) == ref
