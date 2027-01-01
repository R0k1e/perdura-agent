"""Pure walks over JSON that holds typed long-text markers."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.execution.long_text import LongTextMarker, parse_long_text_marker
from perdura.abi.json import JsonValue


def project_long_text_displays(value: JsonValue) -> JsonValue:
    """Replace each marker with its display so a reader never slices the object."""

    return _map_markers(value, lambda marker: marker.long_text.display)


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
    "project_long_text_displays",
]
