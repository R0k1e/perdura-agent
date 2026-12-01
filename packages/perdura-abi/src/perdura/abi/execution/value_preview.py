"""Whole value text shared by current observations and return refusals."""

from __future__ import annotations

import json


def python_value_text(value: object) -> str:
    """The value's whole text: a non-empty string as it is, anything else as JSON."""

    if isinstance(value, str) and value:
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except TypeError:
        return repr(value)


__all__ = [
    "python_value_text",
]
