"""Pure walks over JSON that holds typed long-text markers."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.execution.long_text import LongTextMarker, parse_long_text_marker
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.json import JsonValue


def collect_long_text_refs(value: JsonValue) -> tuple[PythonValueRef, ...]:
    """Unique refs cited by markers reachable from one JSON value, first-seen order."""

    refs: list[PythonValueRef] = []
    seen: set[str] = set()

    def _walk(item: JsonValue) -> None:
        marker = parse_long_text_marker(item)
        if marker is not None:
            identity = str(marker.long_text.ref.python_value_id)
            if identity not in seen:
                seen.add(identity)
                refs.append(marker.long_text.ref)
            return
        if isinstance(item, dict):
            for nested in item.values():
                _walk(nested)
            return
        if isinstance(item, list):
            for nested in item:
                _walk(nested)

    _walk(value)
    return tuple(refs)


def project_long_text_displays(value: JsonValue) -> JsonValue:
    """Replace each marker with its display so a reader never slices the object."""

    return _map_markers(value, lambda marker: marker.long_text.display)


def expand_long_text_for_measure(value: JsonValue) -> JsonValue:
    """Replace each marker with a string of its total length for bound accounting."""

    return _map_markers(
        value,
        lambda marker: "x" * marker.long_text.total_characters,
    )


def _map_markers(
    value: JsonValue,
    replace: Callable[[LongTextMarker], JsonValue],
) -> JsonValue:
    marker = parse_long_text_marker(value)
    if marker is not None:
        return replace(marker)
    if isinstance(value, dict):
        return {key: _map_markers(item, replace) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_markers(item, replace) for item in value]
    return value


__all__ = [
    "LongTextMarker",
    "collect_long_text_refs",
    "expand_long_text_for_measure",
    "parse_long_text_marker",
    "project_long_text_displays",
]
