"""Typed, function-local declarations for statically opaque launch data.

The identity decorator changes no runtime behavior. The local-environment
checker reads its resolved import, effect and concrete reason from source.
Known installation effects remain forbidden regardless of this declaration.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum


class LaunchEffect(StrEnum):
    RECORDING = "recording"
    PREPARED_RUNTIME = "prepared_runtime"
    DATA_ONLY = "data_only"


def local_launch_effect[Function: Callable[..., object]](
    effect: LaunchEffect, *, reason: str
) -> Callable[[Function], Function]:
    """State one function's reviewed launch effect while preserving its identity."""
    if not isinstance(effect, LaunchEffect) or not reason.strip():
        raise ValueError("A launch contract needs a typed effect and a concrete reason")

    def declare(function: Function) -> Function:
        return function

    return declare
