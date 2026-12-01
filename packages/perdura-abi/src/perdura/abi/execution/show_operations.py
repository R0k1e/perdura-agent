"""The kernel operations through which a Step shows something to its Agent.

`show(path=...)` and raw bytes cross the kernel as `file.show`; `show(value)`
crosses it as `observation.show`. A browser screenshot presents its image
through `file.show` as well. Each one mints an item the Step's own Agent reads
in the next Step, which is why the sandbox counts them per Step.
"""

from __future__ import annotations

FILE_SHOW_OPERATION = "file.show"
OBSERVATION_SHOW_OPERATION = "observation.show"

SHOW_OPERATIONS = frozenset({FILE_SHOW_OPERATION, OBSERVATION_SHOW_OPERATION})

__all__ = [
    "FILE_SHOW_OPERATION",
    "OBSERVATION_SHOW_OPERATION",
    "SHOW_OPERATIONS",
]
