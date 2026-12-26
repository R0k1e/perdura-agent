"""What a slow machine does to a test, on request.

On a fast machine a program starts at once, and a test ends before its Host asks
the Agent anything more. On a slow machine neither holds. Each delay below
brings one of them about on any machine. Both are off unless their variable is
set, which
`tools/perdura_development/scripts/validation/run_under_delays.py` does for a
list of test files.
"""

from __future__ import annotations

import ast
import json
import os
import time
from typing import Final

from anyio import to_thread

# Seconds by which scripted code starts late.
LATE_CODE_VARIABLE: Final = "PERDURA_TEST_LATE_CODE_SECONDS"
# Seconds a test Host stays open after its test is done with it.
HELD_HOST_VARIABLE: Final = "PERDURA_TEST_HELD_HOST_SECONDS"


# A file that names each test a delay reached.
REACHED_VARIABLE: Final = "PERDURA_TEST_DELAYS_REACHED"


def _seconds(variable: str) -> float:
    return float(os.environ.get(variable) or 0)


def _reached(variable: str) -> None:
    """Tell the command that a delay took effect in the running test."""

    path = os.environ.get(REACHED_VARIABLE)
    if path:
        test = os.environ.get("PYTEST_CURRENT_TEST", "")
        with open(path, "a", encoding="utf-8") as reached:
            reached.write(json.dumps([test.partition("::")[0], variable]) + "\n")


def starting_late(code: str, arguments: str) -> tuple[str, str]:
    """The code and arguments of a call whose code starts late.

    The call keeps the wait it states, so code that is waited for ends inside
    its window, and code in the background ends later still.
    """

    seconds = _seconds(LATE_CODE_VARIABLE)
    if not seconds:
        return code, arguments
    try:
        stated = json.loads(arguments)
    except ValueError:
        # A call that is malformed on purpose.
        return code, arguments
    if not isinstance(stated, dict) or _states_nothing(code):
        return code, arguments
    _reached(LATE_CODE_VARIABLE)
    # The delay changes nothing else: the call must run what it states.
    if stated.get("code") != code:
        raise ValueError("A scripted call states other code than its turn")
    late = _after(f'await __import__("asyncio").sleep({seconds})', code)
    return late, json.dumps({**stated, "code": late})


def _states_nothing(code: str) -> bool:
    """Whether this is empty on purpose; a delay would make a program of it."""

    try:
        return not ast.parse(code).body
    except SyntaxError:
        return False


def _after(first: str, code: str) -> str:
    """`code` behind one more statement, with its line numbers where possible."""

    on_its_line = f"{first}; {code}"
    try:
        compile(on_its_line, "code", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    except SyntaxError:
        return f"{first}\n{code}"
    return on_its_line


async def hold_host_before_it_stops() -> None:
    """Keep the Host at work on what its test did not wait for."""

    if seconds := _seconds(HELD_HOST_VARIABLE):
        _reached(HELD_HOST_VARIABLE)
        # A thread's clock, since a test may hold the clock of the loop.
        await to_thread.run_sync(time.sleep, seconds)


__all__ = [
    "HELD_HOST_VARIABLE",
    "LATE_CODE_VARIABLE",
    "REACHED_VARIABLE",
    "hold_host_before_it_stops",
    "starting_late",
]
