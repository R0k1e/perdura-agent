"""JSON values exchanged across the external Plugin ABI."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TypeGuard

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.primitive.json import JsonObject, JsonScalar, JsonValue
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

_JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)


class JsonObjectProjection(BaseModel):
    model_config = ConfigDict(frozen=True)

    value: JsonObject


def is_string_object_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, Mapping) and all(isinstance(key, str) for key in value)


def is_string_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def project_boundary_model(model: BaseModel) -> JsonValue:
    """The one syscall-boundary rule, for both directions: a model crosses as its own JSON.

    `model_dump(mode="json")` is the single authoritative projection for a Pydantic
    model reachable at the sandbox syscall boundary. It is used host -> sandbox by
    `project_boundary_models` (below, via `validate_json_value`) and sandbox -> host
    by `perdura.kernel.execution.public_value_projection.project_runtime_leaf`. Changing
    this function changes both directions at once; neither call site may apply its
    own dump mode, field exclusion, or extra projection to a boundary model, or the
    two directions silently disagree with no failing test on either side alone.
    """

    return model.model_dump(mode="json")


def is_boundary_path(
    value: object,
) -> TypeGuard[os.PathLike[str] | os.PathLike[bytes]]:
    """Whether *value* is a filesystem path object.

    `os.PathLike` is checked by its `__fspath__` method alone; that the method
    returns text or bytes is what `os.fsdecode` then enforces, with a
    `TypeError` for anything else.
    """

    return isinstance(value, os.PathLike)


def project_boundary_path(path: os.PathLike[str] | os.PathLike[bytes]) -> str:
    """The one rule for a filesystem path at the syscall boundary: its path text.

    `me.workspace`, `me.taskdir` and every path a call derives from them are
    `pathlib.Path` objects, so a call that takes a path is handed one. A path
    object has no JSON form of its own; it crosses as the text `os.fspath`
    gives, decoded with the filesystem encoding when that is bytes. Every
    place that turns a path object into an argument does it through here.
    """

    return os.fsdecode(path)


def project_boundary_models(value: object) -> object:
    """Replace each Pydantic model reachable in *value* with `project_boundary_model`.

    A filesystem path object reachable the same way is replaced with
    `project_boundary_path`.

    `JsonValue`'s `list[...]` arm validates a bare `BaseModel` by iterating it —
    `BaseModel.__iter__` yields `(field_name, field_value)` pairs — so pydantic-core
    accepts the model as a nested list of pairs instead of raising. Projecting every
    model first, everywhere one is reachable through a plain mapping or sequence,
    removes that iteration path entirely: the validator below only ever sees an
    already-JSON tree or something that is not a model, a mapping, or a sequence at
    all, and refuses the latter instead of mangling it.
    """

    if isinstance(value, BaseModel):
        return project_boundary_model(value)
    if is_boundary_path(value):
        return project_boundary_path(value)
    if isinstance(value, Mapping):
        return {key: project_boundary_models(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [project_boundary_models(item) for item in value]
    return value


def validate_json_value(value: object, *, location: str) -> JsonValue:
    """Validate one exact JSON value without lossy object coercion.

    A Pydantic model reachable anywhere in *value* — bare, or nested inside a
    plain mapping or sequence — is projected to its own JSON representation
    first (see `project_boundary_models`); that is a model naming its own
    exact shape, not a coercion applied to it. Every other value must already
    be an exact JSON value: nothing else is coerced, guessed, or stringified,
    and a value this function does not recognise as JSON or as a model is
    refused.
    """

    normalized_location = location.strip()
    if not normalized_location:
        raise ValueError("validate_json_value.location: expected non-empty text")
    try:
        return _JSON_VALUE_ADAPTER.validate_python(project_boundary_models(value))
    except ValidationError as error:
        raise OperationRefused(
            f"{normalized_location} must be an exact JSON value: text, numbers, "
            "booleans, None, lists or dicts of those.",
            details={
                "received_type": f"{type(value).__module__}.{type(value).__qualname__}"
            },
        ) from error


def validate_json_object_projection(value: object, *, location: str) -> JsonObject:
    """Validate one JSON object, projecting each model and path reachable in it.

    The projection runs first for the reason `project_boundary_models` gives:
    validated as it stands, a model inside the object is iterated into a list
    of field pairs instead of being refused or kept.
    """

    try:
        return JsonObjectProjection.model_validate(
            {"value": project_boundary_models(value)}
        ).value
    except ValueError as exc:
        raise ValueError(
            f"{location}: projection must be JSON-compatible; reason={exc}"
        ) from exc


__all__ = [
    "JsonObject",
    "JsonObjectProjection",
    "JsonScalar",
    "JsonValue",
    "is_boundary_path",
    "is_string_object_dict",
    "is_string_object_mapping",
    "project_boundary_model",
    "project_boundary_models",
    "project_boundary_path",
    "validate_json_object_projection",
    "validate_json_value",
]
