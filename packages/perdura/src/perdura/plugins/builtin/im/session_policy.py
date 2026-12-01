"""Validate one JSON object the IM session Handle reads from the kernel."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from pydantic import TypeAdapter

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


def json_object(value: object, *, context: str) -> JsonObject:
    try:
        return _JSON_OBJECT_ADAPTER.validate_python(value)
    except Exception as exc:
        raise RuntimeError(
            f"{context}: expected JSON object data, got {type(value).__name__}"
        ) from exc


__all__ = [
    "json_object",
]
