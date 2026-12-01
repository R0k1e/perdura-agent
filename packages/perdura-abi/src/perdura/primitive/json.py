"""JSON serialization and shape guards using only the standard library.

``dump_json`` keeps human-readable Unicode JSON and contextual type errors;
``canonical_json`` encodes compact sorted Unicode JSON for owner-projected
values. ``load_json`` raises parse errors unless its caller chooses a default.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TypeGuard

_MISSING = object()

type JsonScalar = None | bool | int | float | str
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]


def is_string_object_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    """Narrow a mapping only when every key is a string."""
    return isinstance(value, Mapping) and all(isinstance(key, str) for key in value)


def is_string_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    """Narrow a dictionary only when every key is a string."""
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def _strict_default(obj: object) -> None:
    raise TypeError(
        f"perdura.primitive.json.dump_json: object of type {type(obj).__name__!r} "
        f"is not JSON serializable. "
        f"Value: {obj!r}. "
        "Project the boundary value onto its declared JSON contract first."
    )


def dump_json(obj: object) -> str:
    """Serialize *obj* to a JSON string (strict).

    Raises ``TypeError`` with location, type, and value context when *obj*
    contains a non-serializable value.  Callers that intentionally handle
    arbitrary Python objects must call ``to_json_serializable(obj)`` first.

    Output is human-readable (ensure_ascii=False, no indent).
    """
    return json.dumps(obj, ensure_ascii=False, default=_strict_default)


def canonical_json(value: object, *, allow_nan: bool = False) -> str:
    """Encode compact sorted Unicode JSON after the owner's boundary projection."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=allow_nan,
    )


def load_json[T](s: str | bytes, *, default: T | object = _MISSING) -> object | T:
    """Deserialize a JSON string.

    Raises parse/type errors by default. Callers that intentionally tolerate
    malformed persisted payloads must pass ``default=...`` explicitly.
    """
    try:
        return json.loads(s)
    except (json.JSONDecodeError, TypeError, ValueError):
        if default is _MISSING:
            raise
        return default


__all__ = [
    "JsonObject",
    "JsonScalar",
    "JsonValue",
    "canonical_json",
    "dump_json",
    "is_string_object_dict",
    "is_string_object_mapping",
    "load_json",
]
