"""The declared limits that end a Run."""

from __future__ import annotations

from enum import StrEnum, unique


@unique
class RunLimit(StrEnum):
    """Which limit the configuration declares ended a Run.

    A Run the runtime ended at a declared limit records one member on its
    failure, so a reader names the limit without reading the failure text.
    """

    # The Steps since the last new input, state change or new observation
    # reached the no-progress ceiling.
    NO_PROGRESS = "no_progress"
    # A Step consumed a compute ceiling the Host installed around it.
    COMPUTE_CEILING = "compute_ceiling"
    # A Step's code had not finished by the Step's compute deadline.
    STEP_COMPUTE_DEADLINE = "step_compute_deadline"
    # The context window had no retained turn left to evict.
    CONTEXT_WINDOW = "context_window"


__all__ = ["RunLimit"]
