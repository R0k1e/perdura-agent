"""Who gave a Run the name people see."""

from __future__ import annotations

from enum import StrEnum

# A recorded Run name is a label for people. It is bounded so a list row and
# a page title can show it whole.
RUN_NAME_MAX_CHARS = 80


class RunNameSource(StrEnum):
    # The Run's one naming inference proposed it.
    AUTO = "auto"


__all__ = ["RUN_NAME_MAX_CHARS", "RunNameSource"]
