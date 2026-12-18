"""Which settlements of a CodeRun wake the model."""

from enum import StrEnum


class CodeRunNotify(StrEnum):
    """Which settlements of a CodeRun wake the model."""

    ALWAYS = "always"
    ON_FAILURE = "on_failure"
    NEVER = "never"


__all__ = ["CodeRunNotify"]
