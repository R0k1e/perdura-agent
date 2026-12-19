"""Check the value an owner returns for a WorkItem against its declared shape."""

from __future__ import annotations

import json
import re

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue

# A returned value is carried in the owner's snapshot and copied to the
# delegator, so a large deliverable belongs in a file passed as files=.
WORK_RETURN_MAX_BYTES = 256 * 1024

_PLACEHOLDER_TEXT = frozenset(
    {"todo", "tbd", "fixme", "xxx", "...", "\u2026", "placeholder", "lorem ipsum"}
)
_ANGLE_PLACEHOLDER = re.compile(r"^<[^<>]{1,64}>$")


class WorkReturnRefused(ValueError):
    """The returned value does not meet the WorkItem's declared shape."""


def require_return_schema(schema: JsonValue) -> None:
    """Refuse a ``returns`` declaration that is not a JSON Schema."""

    if not isinstance(schema, dict):
        raise WorkReturnRefused("returns is not a JSON Schema object")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        raise WorkReturnRefused(
            f"returns is not a valid JSON Schema: {error.message}"
        ) from None


def _placeholders(value: JsonValue, path: str) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        if text.lower() in _PLACEHOLDER_TEXT or _ANGLE_PLACEHOLDER.fullmatch(text):
            return [path or "the result"]
        return []
    if isinstance(value, list):
        return [
            found
            for index, item in enumerate(value)
            for found in _placeholders(item, f"{path}[{index}]")
        ]
    if isinstance(value, dict):
        return [
            found
            for key, item in value.items()
            for found in _placeholders(item, f"{path}.{key}" if path else key)
        ]
    return []


def check_work_return(value: JsonValue, returns: JsonValue) -> None:
    """Refuse a placeholder, an oversized value, or one outside ``returns``."""

    size = len(json.dumps(value, ensure_ascii=False).encode())
    if size > WORK_RETURN_MAX_BYTES:
        raise WorkReturnRefused(
            f"The result is {size} bytes; the limit is {WORK_RETURN_MAX_BYTES}. "
            "Write it to a file and pass files= instead."
        )
    placeholders = _placeholders(value, "")
    if placeholders:
        raise WorkReturnRefused(
            "The result holds placeholder text instead of a real value at "
            + ", ".join(placeholders[:5])
        )
    if not isinstance(returns, dict):
        return
    require_return_schema(returns)
    errors = sorted(
        Draft202012Validator(returns).iter_errors(value),
        key=lambda error: list(error.absolute_path),
    )
    if errors:
        first = errors[0]
        where = "/".join(str(part) for part in first.absolute_path) or "the result"
        raise WorkReturnRefused(
            f"The result does not match the declared returns at {where}: "
            f"{first.message}"
        )


__all__ = [
    "WORK_RETURN_MAX_BYTES",
    "WorkReturnRefused",
    "check_work_return",
    "require_return_schema",
]
