"""The one bound on a launched child that has neither answered nor exited.

A child the Host launches answers when the machine lets it. An idle machine
starts the process broker's interpreter in a fraction of a second; a loaded
machine has taken more than ten. A wait for such a child therefore ends on the
child's own answer or on its exit, never on a figure for how long a start is
expected to take. A child that exits fails the wait at once with its status.

This backstop stops only a child that is alive and silent. It is far above any
loaded start, so slowness alone never reaches it, and short enough that a hung
child still fails the start an operator is waiting for within minutes rather
than leaving it open.
"""

from __future__ import annotations

from typing import Final

LAUNCH_BACKSTOP_SECONDS: Final = 120.0

__all__ = ["LAUNCH_BACKSTOP_SECONDS"]
