"""What a slow machine does to a test, on request.

On a fast machine a program ends inside the window of its call, and a test ends
before its Host asks the Agent anything more. A slow machine shows both. Each
delay below brings one of them about on any machine. Both are off unless their
variable is set, which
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

# Seconds by which scripted code outlives the window of its call.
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


def outliving_its_window(code: str, arguments: str | None) -> tuple[str, str | None]:
    """The code and arguments of a call whose code ends after its window.

    A call that states how long it waits keeps that window, and its code.
    """

    seconds = _seconds(LATE_CODE_VARIABLE)
    if not seconds:
        return code, arguments
    try:
        stated = {"code": code} if arguments is None else json.loads(arguments)
    except ValueError:
        # A call that is malformed on purpose.
        return code, arguments
    if not isinstance(stated, dict) or {"wait", "background"} & stated.keys():
        return code, arguments
    _reached(LATE_CODE_VARIABLE)
    code = _after(f'await __import__("asyncio").sleep({seconds})', code)
    return code, json.dumps({**stated, "code": code, "wait": 0})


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
    "outliving_its_window",
]
