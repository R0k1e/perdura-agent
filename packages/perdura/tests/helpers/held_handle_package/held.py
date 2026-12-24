"""The package source that answers with a Handle class its test holds."""

from __future__ import annotations

from perdura.abi.tool.handle import BaseHandle
from tests.helpers.handle_classes import held_handle_class


def __getattr__(name: str) -> type[BaseHandle]:
    return held_handle_class(name)
