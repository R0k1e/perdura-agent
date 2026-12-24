"""Check the value an owner returns for a WorkItem against its declared shape."""

from __future__ import annotations

import json

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue

# A returned value is carried in the owner's snapshot and copied to the
# delegator, so a large deliverable belongs in a file passed as files=.
WORK_RETURN_MAX_BYTES = 256 * 1024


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


def check_work_return(value: JsonValue, returns: JsonValue) -> None:
    """Refuse an oversized value or one outside ``returns``; content is not judged."""

    size = len(json.dumps(value, ensure_ascii=False).encode())
    if size > WORK_RETURN_MAX_BYTES:
        raise WorkReturnRefused(
            f"The result is {size} bytes; the limit is {WORK_RETURN_MAX_BYTES}. "
            "Write it to a file and pass files= instead."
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
