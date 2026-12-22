"""Temporary composition selection while both execution paths are available."""

import os


def experimental_code_runtime_enabled() -> bool:
    """Read the existing native execution trial switch at composition."""
    return os.environ.get("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME") == "1"


__all__ = ["experimental_code_runtime_enabled"]
