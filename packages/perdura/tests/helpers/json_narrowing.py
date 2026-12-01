"""Narrow an untyped JSON value before a test iterates or returns it.

An HTTP response body, an archive manifest, or a persisted JSON document reads
back as an opaque `object` (or a `dict[str, object]` field on one) with no
static guarantee about its shape -- there is no parser between the wire and
the test, only the test's own knowledge of what the producer writes. These
helpers turn "assume the shape and let a downstream `TypeError`/`KeyError`
explain it" into one explicit, descriptive check at the point the assumption
is made, with the exact same accepted shapes and no behavior change for a
well-formed payload.
"""

from __future__ import annotations


def as_list(value: object, *, description: str) -> list[object]:
    """Validate a JSON value is a list before the caller iterates it.

    `None` narrows to an empty list, matching the `x or ()` pattern a test
    otherwise has to spell out inline for a field that was never set.
    """

    if value is None:
        return []
    if not isinstance(value, list):
        raise TypeError(
            "tests.helpers.json_narrowing.as_list: expected a list or None; "
            f"description={description!r} actual_type={type(value).__name__!r}"
        )
    items: list[object] = []
    for item in value:
        items.append(item)
    return items


def as_dict(value: object, *, description: str) -> dict[str, object]:
    """Validate a JSON value is an object (string-keyed mapping)."""

    if not isinstance(value, dict):
        raise TypeError(
            "tests.helpers.json_narrowing.as_dict: expected an object; "
            f"description={description!r} actual_type={type(value).__name__!r}"
        )
    result: dict[str, object] = {}
    for key, entry in value.items():
        result[str(key)] = entry
    return result


__all__ = ["as_dict", "as_list"]
