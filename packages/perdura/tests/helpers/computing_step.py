"""A Step that is still computing when something else happens, in a known order.

A Step does not wait: the sandbox refuses
`asyncio.sleep` and `time.sleep`, and a Step's clock is virtual, so Step code
can neither pause nor measure how long it ran. A scenario whose subject is
something that lands on an executing Step -- a stop, a shutdown, a deadline
that fires mid-Step -- therefore keeps the Step computing instead, and the
test decides when that computation ends: the Step spins until the test writes
a marker into the Context private directory, and the test writes it only once the
event it measures has happened. The order is constructed, not left to how fast
the machine runs a loop, and the Step's compute deadline stays the backstop
for a test that never releases it.

The marker lives in `me.agentdir` because it is the test's signalling device,
separate from the user workspace.
"""

from __future__ import annotations

from pathlib import Path

RELEASE_MARKER_NAME = "step_released.marker"
"""The file name, under `me.agentdir`, whose existence releases the Step."""

COMPUTE_UNTIL_RELEASED = f"""
from pathlib import Path

released_marker = Path(me.agentdir) / {RELEASE_MARKER_NAME!r}
spins = 0
while not released_marker.exists():
    spins += 1
"""
"""Step code that computes until `release_computing_step` is called."""


def release_computing_step(private_root: Path) -> None:
    """Let a Step spinning on `COMPUTE_UNTIL_RELEASED` in this Run end."""

    marker = private_marker(private_root, RELEASE_MARKER_NAME)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("released", encoding="utf-8")


def private_marker(private_root: Path, name: str) -> Path:
    """Where Step code's `Path(me.agentdir) / name` lives, seen from the Host."""

    return private_root / name


__all__ = [
    "COMPUTE_UNTIL_RELEASED",
    "RELEASE_MARKER_NAME",
    "private_marker",
    "release_computing_step",
]
